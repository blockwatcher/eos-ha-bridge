#!/usr/bin/env python3
"""Setzt zeitlich begrenzte EOS-Randbedingungen durch — und nimmt sie zurueck.

Ein Agent (oder ein Mensch) schreibt eine ABSICHT als JSON-Datei, dieser
Executor entscheidet, was davon passiert.

Warum ueber die EOS-Config und nicht direkt an Akku/Wallbox:

  EOS modelliert die Randbedingungen bereits (`min_soc_percentage` je Geraet,
  `max_charge_power_w`, Wirkungsgrade). Setzt man sie dort, rechnet EOS mit
  echten Preisen, PV-Prognose und Hauslast aus, WANN geladen wird — statt dass
  hier ein zweiter, schlechterer Optimierer entsteht. Und es bleibt bei EINEM
  Schreiber je Geraet: den beiden Executoren. Kein Wettstreit zweier Ebenen.

Warum es den Waechter trotzdem braucht — er wird sogar noetiger:

  EOS speichert seine Config automatisch (`config_save_mode = AUTOMATIC`, alle
  60 s nach /data/config/EOS.config.json). Ein auf 80 gesetztes
  `min_soc_percentage` ueberlebt EOS-Neustart, Host-Neustart und den Absturz des Agenten. Es
  ist damit KLEBRIGER als ein direkter Geraetebefehl, der nach einem Neustart
  des Speichers ohnehin verfallen waere. Ohne Verfallszeit bliebe die
  Randbedingung fuer immer stehen, ohne dass etwas meldet.

Ablauf pro Lauf:
  1. Absicht lesen, gegen die Pfad-Allowlist und den Wertebereich pruefen.
  2. Beim ersten Anwenden die VORWERTE aus EOS lesen und festhalten.
  3. Anwenden.
  4. Ziel erreicht, Frist abgelaufen oder Absicht weg → Vorwerte zurueckschreiben.

Es gibt bewusst KEINE Fristmechanik in EOS selbst. `prediction.hours` zu
verkuerzen wuerde die Frist abbilden, macht die Akku-Optimierung aber
kurzsichtig (sie saehe die Preise von morgen nicht mehr). Stattdessen gilt:
EOS laedt so guenstig wie moeglich innerhalb seines Horizonts, und zur Frist
nimmt dieser Waechter die Bedingung zurueck — ob erreicht oder nicht.

Standardmaessig TROCKENLAUF. Scharf ueber EOS_OVERRIDE_ARM=1 in der Unit.

    override_executor.py [--verbose] [--revert-now]
"""

import hashlib
import json
import os
import sys
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

from eos_schema import eos_pfad, index_pfad

EOS_URL = os.environ.get('EOS_URL', 'http://127.0.0.1:8503').rstrip('/')
HASS_URL = os.environ.get('HASS_URL', '').rstrip('/')
ARMED = os.environ.get('EOS_OVERRIDE_ARM', '') == '1'

BRIDGE = Path(__file__).parent
# Die Absicht darf in einem Verzeichnis liegen, das der Agent beschreiben kann
# (z. B. sein Container-Mount). Das ist unkritisch: geprueft wird hier, auf
# dem Host, und nur dieser Executor schreibt nach EOS.
INTENT_PATH = Path(os.environ.get('OVERRIDE_INTENT', str(BRIDGE / 'energy-override.json')))
STATE_PATH = Path(os.environ.get('OVERRIDE_STATE', str(BRIDGE / 'override-state.json')))
LOG_PATH = Path(os.environ.get('OVERRIDE_LOG', str(BRIDGE / 'override.jsonl')))

