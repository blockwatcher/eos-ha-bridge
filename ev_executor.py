#!/usr/bin/env python3
"""Setzt den EOS-Plan fuer das E-Auto an der go-e-Wallbox um — nur das Auto.

Gegenstueck zu `battery_executor.py`. Geschrieben wird ueber die
Home-Assistant-Entitaeten der go-e-Integration: `frc` (Laden erzwingen) und
`amp` (Ladestrom).

Abbildung (in 16 Tagen Trockenlauf sind nur diese zwei Modi aufgetreten):

    IDLE                 → frc=1  (Laden aus)
    GRID_SUPPORT_IMPORT  → frc=2  (Laden erzwungen), volle Leistung.
                           EOS' Faktor drosselt nur noch, wenn die PV die
                           gedrosselte Leistung gerade selbst liefert.

Der sichere Rueckfall:

    Plan nicht abrufbar, zu alt, oder keine faellige Anweisung
        → frc=0 (neutral)

Neutral heisst: die go-e entscheidet wieder nach ihrer eigenen Logik (`lmo`),
also so, wie es ohne EOS waere. Den letzten erzwungenen Zustand stehenzulassen
waere der gefaehrliche Weg — ein `frc=1` aus einer alten Anweisung wuerde das
Auto beliebig lange nicht laden, ohne dass etwas meldet.

Standardmaessig TROCKENLAUF. Scharf ueber EV_EXECUTOR_ARM=1 in der Unit.
Alle anlagenspezifischen Werte kommen aus der Umgebung, siehe `.env.example`.

    ev_executor.py [--verbose]
"""

import json
import os
import sys
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

from eos_schema import eos_pfad

EOS_URL = os.environ.get('EOS_URL', 'http://127.0.0.1:8503').rstrip('/')
HASS_URL = os.environ.get('HASS_URL', '').rstrip('/')
ARMED = os.environ.get('EV_EXECUTOR_ARM', '') == '1'

BRIDGE = Path(__file__).parent
LOG_PATH = Path(os.environ.get('EV_EXECUTOR_LOG', str(BRIDGE / 'ev-executor.jsonl')))

PAUSE_FILE = Path(os.environ.get('EOS_PAUSE_FILE', str(BRIDGE / 'eos-steuerung-pause')))

# Geraete-ID des Autos in der EOS-Config (devices.electric_vehicles[].device_id).
ACTUATOR = os.environ.get('EOS_EV_ID', 'ev')
# Config-Pfad des Autos in EOS, per Index oder per Geraete-ID. eos_pfad()
# uebersetzt ihn fuer die laufende EOS-Version (ab 0.4.0 Geraete nach ID).
EV_CFG = os.environ.get('EOS_EV_CONFIG_PATH', 'devices/electric_vehicles/0').strip('/')
EV_MIN_PFAD = f'{EV_CFG}/min_soc_percentage'
EV_MAX_PFAD = f'{EV_CFG}/max_soc_percentage'
# Aelter als das, und der Plan gilt als unbrauchbar. EOS rechnet alle 5 min neu;
# 30 min heisst also, dass sechs Laeufe ausgefallen sind.
MAX_PLAN_ALTER_MIN = 30

# Die Integration "go-e APIv2 Connect" (marq24/ha-goecharger-api2) benennt ihre
# Entitaeten nach der Seriennummer: goe_<nummer>.
GOE = os.environ.get('GOE_PREFIX', 'goe_000000')
ENT_FRC = f'select.{GOE}_frc'
ENT_AMP = f'number.{GOE}_amp'
ENT_CAR = f'binary_sensor.{GOE}_car_0'
ENT_PV = os.environ.get('PV_POWER_ENTITY', 'sensor.s10e_solar_production')   # kW

AMP_MIN, AMP_MAX = 6, 16   # unter 6 A laedt die Wallbox nicht

