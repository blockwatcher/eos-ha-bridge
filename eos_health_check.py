#!/usr/bin/env python3
"""Prüft die EOS-Kette und meldet Zustandswechsel.

Warum überhaupt: die Ausfälle in diesem System sind fast nie laut. An einem Tag
standen gleich drei Dinge still, ohne dass etwas abstürzte — die vier
`*_emr_keys` waren nie gesetzt (EOS rechnete monatelang gegen ein
Standardlastprofil), ein Protokoll-Dienst lief seit Monaten nicht, und ein
Ausfall von `api.akkudoktor.net` nahm die PV-Prognose und damit den ganzen
Plan mit. Gemeinsamer Nenner: nichts meldete sich. Genau diese Klasse soll
hier auffallen.

**Nur Zustandswechsel werden gemeldet.** Ein Prüfer, der alle 15 Minuten
dasselbe Problem meldet, wird nach dem dritten Mal ignoriert — und dann ist er
schlimmer als keiner. Gemeldet wird also: ein neuer Befund, eine Entwarnung,
und eine Erinnerung, falls ein Befund lange steht (sonst gerät er in
Vergessenheit).

Der Prüfer selbst schreibt nichts an die Anlage und repariert nichts.

Wohin gemeldet wird:
  HEALTH_NOTIFY_CMD   Programm, das den Befund als JSON auf stdin bekommt
  NOTIFY_DIR          sonst: Verzeichnis für einen Markdown-Bericht, etwa der
                      Eingang eines Agenten
  nichts von beidem   nur Ausgabe ins Journal

    eos_health_check.py [--dry-run] [--force-notify]
"""

import argparse
import json
import os
import shlex
import subprocess
import sys
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

from eos_schema import config_wert, eos_pfad, geraete

EOS_URL = os.environ.get('EOS_URL', 'http://127.0.0.1:8503').rstrip('/')
STATE = Path(os.environ.get('HEALTH_STATE', str(Path(__file__).parent / 'health-state.json')))
NOTIFY_CMD = os.environ.get('HEALTH_NOTIFY_CMD', '')
NOTIFY_DIR = os.environ.get('NOTIFY_DIR', '')

# Erinnerung an einen weiter bestehenden Befund. 12 h heißt: höchstens zweimal
# am Tag, auch wenn der Prüfer alle 15 Minuten läuft.
REMIND_AFTER_H = 12

# Einheiten, deren Fehlschlag echte Datenlücken bedeutet.
#
# Der Wert ist die Karenz in Minuten: so lange darf der letzte ERFOLGREICHE
# Lauf zurückliegen, bevor ein `failed` gemeldet wird. Ein einzelner
# Fehlschlag eines Takt-Dienstes ist kein Ausfall — der nächste Lauf holt ihn
# nach. Gemeldet wird erst, wenn der Dienst wiederholt nicht liefert.
#
# Anlass: Home Assistant war zweimal kurz weg. Zwei Dienste scheiterten je
# EINMAL, der nächste Lauf war wieder sauber — trotzdem gingen drei Meldungen
# plus Entwarnungen hinaus.
#
# Faustregel: 2,5 Takte, also erst ab dem dritten Fehllauf in Folge.
# 0 = sofort melden (Daemons ohne Takt, tägliche Dienste).
#
# Eigene Liste: HEALTH_UNITS="unit.service:karenz,unit2.service:karenz".
UNITS = {
    'eos-prices.service': 150,           # stündlich
    'eos-pvforecast.service': 150,       # stündlich, Datei deckt 72 h ab
    'eos-measurements.service': 30,      # alle 5 min
    'eos-driveday.service': 150,         # stündlich
    'eos-minsoc.service': 75,            # halbstündlich
    # Schreiber auf die Hardware. Fallen sie aus, regelt der Speicher selbst
    # (set_power_mode verfällt von allein) — kein Schaden, aber EOS steuert
    # dann nicht mehr. Deshalb kurze Karenz.
    'eos-battery-executor.service': 10,  # jede Minute
    'eos-ev-executor.service': 15,       # alle 5 min
    'eos-plan-to-ha.service': 30,        # alle 5 min, nur Anzeige
}
if os.environ.get('HEALTH_UNITS'):
    UNITS = {u.strip(): int(k) for u, k in
             (e.rsplit(':', 1) for e in os.environ['HEALTH_UNITS'].split(',') if e.strip())}