# ───────────────────────── Sicherheitsrahmen ─────────────────────────
# Allowlist: nur diese Config-Pfade duerfen ueberhaupt gesetzt werden, und nur
# in diesen Grenzen. Alles andere wird verworfen — die EOS-Config traegt auch
# Dinge wie Koordinaten, Datenpfade und Serverports, an die eine Absicht aus
# dem Container nie heranreichen soll.
#
# Die Untergrenzen sind die eigentliche Sicherung: min_soc ANHEBEN ist harmlos
# ("nicht tiefer entladen"), ABSENKEN waere der gefaehrliche Weg. Deshalb liegt
# der Boden auf dem heute konfigurierten Wert.
#
# Config-Pfade der Geraete in EOS: bis 0.3 per Index, ab 0.4 per Geraete-ID.
EV_CFG = os.environ.get('EOS_EV_CONFIG_PATH', 'devices/electric_vehicles/0').strip('/')
AKKU_CFG = os.environ.get('EOS_BATTERY_CONFIG_PATH', 'devices/batteries/0').strip('/')
ERLAUBTE_PFADE = {
    f'{EV_CFG}/min_soc_percentage': (0, 100),
    f'{EV_CFG}/max_soc_percentage': (0, 100),
    f'{EV_CFG}/max_charge_power_w': (0, int(os.environ.get('EV_MAX_CHARGE_W', '7200'))),
    f'{AKKU_CFG}/min_soc_percentage': (int(os.environ.get('BATTERY_MIN_SOC_FLOOR', '10')), 100),
    f'{AKKU_CFG}/max_soc_percentage': (0, 100),
    f'{AKKU_CFG}/max_charge_power_w': (0, int(os.environ.get('BATTERY_MAX_CHARGE_W', '5000'))),
}
MAX_DAUER_MIN = 12 * 60

# ───────────────────────── Ladeauftrag ─────────────────────────
# Der zweite Weg neben der Randbedingung: `laden` in der
# Absicht ist ein AUFTRAG, kein Wunsch an den Optimierer. ev_executor.py laedt
# dann an der Wallbox, auch wenn EOS "nicht laden" plant — sofort, oder so, dass
# der Ladestand zu einer Uhrzeit erreicht ist. Anlass: "Auto auf 35 %" bei 29 %
# aenderte nur die EOS-Config, EOS plante weiter IDLE, das Auto stand.
#
# Dieser Waechter bleibt die Pruefstelle: er legt den geprueften Auftrag in
# override-state.json ab, und NUR von dort liest ihn ev_executor.py. Die
# Absicht selbst kann der Agent schreiben, die State-Datei nicht.
#
# EOS bekommt das Ziel zusaetzlich als min_soc (und max_soc, falls das Ziel
# darueber liegt), damit sein Plan fuer den Hausakku zum Laden des Autos passt.
EV_MIN_PFAD = f'{EV_CFG}/min_soc_percentage'
EV_MAX_PFAD = f'{EV_CFG}/max_soc_percentage'
LADEN_SOC = (10, 100)
# Ein Auftrag betrifft nur das Auto und endet am Ladestand; "bis morgen 7 Uhr"
# vom Nachmittag aus muss moeglich sein. Sobald die Absicht auch den Hausakku
# anfasst, gilt wieder die kurze Hoechstdauer.
MAX_DAUER_LADEN_MIN = 24 * 60
# Verzeichnis, in das das Ende eines Ladeauftrags als Markdown-Datei gemeldet
# wird — etwa der Eingang eines Agenten. Leer: keine Meldung.
NOTIFY_DIR = os.environ.get('OVERRIDE_NOTIFY_DIR') or os.environ.get('NOTIFY_DIR', '')

HA_ZIEL_SENSOR = {
    'ev_soc': os.environ.get('EV_SOC_ENTITY', 'sensor.ev_soc'),
    'akku_soc': os.environ.get('BATTERY_SOC_ENTITY', 'sensor.s10e_state_of_charge'),
}


def hass_token() -> str:
    """Umgebung, dann die Datei aus HASS_TOKEN_FILE — wie ueberall sonst."""
    tok = os.environ.get('HASS_TOKEN')
    if tok:
        return tok
    path = os.environ.get('HASS_TOKEN_FILE')
    if path:
        try:
            return Path(path).read_text().strip()
        except OSError:
            pass
    return ''


TOKEN = hass_token()


def _json_request(url: str, method: str = 'GET', body=None, headers=None, timeout: int = 20):
    data = json.dumps(body).encode() if body is not None else None
    h = {'Content-Type': 'application/json'}
    h.update(headers or {})
    req = urllib.request.Request(url, data=data, method=method, headers=h)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        raw = r.read().decode()
        return json.loads(raw) if raw.strip() else None


def eos_get(pfad: str):
    return _json_request(f'{EOS_URL}/v1/config/{eos_pfad(EOS_URL, pfad)}')