# Nachhol-Regel. EOS nimmt an, das Auto sei immer da. In der Anlage, fuer die
# das Skript entstand, ist es werktags mittags selten angesteckt. EOS legt
# das Laden aber gern auf den billigen Mittag des naechsten Tages — dann ist das
# Auto weg, am Abend verschiebt EOS wieder, und das Ziel wird nie erreicht.
# Deshalb: ist morgen ein Fahrtag, muss bis zur Abfahrt geladen sein, was EOS
# verlangt. Fehlt etwas im Plan, laedt diese Regel den Rest in den billigsten
# Stunden bis zur Abfahrt.
# Am Wochenende gilt dasselbe: ohne Frist wuerde EOS das Laden irgendwohin in
# seinen Horizont legen.
# Ob morgen (bzw. heute frueh) ein Fahrtag ist, sagen zwei binary_sensoren in
# HA, die man selbst bereitstellt. Sind sie nicht gesetzt, greift die Regel nur
# am Wochenende.
ABFAHRT_H = int(os.environ.get('EV_DEPARTURE_HOUR', '7'))
EV_KAPAZITAET_KWH = float(os.environ.get('EV_CAPACITY_KWH', '55.0'))
EV_WIRKUNGSGRAD = float(os.environ.get('EV_CHARGE_EFFICIENCY', '0.92'))
EV_LEISTUNG_KW = float(os.environ.get('EV_CHARGE_KW', '7.2'))
ENT_SOC = os.environ.get('EV_SOC_ENTITY', 'sensor.ev_soc')
ENT_FAHRTAG_HEUTE = os.environ.get('EV_DRIVEDAY_TODAY_ENTITY', '')
ENT_FAHRTAG_MORGEN = os.environ.get('EV_DRIVEDAY_TOMORROW_ENTITY', '')

# Ladeauftrag: Jemand sagt dem Agenten im Chat "Auto sofort auf 80 %" oder
# "bis 6 Uhr auf 80 %". Das ist kein Wunsch an den Optimierer, sondern ueberstimmt
# EOS an der Wallbox. Gelesen wird NUR der gepruefte Auftrag aus
# override-state.json (override_executor.py), nie die Absicht aus dem Container.
# Die Notbremse und "kein Auto angesteckt" gehen weiter vor.
OVERRIDE_STATE = Path(os.environ.get('OVERRIDE_STATE', str(BRIDGE / 'override-state.json')))
# Aufschlag auf die gerechnete Ladedauer: der SoC kommt nur alle 10 min, der Timer laeuft alle 5 min, und im Winter laedt das Auto zaeher.
LADEN_RESERVE_FAKTOR = 1.1
LADEN_RESERVE_H = 0.25


def hass_token() -> str:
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


def _req(url: str, method: str = 'GET', body=None, headers=None, timeout: int = 20):
    data = json.dumps(body).encode() if body is not None else None
    h = {'Content-Type': 'application/json'}
    h.update(headers or {})
    r = urllib.request.Request(url, data=data, method=method, headers=h)
    with urllib.request.urlopen(r, timeout=timeout) as resp:
        raw = resp.read().decode()
        return json.loads(raw) if raw.strip() else None


def ha_get(entity: str):
    try:
        return _req(f'{HASS_URL}/api/states/{entity}',
                    headers={'Authorization': f'Bearer {TOKEN}'}).get('state')
    except Exception:
        return None


def ha_call(domain: str, service: str, payload: dict, log: list) -> None:
    text = f'{domain}.{service} {json.dumps(payload, sort_keys=True)}'
    if not ARMED:
        log.append({'wuerde': text})
        return
    try:
        _req(f'{HASS_URL}/api/services/{domain}/{service}', method='POST', body=payload,
             headers={'Authorization': f'Bearer {TOKEN}'})
        log.append({'gesetzt': text})
    except Exception as ex:
        log.append({'fehler': text, 'grund': str(ex)})


def jetzt():
    return datetime.now(timezone.utc)


def ev_anweisung(plan: dict, now: datetime):
    """Juengste faellige Anweisung fuer das Auto, oder None."""
    best = None
    for ins in plan.get('instructions') or []:
        if ins.get('actuator_id') != ACTUATOR:
            continue
        mode, exec_at = ins.get('operation_mode_id'), ins.get('execution_time')
        if not (mode and exec_at):
            continue
        try:
            at = datetime.fromisoformat(str(exec_at).replace('Z', '+00:00'))
            if at.tzinfo is None:
                at = at.replace(tzinfo=timezone.utc)
        except ValueError:
            continue
        if at > now:
            continue
        if best is None or at > best['at']:
            best = {'mode': mode, 'at': at,
                    'factor': ins.get('operation_mode_factor', 1.0)}
    return best