# Schreiber, an denen gemessen wird, ob die Daten noch fließen:
# (Unit, Bezeichnung, Grenze in Minuten seit dem letzten Erfolg).
WRITERS = [(os.environ.get('HEALTH_MEASUREMENT_UNIT', 'eos-measurements.service'),
            'Lade- und Zählerstände nach EOS', 60)]
if os.environ.get('EV_SOC_POLLER_UNIT'):
    WRITERS.append((os.environ['EV_SOC_POLLER_UNIT'], 'Abfrage des Auto-Ladestands', 45))

# Optional: ein zweiter Wächter (systemd-Unit), der seinerseits diesen Check
# überwacht. Dann schließt diese Prüfung den Ring in die Gegenrichtung.
WATCHDOG_UNIT = os.environ.get('HEALTH_WATCHDOG_UNIT', '')
WATCHDOG_MAX_MIN = int(os.environ.get('HEALTH_WATCHDOG_MAX_MIN', '35'))

# Feste Grenzen in der EOS-Config, die nur eine Absicht vorübergehend
# verschieben darf (override_executor.py, höchstens 12 h). Steht hier ein
# anderer Wert und hält gerade keine Absicht den Pfad, ist er hängengeblieben
# oder von Hand geändert worden.
#
# min/max_soc des Autos fehlen absichtlich: min_soc_to_eos.py setzt sie alle
# 30 min neu, sie heilen also von selbst.
EV_CFG = os.environ.get('EOS_EV_CONFIG_PATH', 'devices/electric_vehicles/0').strip('/')
AKKU_CFG = os.environ.get('EOS_BATTERY_CONFIG_PATH', 'devices/batteries/0').strip('/')
FESTE_GRENZEN = {
    f'{AKKU_CFG}/min_soc_percentage': int(os.environ.get('BATTERY_MIN_SOC_FLOOR', '10')),
    f'{AKKU_CFG}/max_soc_percentage': 100,
    f'{AKKU_CFG}/max_charge_power_w': int(os.environ.get('BATTERY_MAX_CHARGE_W', '4500')),
    f'{EV_CFG}/max_charge_power_w': int(os.environ.get('EV_MAX_CHARGE_W', '7200')),
}
OVERRIDE_STATE = Path(os.environ.get(
    'OVERRIDE_STATE', str(Path(__file__).parent / 'override-state.json')))

# systemd-Meldung "Finished <unit>" — nur bei JOB_RESULT=done, also Erfolg.
MSG_JOB_DONE = '39f53479d3a045ac8e11786248231fbf'

EMR_KEYS = ['load_emr_keys', 'grid_import_emr_keys',
            'grid_export_emr_keys', 'pv_production_emr_keys']


def get(path, timeout=20):
    req = urllib.request.Request(f'{EOS_URL}{path}')
    with urllib.request.urlopen(req, timeout=timeout) as r:
        raw = r.read().decode()
        return json.loads(raw) if raw else None


def series_last(key):
    """Letzter Zeitstempel einer Reihe, oder None. Die Anzahl sagt nichts —
    EOS schneidet vergangene Stunden ab."""
    try:
        d = get(f'/v1/prediction/series?key={key}') or {}
    except Exception:
        return None
    data = d.get('data') or {}
    return max(data) if data else None