def eos_put(pfad: str, wert, log: list) -> None:
    """Ein Schreibzugriff auf die EOS-Config. Im Trockenlauf nur protokolliert."""
    beschreibung = f'PUT /v1/config/{pfad} = {wert!r}'
    if not ARMED:
        log.append({'wuerde': beschreibung})
        return
    try:
        _json_request(f'{EOS_URL}/v1/config/{eos_pfad(EOS_URL, pfad)}', method='PUT', body=wert)
        log.append({'gesetzt': beschreibung})
    except Exception as ex:
        log.append({'fehler': beschreibung, 'grund': str(ex)})


def ha_state(entity: str):
    if not HASS_URL or not TOKEN:
        return None
    try:
        d = _json_request(f'{HASS_URL}/api/states/{entity}',
                          headers={'Authorization': f'Bearer {TOKEN}'})
        return d.get('state')
    except Exception:
        return None


# ───────────────────────── Absicht ─────────────────────────

def jetzt():
    return datetime.now(timezone.utc)


def parse_zeit(s):
    if not isinstance(s, str):
        return None
    try:
        d = datetime.fromisoformat(s.replace('Z', '+00:00'))
        return d if d.tzinfo else d.replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def lade_absicht() -> dict | None:
    if not INTENT_PATH.exists():
        return None
    try:
        return json.loads(INTENT_PATH.read_text())
    except (OSError, json.JSONDecodeError) as ex:
        # Kaputte Absicht ist wie keine: zurueck in den Normalzustand.
        print(f'Absicht unlesbar ({ex}) — behandle als entfallen', file=sys.stderr)
        return None


def absicht_kennung(a: dict) -> str:
    """Kennung der Absicht, wie sie geschrieben wurde. Aendert sie sich, zaehlt
    die Hoechstdauer neu; bleibt sie gleich, laeuft die Uhr weiter."""
    return hashlib.sha1(json.dumps(a, sort_keys=True).encode()).hexdigest()


def pruefe_laden(roh, hinweise: list) -> dict | None:
    """Geprueften Ladeauftrag {'ziel_soc', 'bis'} oder None."""
    if roh is None:
        return None
    ziel = roh.get('ziel_soc') if isinstance(roh, dict) else None
    if not isinstance(ziel, (int, float)) or isinstance(ziel, bool):
        hinweise.append('laden.ziel_soc fehlt oder ist keine Zahl — Ladeauftrag verworfen')
        return None
    lo, hi = LADEN_SOC
    if not lo <= ziel <= hi:
        hinweise.append(f'laden.ziel_soc auf {lo}–{hi} begrenzt')
        ziel = max(lo, min(hi, ziel))
    bis = None
    if roh.get('bis') is not None:
        bis = parse_zeit(roh.get('bis'))
        if bis is None:
            # Eine unlesbare Uhrzeit still als "sofort" zu deuten waere der
            # teure Irrtum — dann lieber gar nicht laden und es melden.
            hinweise.append('laden.bis unparsbar — Ladeauftrag verworfen')
            return None
    return {'ziel_soc': ziel, 'bis': bis.isoformat() if bis else None}


def erlaubter_pfad(pfad: str) -> str:
    """Pfad in der Schreibweise der Erlaubnisliste, falls er dasselbe Feld meint.

    Ist EOS nicht erreichbar, bleibt der Pfad stehen und faellt als "nicht
    erlaubt" heraus; schreiben liesse sich dann ohnehin nichts.
    """
    if pfad in ERLAUBTE_PFADE:
        return pfad
    try:
        kanon = index_pfad(EOS_URL, pfad)
        for erlaubt in ERLAUBTE_PFADE:
            if index_pfad(EOS_URL, erlaubt) == kanon:
                return erlaubt
    except OSError:
        pass
    return pfad