def soll_aus_anweisung(a, pv_kw=None) -> tuple[str, int | None, str]:
    """(frc, amp oder None, Begruendung). Ohne Anweisung → neutral.

    pv_kw: aktuelle PV-Erzeugung, None wenn unbekannt.
    """
    if a is None:
        return '0', None, 'keine faellige Anweisung — neutral'
    if a['mode'] == 'IDLE':
        return '1', None, 'EOS: IDLE — Laden aus'
    if a['mode'] == 'GRID_SUPPORT_IMPORT':
        faktor = a.get('factor')
        faktor = 1.0 if not isinstance(faktor, (int, float)) else max(0.0, min(1.0, faktor))
        # Aus dem Netz wird nie gedrosselt geladen: der Lader im ID.3 hat einen
        # festen Verlustanteil, bei 6 A kommen ~83 % an, bei voller Leistung ~91 %
        # (Messwerte aus der ID.3-Community). EOS' Faktor verteilt nur Energie
        # ueber Stunden — bis 02.12.2026 wurde er in Ampere uebersetzt und lief so
        # in jedem dritten Intervall auf 6 A.
        # Ausnahme: Liefert die PV die gedrosselte Leistung gerade selbst, bleibt es
        # beim Faktor — dann kaeme der Rest bei voller Leistung aus dem Netz.
        amp = max(AMP_MIN, min(AMP_MAX, round(faktor * AMP_MAX)))
        if amp < AMP_MAX:
            gedrosselt_kw = amp / AMP_MAX * EV_LEISTUNG_KW
            if isinstance(pv_kw, (int, float)) and pv_kw >= gedrosselt_kw:
                return '2', amp, (f'EOS: GRID_SUPPORT_IMPORT (Faktor {faktor:.2f}) → {amp} A, '
                                  f'PV liefert {pv_kw:.1f} kW')
            pv = 'PV unbekannt' if pv_kw is None else f'PV nur {pv_kw:.1f} kW'
            return '2', AMP_MAX, (f'EOS: GRID_SUPPORT_IMPORT (Faktor {faktor:.2f}) → {AMP_MAX} A, '
                                  f'volle Leistung aus dem Netz ({pv})')
        return '2', amp, f'EOS: GRID_SUPPORT_IMPORT (Faktor {faktor:.2f}) → {amp} A'
    # Unbekannter Modus ist kein Grund, etwas zu erzwingen.
    return '0', None, f'unbekannter Modus {a["mode"]!r} — neutral'


def abfahrt(now: datetime):
    """Naechster Morgen, wenn er ein Fahrtag oder Wochenende ist — sonst None."""
    lokal = now.astimezone()
    heute_frueh = lokal.hour < ABFAHRT_H
    tag = lokal.date() if heute_frueh else lokal.date() + timedelta(days=1)
    sensor = ENT_FAHRTAG_HEUTE if heute_frueh else ENT_FAHRTAG_MORGEN
    if tag.weekday() < 5 and (not sensor or ha_get(sensor) != 'on'):
        return None
    return datetime(tag.year, tag.month, tag.day, ABFAHRT_H, tzinfo=lokal.tzinfo)


def eos_preise() -> dict:
    """{Stundenbeginn: €/kWh} aus EOS' Preisreihe (Tibber + Prognose)."""
    d = _req(f'{EOS_URL}/v1/prediction/series?key=elecprice_marketprice_wh') or {}
    out = {}
    for ts, v in (d.get('data') or {}).items():
        if v is not None:
            out[datetime.fromisoformat(ts)] = float(v)
    return out