def last_success_age_min(unit):
    """Minuten seit dem letzten erfolgreichen Lauf einer oneshot-Unit.

    Absichtlich systemd statt EOS: `/v1/measurement/series` kennt kein
    Zeitfenster und liefert immer die komplette Reihe — bei vier Jahren
    Historie ~10 MB je Aufruf. Für die Frage „fließen die Daten noch?" ist das
    die teuerste denkbare Antwort, und auf einem Raspberry Pi lief der Check
    damit über 30 s.

    Der Schreiber ist ohnehin die bessere Messstelle: steht er, fehlen die
    Daten. Und `is-failed` allein reicht nicht — eine Unit, deren Timer
    abgeschaltet wurde, ist nicht `failed`, sie läuft nur nie wieder.
    """
    try:
        r = subprocess.run(
            ['systemctl', 'show', unit, '-p', 'ExecMainExitTimestamp',
             '-p', 'ExecMainStatus', '-p', 'ActiveState'],
            capture_output=True, text=True, timeout=10)
        vals = dict(l.split('=', 1) for l in r.stdout.strip().splitlines() if '=' in l)
        # Läuft die Unit GERADE, hat sie noch keinen Exit-Zeitstempel — systemd
        # liefert dann ein leeres Feld, und die Funktion meldete "kein
        # erfolgreicher Lauf feststellbar". Das ist ein Messfehler, kein Befund:
        # ein laufender Dienst ist kein stehender.
        #
        # Gesehen: ein Dienst im 10-min-Takt und dieser Check im 15-min-Takt
        # treffen sich alle 30 Minuten und starteten zweimal in DERSELBEN
        # Sekunde. Beide Male ging ein Fehlalarm hinaus, beide Male 15 Minuten
        # später die Entwarnung — während der Dienst durchgehend sauber lief.
        if vals.get('ActiveState') in ('activating', 'active', 'reloading'):
            return 0.0
        stamp = vals.get('ExecMainExitTimestamp', '').strip()
        # Ist der LETZTE Lauf gescheitert, weiß systemd nichts über den
        # letzten Erfolg — früher hieß das sofort "kein erfolgreicher Lauf
        # feststellbar", schon nach einem einzigen Fehllauf. Dann im Journal
        # nachsehen.
        if vals.get('ExecMainStatus') != '0' or not stamp:
            return journal_success_age_min(unit)
        # Format: "Fri 2026-08-14 19:30:00 CEST"
        dt = datetime.strptime(' '.join(stamp.split()[1:3]), '%Y-%m-%d %H:%M:%S')
        return (datetime.now() - dt).total_seconds() / 60
    except Exception:
        return None


def journal_success_age_min(unit):
    """Minuten seit dem letzten "Finished"-Eintrag (JOB_RESULT=done) im
    Journal, oder None, wenn keiner auffindbar ist. Setzt ein persistentes
    Journal voraus (`Storage=persistent`), sonst ist nach einem Neustart
    nichts mehr da."""
    try:
        r = subprocess.run(
            ['journalctl', '-u', unit, f'MESSAGE_ID={MSG_JOB_DONE}',
             'JOB_RESULT=done', '-n', '1', '-o', 'json', '--no-pager'],
            capture_output=True, text=True, timeout=20)
        line = r.stdout.strip().splitlines()[-1] if r.stdout.strip() else ''
        if not line:
            return None
        usec = int(json.loads(line)['__REALTIME_TIMESTAMP'])
        return (datetime.now(timezone.utc).timestamp() - usec / 1e6) / 60
    except Exception:
        return None


def short(unit):
    """Unit-Name ohne Suffix — der Schlüssel landet in der Meldung."""
    return unit.removesuffix('.service')


def failed_units():
    """[(unit, alter_letzter_erfolg_min | None)] für Units, die `failed` sind
    UND deren Karenz abgelaufen ist. None = kein Erfolg im Journal auffindbar
    — das wird immer gemeldet."""
    out = []
    for u, grace_min in UNITS.items():
        try:
            r = subprocess.run(['systemctl', 'is-failed', u],
                               capture_output=True, text=True, timeout=10)
            if r.stdout.strip() != 'failed':
                continue
        except Exception:
            continue
        age = journal_success_age_min(u)
        if grace_min and age is not None and age <= grace_min:
            print(f'  (Karenz: {u} failed, letzter Erfolg vor {age:.0f} min '
                  f'≤ {grace_min} min — nicht gemeldet)')
            continue
        out.append((u, age))
    return out