def pruefe_gegen_rahmen(a: dict, beginn: datetime | None = None,
                        vorwerte: dict | None = None) -> tuple[dict, list]:
    """Verwirft unerlaubte Pfade, kappt Werte. Gibt bereinigte Absicht + Anmerkungen.

    `beginn`: seit wann diese Absicht schon gilt. Die Hoechstdauer zaehlt ab
    dort — ab "jetzt" gerechnet wuerde das Ende mit jedem Lauf mitwandern und
    eine Absicht mit spaetem `gueltig_bis` liefe nie ab.
    """
    hinweise: list = []
    a = json.loads(json.dumps(a))

    auftrag = pruefe_laden(a.get('laden'), hinweise)
    a['laden'] = auftrag
    # Eine Absicht darf das Geraet per Index oder per ID nennen, egal wie die
    # Erlaubnisliste es fuehrt. Gerechnet wird mit der Schreibweise der Liste —
    # Vorwerte und Rueckweg haengen daran.
    roh = {erlaubter_pfad(pfad): wert for pfad, wert in (a.get('eos') or {}).items()}
    if auftrag:
        ziel = auftrag['ziel_soc']
        roh[EV_MIN_PFAD] = ziel
        # max_soc muss mit: sonst stuende min ueber max. Bezug ist der Wert VOR
        # der Absicht — der laufende waere schon unser eigener, und der Pfad
        # muss in jedem Lauf gleich in der Absicht stehen (sonst gilt er als
        # entfallen und springt zurueck).
        basis = (vorwerte or {}).get(EV_MAX_PFAD)
        if basis is None:
            try:
                basis = eos_get(EV_MAX_PFAD)
            except Exception:
                basis = None
        roh[EV_MAX_PFAD] = max(ziel, basis) if isinstance(basis, (int, float)) else max(ziel, 80)
        a.setdefault('ziel_pruefung', {'art': 'ev_soc', 'min': ziel})

    nur_auto = auftrag and all(p.startswith(EV_CFG + '/') for p in roh)
    dauer = MAX_DAUER_LADEN_MIN if nur_auto else MAX_DAUER_MIN
    max_ende = (beginn or jetzt()) + timedelta(minutes=dauer)
    ende = parse_zeit(a.get('gueltig_bis'))
    if ende is None and auftrag:
        # Ein Auftrag endet am Ladestand; die Frist ist nur das Netz darunter.
        ende = parse_zeit(auftrag['bis']) or max_ende
        a['gueltig_bis'] = ende.isoformat()
    if ende is None:
        hinweise.append('gueltig_bis fehlt oder unparsbar — Absicht verworfen')
        return {}, hinweise
    if ende > max_ende:
        a['gueltig_bis'] = max_ende.isoformat()
        hinweise.append(f'gueltig_bis auf {dauer} min gekappt')

    sauber = {}
    for pfad, wert in roh.items():
        grenzen = ERLAUBTE_PFADE.get(pfad)
        if grenzen is None:
            hinweise.append(f'Pfad nicht erlaubt — verworfen: {pfad}')
            continue
        if not isinstance(wert, (int, float)) or isinstance(wert, bool):
            hinweise.append(f'Wert fuer {pfad} ist keine Zahl — verworfen')
            continue
        lo, hi = grenzen
        if wert < lo:
            wert = lo
            hinweise.append(f'{pfad} auf Untergrenze {lo} angehoben')
        elif wert > hi:
            wert = hi
            hinweise.append(f'{pfad} auf Obergrenze {hi} gekappt')
        sauber[pfad] = wert
    a['eos'] = sauber

    if not sauber:
        hinweise.append('keine setzbaren Pfade uebrig — Absicht verworfen')
        return {}, hinweise
    return a, hinweise


# ───────────────────────── Vorwerte / Rueckweg ─────────────────────────

def erfasse_vorwerte(pfade) -> dict:
    """Was in EOS steht, BEVOR wir es anfassen. Der Rueckweg stellt genau das her."""
    vor = {}
    for p in pfade:
        try:
            vor[p] = eos_get(p)
        except Exception as ex:
            # Ohne Vorwert kein sauberer Rueckweg — dann lieber gar nicht setzen.
            vor[p] = None
            print(f'Vorwert fuer {p} nicht lesbar: {ex}', file=sys.stderr)
    return vor


def zuruecksetzen(state: dict, log: list, grund: str) -> None:
    log.append({'rueckweg': grund})
    vor = (state or {}).get('vorwerte') or {}
    if not vor:
        log.append({'hinweis': 'keine Vorwerte gespeichert — nichts zurueckzuschreiben'})
        return
    for pfad, wert in vor.items():
        if wert is None:
            log.append({'hinweis': f'Vorwert fuer {pfad} fehlt — uebersprungen'})
            continue
        eos_put(pfad, wert, log)