def nachholen(plan: dict, now: datetime, satz: dict):
    """(amp, Grund), wenn diese Stunde zum Nachladen vor der Abfahrt gehoert, sonst None."""
    bis = abfahrt(now)
    if bis is None:
        return None
    try:
        soc = float(ha_get(ENT_SOC))
        ziel = float(_req(f'{EOS_URL}/v1/config/' + eos_pfad(EOS_URL, EV_MIN_PFAD)))
    except (TypeError, ValueError, OSError):
        return None
    if soc >= ziel:
        return None
    bedarf = (ziel - soc) / 100 * EV_KAPAZITAET_KWH / EV_WIRKUNGSGRAD

    # Was EOS bis zur Abfahrt ohnehin plant (Anweisungen gelten bis zur naechsten).
    ins = sorted(((datetime.fromisoformat(str(i['execution_time']).replace('Z', '+00:00')),
                   i.get('operation_mode_id'), i.get('operation_mode_factor') or 0.0)
                  for i in plan.get('instructions') or [] if i.get('actuator_id') == ACTUATOR),
                 key=lambda x: x[0])
    geplant = 0.0
    for k, (t, mode, f) in enumerate(ins):
        ende = ins[k + 1][0] if k + 1 < len(ins) else bis
        a, b = max(t, now), min(ende, bis)
        if mode == 'GRID_SUPPORT_IMPORT' and b > a:
            # Faktor zaehlt nicht mehr: geladen wird mit voller Leistung (s. o.).
            geplant += EV_LEISTUNG_KW * (b - a).total_seconds() / 3600
    fehlt = bedarf - geplant
    satz['nachholen'] = {'soc': soc, 'ziel': ziel, 'abfahrt': bis.isoformat(),
                         'bedarf_kwh': round(bedarf, 1), 'geplant_kwh': round(geplant, 1)}
    if fehlt <= 0.5:
        return None

    try:
        preise = eos_preise()
    except Exception:
        preise = {}
    stunde = now.replace(minute=0, second=0, microsecond=0)
    kandidaten = sorted((p, t) for t, p in preise.items() if stunde <= t < bis)
    if not kandidaten:
        # Ohne Preise lieber jetzt laden als gar nicht — morgen frueh ist das Auto weg.
        return AMP_MAX, f'Nachholen: {fehlt:.1f} kWh fehlen bis {bis:%H:%M}, Preise unbekannt'
    n = min(len(kandidaten), max(1, -(-fehlt // EV_LEISTUNG_KW)))   # aufrunden
    billigste = {t for _, t in kandidaten[:int(n)]}
    satz['nachholen']['stunden'] = sorted(t.isoformat() for t in billigste)
    if any(t <= now < t + timedelta(hours=1) for t in billigste):
        return AMP_MAX, (f'Nachholen: EOS plant bis {bis:%a %H:%M} nur {geplant:.1f} von '
                         f'{bedarf:.1f} kWh — diese Stunde gehoert zu den {int(n)} billigsten')
    return None


def ladeauftrag(now: datetime):
    """Laufender, gepruefter Ladeauftrag aus override-state.json, oder None."""
    try:
        st = json.loads(OVERRIDE_STATE.read_text())
        a = st.get('laden') if st.get('aktiv') else None
        if not a:
            return None
        # Eigene Fristpruefung: steht der Override-Timer, darf ein alter Auftrag
        # hier nicht ewig weiterladen.
        if now >= datetime.fromisoformat(a['gueltig_bis']):
            return None
        return {'ziel_soc': float(a['ziel_soc']),
                'bis': datetime.fromisoformat(a['bis']) if a.get('bis') else None}
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return None


def uebersteuern(auftrag: dict, now: datetime, satz: dict):
    """(frc, amp, Grund), wenn der Auftrag jetzt entscheidet — None: EOS entscheidet.

    Im Zweifel wird geladen: ein Auftrag ist eine Zusage, und zu frueh geladen
    kostet ein paar Cent, zu spaet das Ziel.
    """
    ziel, bis = auftrag['ziel_soc'], auftrag['bis']
    info = satz['ladeauftrag'] = {'ziel': ziel, 'bis': bis.isoformat() if bis else None}
    try:
        soc = float(ha_get(ENT_SOC))
    except (TypeError, ValueError):
        return '2', AMP_MAX, f'Ladeauftrag {ziel:.0f} %: Ladestand unbekannt — laden'
    info['soc'] = soc
    if soc >= ziel:
        return '1', None, f'Ladeauftrag erfuellt ({soc:.0f} % ≥ {ziel:.0f} %) — Laden aus'
    if bis is None:
        return '2', AMP_MAX, f'Ladeauftrag: sofort auf {ziel:.0f} % (jetzt {soc:.0f} %)'

    rest_h = (bis - now).total_seconds() / 3600
    bedarf = (ziel - soc) / 100 * EV_KAPAZITAET_KWH / EV_WIRKUNGSGRAD
    brauch_h = bedarf / EV_LEISTUNG_KW * LADEN_RESERVE_FAKTOR + LADEN_RESERVE_H
    info.update({'bedarf_kwh': round(bedarf, 1), 'brauch_h': round(brauch_h, 2),
                 'rest_h': round(rest_h, 2)})
    kopf = f'Ladeauftrag {ziel:.0f} % bis {bis.astimezone():%a %H:%M}'
    if rest_h <= brauch_h:
        return '2', AMP_MAX, f'{kopf}: {bedarf:.1f} kWh fehlen, spaetester Beginn — laden'

    # Die billigsten Stunden bis zur Frist, bis die Ladedauer gedeckt ist.
    try:
        preise = eos_preise()
    except Exception:
        preise = {}
    stunde = now.replace(minute=0, second=0, microsecond=0)
    gewaehlt, summe = [], 0.0
    for preis, t in sorted((p, t) for t, p in preise.items() if stunde <= t < bis):
        if summe >= brauch_h:
            break
        summe += (min(t + timedelta(hours=1), bis) - max(t, now)).total_seconds() / 3600
        gewaehlt.append(t)
    info['stunden'] = sorted(t.astimezone().isoformat() for t in gewaehlt)
    if summe < brauch_h:
        # Preisreihe fehlt oder reicht nicht bis zur Frist: nicht auf Stunden
        # warten, die niemand kennt.
        return '2', AMP_MAX, f'{kopf}: Preise decken die Ladedauer nicht — laden'
    if stunde in gewaehlt:
        return '2', AMP_MAX, (f'{kopf}: {bedarf:.1f} kWh fehlen — diese Stunde gehoert '
                              f'zu den {len(gewaehlt)} billigsten')
    return None


def main() -> int:
    verbose = '--verbose' in sys.argv
    now = jetzt()
    log: list = []
    satz = {'ts': now.isoformat(), 'modus': 'scharf' if ARMED else 'trockenlauf'}

    # 1. Plan holen. Jeder Fehlgriff endet in neutral, nie im letzten Zustand.
    plan, grund_fallback = None, None
    if PAUSE_FILE.exists():
        grund_fallback = f'pausiert ({PAUSE_FILE.name})'
    else:
        try:
            plan = _req(f'{EOS_URL}/v1/energy-management/plan')
        except Exception as ex:
            grund_fallback = f'Plan nicht abrufbar ({ex})'

    alter_min = None
    if plan is not None:
        try:
            gen = datetime.fromisoformat(str(plan.get('generated_at')).replace('Z', '+00:00'))
            alter_min = round((now - gen).total_seconds() / 60, 1)
            if alter_min > MAX_PLAN_ALTER_MIN:
                grund_fallback = f'Plan {alter_min} min alt (> {MAX_PLAN_ALTER_MIN})'
        except Exception:
            grund_fallback = 'generated_at unlesbar'
    satz['plan_alter_min'] = alter_min

    if grund_fallback:
        frc, amp, grund = '0', None, f'sicherer Rueckfall: {grund_fallback}'
        satz['fallback'] = grund_fallback
    else:
        a = ev_anweisung(plan, now)
        satz['anweisung'] = {'mode': a['mode'], 'factor': a.get('factor'),
                             'since': a['at'].isoformat()} if a else None
        pv_kw = None
        if a and a['mode'] == 'GRID_SUPPORT_IMPORT':
            try:
                pv_kw = float(ha_get(ENT_PV))
            except (TypeError, ValueError):
                pass
            satz['pv_kw'] = pv_kw
        frc, amp, grund = soll_aus_anweisung(a, pv_kw)
        if frc == '2':
            # EOS laesst GRID_SUPPORT_IMPORT auch stehen, wenn das Auto schon bei
            # max_soc ist — in EOS' Simulation folgenlos (dort gedeckelt), an der
            # Wallbox aber wuerde bis zur Ladegrenze im Auto weitergeladen. Gesehen
            # 01.11.2026: Plan "laden" 15–23 Uhr bei 79 % und Ziel 80 %.
            try:
                soc = float(ha_get(ENT_SOC))
                max_soc = float(_req(f'{EOS_URL}/v1/config/' + eos_pfad(EOS_URL, EV_MAX_PFAD)))
                satz['max_soc'] = {'soc': soc, 'max': max_soc}
                if soc >= max_soc - 1:
                    frc, amp, grund = '1', None, f'Ziel erreicht ({soc:.0f} % ≥ {max_soc:.0f} %) — Laden aus'
            except (TypeError, ValueError, OSError):
                pass
        if frc != '2':
            try:
                extra = nachholen(plan, now, satz)
            except Exception as ex:
                extra, satz['nachholen_fehler'] = None, str(ex)
            if extra:
                frc, (amp, grund) = '2', extra

    # Ein Ladeauftrag ueberstimmt EOS — auch dann, wenn EOS gar nicht erreichbar
    # ist. Nur die Notbremse geht vor.
    auftrag = None if PAUSE_FILE.exists() else ladeauftrag(now)
    if auftrag:
        try:
            ue = uebersteuern(auftrag, now, satz)
        except Exception as ex:
            ue, satz['ladeauftrag_fehler'] = None, str(ex)
        if ue:
            frc, amp, grund = ue

    satz['soll'] = {'frc': frc, 'amp': amp, 'grund': grund}

    # 2. Ist-Zustand. Steckt kein Auto, gibt es nichts zu erzwingen — aber wir
    #    geben eine evtl. stehende Erzwingung frei, statt sie liegen zu lassen.
    ist_frc, ist_amp, car = ha_get(ENT_FRC), ha_get(ENT_AMP), ha_get(ENT_CAR)
    satz['ist'] = {'frc': ist_frc, 'amp': ist_amp, 'car': car}
    if car == 'off' and frc != '0':
        frc, amp, grund = '0', None, 'kein Auto angesteckt — neutral'
        satz['soll'] = {'frc': '0', 'amp': None, 'grund': 'kein Auto angesteckt — neutral'}

    # 3. Nur schreiben, wenn sich etwas aendert. Sonst haemmert der Timer alle
    #    5 min dieselben Werte in die Wallbox.
    #    Ist die Wallbox in HA nicht erreichbar, kaeme ein Befehl ohnehin nicht an —
    #    dann nicht alle 5 min ins Leere schreiben (19.11. und 06.12.2026: je ~70-mal).
    erreichbar = ist_frc not in (None, 'unavailable', 'unknown')
    if not erreichbar:
        satz['hinweis'] = 'Wallbox in HA nicht erreichbar — nichts geschrieben'
    elif ist_frc != frc:
        ha_call('select', 'select_option', {'entity_id': ENT_FRC, 'option': frc}, log)
    if amp is not None and erreichbar:
        try:
            gleich = abs(float(ist_amp) - amp) < 0.5
        except (TypeError, ValueError):
            gleich = False
        if not gleich:
            ha_call('number', 'set_value', {'entity_id': ENT_AMP, 'value': float(amp)}, log)

    satz['log'] = log
    satz['aktion'] = 'geschrieben' if log else 'unveraendert'

    try:
        with LOG_PATH.open('a') as fh:
            fh.write(json.dumps(satz, ensure_ascii=False) + '\n')
    except OSError as ex:
        print(f'Log nicht schreibbar: {ex}', file=sys.stderr)

    print(f"{satz['modus']}: {satz['aktion']} — {grund}")
    if verbose:
        print(json.dumps(satz, indent=2, ensure_ascii=False))
    return 0


if __name__ == '__main__':
    sys.exit(main())