def rest_pfad(pfad):
    """Pfad, wie ihn diese EOS-Instanz per REST erwartet (ab 0.4.0 Geraete nach ID)."""
    try:
        return eos_pfad(EOS_URL, pfad)
    except OSError:
        return pfad


def gehaltene_pfade():
    """Pfade, die gerade eine Absicht haelt — dort ist eine Abweichung gewollt."""
    try:
        st = json.loads(OVERRIDE_STATE.read_text())
    except (OSError, json.JSONDecodeError):
        return set()
    return set(st.get('vorwerte') or {}) if st.get('aktiv') else set()


def grenzen_probleme(cfg):
    """Feste Grenzen, die ohne aktive Absicht vom Normalwert abweichen.

    Anlass: Anderthalb Tage stand die Akku-Untergrenze auf 100 %, weil der
    Rueckweg einer Absicht sie nicht zurueckschrieb. EOS
    plante durchgehend "Halten", alle Dienste liefen, niemand meldete etwas.
    """
    gehalten = gehaltene_pfade()
    probleme = {}
    for pfad, normal in FESTE_GRENZEN.items():
        if pfad in gehalten:
            continue
        try:
            ist = config_wert(cfg, pfad)
        except (KeyError, IndexError, TypeError, ValueError):
            continue        # Geraet nicht konfiguriert — nicht Sache dieser Pruefung
        if not isinstance(ist, (int, float)) or abs(ist - normal) > 0.5:
            probleme['grenze_' + pfad.replace('/', '_')] = (
                f'EOS-Grenze {pfad} steht auf {ist}, normal ist {normal}, und keine '
                'Absicht haelt sie gerade. Vermutlich nach einer Absicht '
                'haengengeblieben; EOS plant damit falsch (z. B. Akku wird nicht '
                f'entladen). Zuruecksetzen: PUT {EOS_URL}/v1/config/{rest_pfad(pfad)} mit {normal}. '
                'Ist der Wert gewollt, die Grenzen in der .env anpassen.')
    return probleme