def anwenden(a: dict, log: list) -> None:
    for pfad, wert in (a.get('eos') or {}).items():
        eos_put(pfad, wert, log)


# ───────────────────────── Zielpruefung ─────────────────────────

def ziel_erreicht(a: dict, log: list) -> bool:
    z = a.get('ziel_pruefung') or {}
    art, grenze = z.get('art'), z.get('min')
    if art not in HA_ZIEL_SENSOR or not isinstance(grenze, (int, float)):
        return False
    ist = ha_state(HA_ZIEL_SENSOR[art])
    try:
        ist = float(ist)
    except (TypeError, ValueError):
        # Kein Messwert heisst NICHT "Ziel erreicht" — sonst beendet die Frist es.
        log.append({'hinweis': f'{art} nicht lesbar ({ist!r}) — Ziel gilt als offen'})
        return False
    log.append({'ziel': f'{art}={ist} / Schwelle {grenze}'})
    return ist >= grenze


# ───────────────────────── Hauptlauf ─────────────────────────

def _state_lesen() -> dict:
    if not STATE_PATH.exists():
        return {}
    try:
        return json.loads(STATE_PATH.read_text())
    except (OSError, json.JSONDecodeError):
        return {}


def melde_ende(state: dict, grund: str) -> None:
    """Dem Agenten Bescheid geben, wie ein Ladeauftrag ausgegangen ist.

    Ein Auftrag ist eine Zusage — endet er an der Frist statt am Ladestand,
    soll das nicht nur im Log stehen.
    """
    auftrag = (state or {}).get('laden')
    if not auftrag or not ARMED or not NOTIFY_DIR:
        return
    soc = ha_state(HA_ZIEL_SENSOR['ev_soc'])
    try:
        ziel_dir = Path(NOTIFY_DIR)
        ziel_dir.mkdir(parents=True, exist_ok=True)
        (ziel_dir / f'ladeauftrag-{jetzt():%Y%m%d-%H%M%S}.md').write_text(
            f"# Ladeauftrag E-Auto beendet\n\n"
            f"- Auftrag: {state.get('ziel') or '—'} (Ziel {auftrag['ziel_soc']:.0f} %)\n"
            f"- Ende: **{grund}**\n"
            f"- Ladestand jetzt: {soc} %\n\n"
            f"Die Wallbox folgt wieder dem EOS-Plan, die EOS-Grenzen stehen auf den "
            f"Vorwerten.\n\n"
            f"## Was du tun sollst\n\n"
            f"Melde es dem Auftraggeber in **einem** Satz. "
            f"Wurde das Ziel nicht erreicht, sag das klar und nenne den Ladestand. "
            f"Sonst nichts tun.\n")
    except OSError as ex:
        print(f'Meldung nicht schreibbar: {ex}', file=sys.stderr)


def _state_leeren() -> None:
    STATE_PATH.write_text(json.dumps({'aktiv': False}, indent=2))


def _absicht_abraeumen(grund: str) -> None:
    """Erledigte Absicht beiseite legen, damit sie nicht erneut greift."""
    if not INTENT_PATH.exists():
        return
    try:
        ziel = INTENT_PATH.with_suffix('.done.json')
        INTENT_PATH.replace(ziel)
        print(f'Absicht nach {ziel.name} verschoben ({grund})')
    except OSError as ex:
        print(f'Absicht konnte nicht abgeraeumt werden: {ex}', file=sys.stderr)