def check(now):
    """Liefert {schlüssel: klartext} für alles, was gerade nicht stimmt."""
    problems = {}

    # 1. Erreichbarkeit — wenn das fällt, sind die übrigen Prüfungen sinnlos.
    try:
        get('/v1/health', timeout=10)
    except Exception as exc:
        return {'eos_down': f'EOS antwortet nicht ({exc}). Alle weiteren Prüfungen übersprungen.'}

    # 2. Persistenz. Steht das auf null, verliert EOS bei jedem Neustart
    #    sämtliche Messdaten — still, ohne Fehler.
    try:
        cfg = get('/v1/config') or {}
    except Exception as exc:
        cfg = {}
        problems['config_unreadable'] = f'Config nicht lesbar: {exc}'

    if cfg:
        db = cfg.get('database') or {}
        if not db.get('provider'):
            problems['no_persistence'] = (
                'database.provider ist leer — Messdaten leben nur im RAM und sind '
                'beim nächsten Neustart weg.')
        if db.get('keep_duration_h'):
            problems['vacuum_armed'] = (
                f"keep_duration_h={db['keep_duration_h']} — Vacuum löscht Historie "
                'älter als dieser Wert endgültig. Sollte null sein.')

        # 2b. Ein Auto ohne Rückspeisung: EOS' Modell nimmt Entladen trotzdem an
        #     (identischer Feldsatz wie beim Hausakku, stündliches
        #     discharge_array). Gegenmittel ist ein absurd niedriger
        #     Entlade-Wirkungsgrad — 0,01 statt 1,0, damit der Optimierer das
        #     Entladen von selbst meidet. Der Wert ist fachlich falsch und
        #     genau deshalb bewacht: springt er zurück, plant EOS wieder mit
        #     Energie, die nie zurückkommt, und niemand merkt es.
        ev = (geraete((cfg.get('devices') or {}).get('electric_vehicles')) or [{}])[0]
        # EOS ab 0.4.0 fuehrt den Wert als effective_discharging_efficiency.
        eff = ev.get('discharging_efficiency', ev.get('effective_discharging_efficiency'))
        if eff is not None and eff > 0.05:
            problems['ev_discharge_freigegeben'] = (
                f'Auto discharging_efficiency={eff} — EOS darf das Auto wieder '
                'rechnerisch entladen, obwohl es nicht rückspeisen kann. '
                'Sollte 0.01 sein.')

        # 3. Die vier emr_keys. Ein Update oder ein Config-Reset kann sie
        #    stillschweigend entfernen; EOS fällt dann auf LoadAkkudoktor zurück.
        meas = cfg.get('measurement') or {}
        missing = [k for k in EMR_KEYS if not meas.get(k)]
        if missing:
            problems['emr_keys_missing'] = (
                f"Messdaten-Anbindung offen: {', '.join(missing)} nicht gesetzt → "
                'EOS rechnet gegen ein Standardlastprofil statt gegen dieses Haus.')

    # 4. Plan vorhanden und nicht uralt.
    try:
        plan = get('/v1/energy-management/plan') or {}
        gen = plan.get('generated_at')
        if not gen or not (plan.get('instructions') or []):
            problems['no_plan'] = 'EOS liefert keinen Plan (keine Anweisungen).'
        else:
            age = (now - datetime.fromisoformat(gen.replace('Z', '+00:00'))).total_seconds() / 3600
            if age > 3:
                problems['plan_stale'] = f'Plan ist {age:.1f} h alt.'
    except Exception as exc:
        problems['plan_unreachable'] = f'Plan nicht abrufbar: {exc}'

    # 4b. Plant EOS mit echten Ladeständen? Ab 0.4.0 nimmt es einen SoC nur bis
    #     `optimization/measurement_max_age_seconds`; fehlt ein frischer Wert,
    #     plant es das Gerät mit 0 % — ohne Fehler, nur mit einer Warnung in
    #     der Lösung. Am 18.12.2026 stand die Grenze auf 300 s bei einem
    #     Schreibtakt von 5 min: jeder Lauf, der ein paar Sekunden später kam,
    #     ergab einen Plan mit leerem Akku und leerem Auto. Grenze seitdem 900 s.
    #     Ältere EOS-Versionen kennen den Endpunkt nicht (404) — dann still.
    try:
        loesung = get('/v1/energy-management/optimization/solution/OHMRAKEL42') or {}
        fehlt = sorted({w.get('device_id') or w.get('code') for w in loesung.get('warnings') or []
                        if str(w.get('code', '')).endswith('_soc_missing')})
        if fehlt:
            problems['soc_fehlt'] = (
                f"EOS plant ohne Ladestand für {', '.join(map(str, fehlt))} und nimmt 0 % an "
                '(Warnung *_soc_missing in der Lösung). Der Plan ist damit falsch. Prüfen: '
                'läuft eos-measurements, und ist optimization/measurement_max_age_seconds '
                'größer als ihr Takt (Soll 900)?')
    except Exception:
        pass

    # 5. Prognosen. Ohne PV-Prognose gibt es keinen sinnvollen Plan.
    if not series_last('pvforecast_ac_power'):
        problems['no_pv_forecast'] = (
            'Keine PV-Prognose. Häufigste Ursache: api.akkudoktor.net down — '
            'das ist eine Fremdquelle ohne Rückfall.')

    price_last = series_last('elecprice_marketprice_wh')
    if not price_last:
        problems['no_prices'] = 'Keine Strompreise in EOS.'
    elif price_last < (now + timedelta(hours=3)).strftime('%Y-%m-%dT%H:%M:%SZ'):
        problems['prices_short'] = f'Strompreise reichen nur bis {price_last}.'

    # 6. Fließen die Daten noch? Gemessen am Schreiber (siehe last_success_age_min).
    #    Grenze großzügig: der 5-Minuten-Takt darf ein paar Läufe aussetzen,
    #    ohne dass jemand geweckt wird — eine Stunde Stille ist der Befund.
    for unit, label, limit_min in WRITERS:
        age = last_success_age_min(unit)
        if age is None:
            problems[f'writer_{short(unit)}'] = (
                f'{label}: kein erfolgreicher Lauf feststellbar ({unit}).')
        elif age > limit_min:
            problems[f'writer_{short(unit)}'] = (
                f'{label}: letzter Erfolg vor {age:.0f} min — der Dienst steht.')

    # 7. Dienste. Ein Schluessel JE Unit, nicht ein Sammelschluessel fuer alle.
    #
    # Der Sammelschluessel `units_failed` hielt die Unit-Namen nur im Wert. Ein
    # Befund gilt aber ueber seinen SCHLUESSEL als neu (`new = current - known`)
    # — wechselt die Liste im Wert, waehrend der Schluessel gesetzt bleibt, ist
    # nichts neu: keine Meldung, und `since` zeigt weiter auf die zuerst
    # gefallene Unit.
    #
    # Gesehen bei einem DNS-Ausfall: der Preisdienst fiel, wurde gemeldet und
    # erholte sich; 57 Sekunden spaeter fielen zwei andere. Kein Lauf fiel in
    # das Fenster ohne Fehler, der Schluessel blieb gesetzt, und fuer die
    # beiden anderen kam nie eine Erstmeldung. Einer stand 14 h still.
    #
    # Mit Karenz je Unit (siehe UNITS): gemeldet wird ein Dienst, der
    # wiederholt nicht liefert, nicht ein einzelner Fehllauf.
    for unit, age in failed_units():
        last = (f'letzter Erfolg vor {age / 60:.1f} h' if age is not None
                else 'kein Erfolg im Journal auffindbar')
        problems[f'unit_failed_{short(unit)}'] = (
            f'systemd meldet failed: {unit} ({last})')

    # 8. Der zweite Waechter, falls es einen gibt. Er ueberwacht diesen Check,
    #    also schliesst diese Pruefung den Ring in die Gegenrichtung — sonst
    #    haette er selbst keinen Waechter. Gemessen am Dienst, nicht am Timer.
    if WATCHDOG_UNIT:
        uw_age = last_success_age_min(WATCHDOG_UNIT)
        if uw_age is None:
            problems['watchdog_down'] = (
                f'Zweiter Waechter: kein erfolgreicher Lauf feststellbar ({WATCHDOG_UNIT}).')
        elif uw_age > WATCHDOG_MAX_MIN:
            problems['watchdog_down'] = (
                f'Zweiter Waechter: letzter Erfolg vor {uw_age:.0f} min — er steht '
                f'({WATCHDOG_UNIT}).')

    # 9. Feste Grenzen, die nach einer Absicht haengengeblieben sind.
    if cfg:
        problems.update(grenzen_probleme(cfg))

    # Ursache vor Folge: ohne PV-Prognose kann EOS keinen Plan rechnen. Beides
    # zu melden sind zwei Zeilen für einen Sachverhalt — und wer zwei Zeilen
    # liest, die dasselbe sagen, liest beim nächsten Mal keine.
    if 'no_pv_forecast' in problems:
        for follow in ('no_plan', 'plan_stale', 'plan_unreachable'):
            problems.pop(follow, None)
        problems['no_pv_forecast'] += ' EOS plant deshalb gerade nicht.'

    return problems


def bericht(d):
    """Der Befund als Markdown, für einen Menschen oder einen Agenten."""
    p, new, gone = d['problems'], set(d['new']), d['resolved']
    jetzt = datetime.now(timezone.utc)
    out = ['# EOS-Zustand: Wechsel festgestellt', '',
           'Gemeldet werden nur Wechsel, nicht jeder Lauf. Was hier steht, ist neu '
           'oder gerade erledigt.', '']
    if new:
        out += ['## Neu aufgetreten', ''] + [f'- **{k}** — {p[k]}' for k in sorted(new)] + ['']
    stehend = [k for k in sorted(p) if k not in new]
    if stehend:
        out += ['## Besteht weiterhin', '']
        for k in stehend:
            alter = ''
            try:
                h = (jetzt - datetime.fromisoformat(d['since'][k])).total_seconds() / 3600
                alter = f' _(seit {h:.0f} h)_'
            except Exception:
                pass
            out.append(f'- **{k}** — {p[k]}{alter}')
        out.append('')
    if gone:
        out += ['## Wieder in Ordnung', ''] + [f'- **{k}**' for k in gone] + ['']
    if not p and gone:
        out += ['**Alle Befunde erledigt — die Kette läuft wieder vollständig.**', '']
    if d.get('reminder'):
        out += [f'_(Erinnerung: der Befund steht seit über {REMIND_AFTER_H} Stunden.)_', '']
    out += ['## Hinweise für einen Agenten', '',
            '- Melde es dem Betreiber kurz und alltagssprachlich; der technische '
            'Schlüssel plus ein Satz reicht.',
            '- Repariere nichts. Dieser Weg informiert nur.',
            '- Bei `no_pv_forecast` oder `no_prices` liegt die Ursache oft bei einer '
            'fremden Quelle. Das dazusagen.', '']
    return '\n'.join(out)