def lauf(revert_now: bool = False) -> dict:
    log: list = []
    satz = {'ts': jetzt().isoformat(), 'modus': 'scharf' if ARMED else 'trockenlauf'}
    state = _state_lesen()
    aktiv = bool(state.get('aktiv'))

    if revert_now:
        if aktiv:
            zuruecksetzen(state, log, 'manuell angefordert')
        _state_leeren()
        satz.update({'aktion': 'rueckweg', 'log': log})
        return satz

    roh = lade_absicht()
    if roh is None:
        if aktiv:
            zuruecksetzen(state, log, 'Absicht entfallen')
            _state_leeren()
            satz['aktion'] = 'rueckweg'
        else:
            satz['aktion'] = 'nichts zu tun'
        satz['log'] = log
        return satz

    kennung = absicht_kennung(roh)
    beginn = None
    if aktiv and state.get('kennung') == kennung:
        beginn = parse_zeit(state.get('absicht_seit') or state.get('seit'))
    absicht, hinweise = pruefe_gegen_rahmen(
        roh, beginn, state.get('vorwerte') if aktiv else None)
    if hinweise:
        satz['rahmen'] = hinweise
    if not absicht:
        if aktiv:
            zuruecksetzen(state, log, 'Absicht verworfen')
            _state_leeren()
        satz.update({'aktion': 'verworfen', 'log': log})
        return satz

    satz['ziel_text'] = absicht.get('ziel')
    ende = parse_zeit(absicht['gueltig_bis'])
    # Was ev_executor.py ausfuehrt: der gepruefte Auftrag samt gekappter Frist.
    auftrag = dict(absicht['laden'], gueltig_bis=ende.isoformat()) if absicht.get('laden') else None
    if auftrag:
        satz['laden'] = auftrag

    if jetzt() >= ende:
        if aktiv:
            zuruecksetzen(state, log, 'Frist abgelaufen')
            melde_ende(state, 'Frist abgelaufen, Ziel nicht erreicht')
        _state_leeren()
        _absicht_abraeumen('Frist abgelaufen')
        satz.update({'aktion': 'rueckweg', 'log': log})
        return satz

    if aktiv and ziel_erreicht(absicht, log):
        zuruecksetzen(state, log, 'Ziel erreicht')
        melde_ende(state, 'Ziel erreicht')
        _state_leeren()
        _absicht_abraeumen('Ziel erreicht')
        satz.update({'aktion': 'rueckweg', 'log': log})
        return satz

    if not aktiv:
        vorwerte = erfasse_vorwerte(absicht['eos'].keys())
        state = {'aktiv': True, 'seit': jetzt().isoformat(),
                 'absicht_seit': jetzt().isoformat(), 'kennung': kennung,
                 'vorwerte': vorwerte, 'ziel': absicht.get('ziel'),
                 'laden': auftrag}
        STATE_PATH.write_text(json.dumps(state, indent=2))
        log.append({'vorwerte': vorwerte})
    else:
        # Die Absicht kann sich aendern, waehrend sie gilt. Der Rueckweg kennt
        # nur, was in `vorwerte` steht: ein neuer Pfad ohne Vorwert bliebe nach
        # Fristende fuer immer stehen (23.11.2026: Akku-Untergrenze 100 %).
        vorwerte = state.setdefault('vorwerte', {})
        geaendert = state.get('kennung') != kennung
        neue = [p for p in absicht['eos'] if p not in vorwerte]
        if neue:
            dazu = erfasse_vorwerte(neue)
            vorwerte.update(dazu)
            log.append({'vorwerte_nachgetragen': dazu})
        # Faellt ein Pfad aus der Absicht heraus, bekommt er seinen Vorwert sofort zurueck.
        for pfad in [p for p in vorwerte if p not in absicht['eos']]:
            wert = vorwerte.pop(pfad)
            if wert is None:
                log.append({'hinweis': f'Vorwert fuer {pfad} fehlt — uebersprungen'})
            else:
                eos_put(pfad, wert, log)
        if geaendert:
            state.update({'kennung': kennung, 'absicht_seit': jetzt().isoformat(),
                          'ziel': absicht.get('ziel')})
        auftrag_neu = state.get('laden') != auftrag
        state['laden'] = auftrag
        if neue or geaendert or auftrag_neu or len(vorwerte) != len(absicht['eos']):
            STATE_PATH.write_text(json.dumps(state, indent=2))

    anwenden(absicht, log)
    satz.update({'aktion': 'angewendet', 'bis': ende.isoformat(), 'log': log})
    return satz


def main() -> int:
    verbose = '--verbose' in sys.argv
    satz = lauf(revert_now='--revert-now' in sys.argv)
    try:
        with LOG_PATH.open('a') as fh:
            fh.write(json.dumps(satz, ensure_ascii=False) + '\n')
    except OSError as ex:
        print(f'Log nicht schreibbar: {ex}', file=sys.stderr)
    print(f"{satz['modus']}: {satz.get('aktion')} — {satz.get('ziel_text') or '—'}")
    if verbose:
        print(json.dumps(satz, indent=2, ensure_ascii=False))
    return 0


if __name__ == '__main__':
    sys.exit(main())