def melde(payload):
    if NOTIFY_CMD:
        subprocess.run(shlex.split(NOTIFY_CMD), input=json.dumps(payload),
                       text=True, check=True, timeout=30)
    elif NOTIFY_DIR:
        ziel = Path(NOTIFY_DIR)
        ziel.mkdir(parents=True, exist_ok=True)
        (ziel / f'eos-health-{datetime.now():%Y%m%d-%H%M%S}.md').write_text(
            bericht(payload), encoding='utf-8')
    else:
        print('  (kein Meldeweg konfiguriert: HEALTH_NOTIFY_CMD oder NOTIFY_DIR)')


def load_state():
    try:
        return json.loads(STATE.read_text(encoding='utf-8'))
    except Exception:
        return {'problems': {}, 'since': {}, 'last_notified': None}


def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('--dry-run', action='store_true', help='prüfen, aber nicht melden')
    ap.add_argument('--force-notify', action='store_true', help='auch ohne Wechsel melden')
    args = ap.parse_args()

    now = datetime.now(timezone.utc)
    problems = check(now)
    state = load_state()
    known = set(state.get('problems', {}))
    current = set(problems)

    new = current - known
    gone = known - current
    since = dict(state.get('since', {}))
    for k in new:
        since[k] = now.isoformat()
    for k in gone:
        since.pop(k, None)

    # Erinnerung: ein Befund steht länger als REMIND_AFTER_H und wurde seit
    # mindestens so lange nicht gemeldet.
    remind = False
    if current and not new and state.get('last_notified'):
        try:
            last = datetime.fromisoformat(state['last_notified'])
            remind = (now - last) > timedelta(hours=REMIND_AFTER_H)
        except Exception:
            pass

    notify = bool(new or gone or remind or args.force_notify)

    for k, v in sorted(problems.items()):
        age = ''
        if since.get(k):
            try:
                h = (now - datetime.fromisoformat(since[k])).total_seconds() / 3600
                age = f' [seit {h:.1f} h]'
            except Exception:
                pass
        print(f'  {"NEU " if k in new else "    "}{k}: {v}{age}')
    if not problems:
        print('  alles in Ordnung')

    if notify and not args.dry_run:
        payload = {
            'problems': problems,
            'new': sorted(new),
            'resolved': sorted(gone),
            'since': since,
            'reminder': remind,
            'checked_at': now.isoformat(),
        }
        try:
            melde(payload)
            state['last_notified'] = now.isoformat()
        except Exception as exc:
            print(f'  Benachrichtigung fehlgeschlagen: {exc}', file=sys.stderr)
            return 1
    elif notify:
        print('  (--dry-run: würde melden)')

    if not args.dry_run:
        state['problems'] = problems
        state['since'] = since
        STATE.write_text(json.dumps(state, indent=2, ensure_ascii=False), encoding='utf-8')

    return 0


if __name__ == '__main__':
    sys.exit(main())
