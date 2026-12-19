#!/usr/bin/env python3
"""Setzt den EOS-Plan fuer den Hausakku (e3dc S10E) ueber RSCP um.

Gegenstueck zu `ev_executor.py`, diesmal fuer den Speicher. Geschrieben wird
ausschliesslich ueber `e3dc_rscp.set_power_mode`. Das ist der fluechtige Weg:
die Integration wiederholt den Modus alle 10 s selbst und vergisst ihn bei
einem HA-Neustart — der Speicher faellt dann von allein auf NORMAL zurueck.
`set_power_limits` waere dagegen eine dauerhafte Einstellung im Geraet und
bliebe nach einem Ausfall dieses Skripts stehen. Deshalb wird es nicht benutzt.

WAS EOS' MODI BEDEUTEN (geneticsolution.py, _battery_operation_from_solution)
----------------------------------------------------------------------------
    PEAK_SHAVING         nur entladen, nicht laden
    SELF_CONSUMPTION     aus PV laden und entladen
    NON_EXPORT           nur aus PV laden, NICHT entladen
    GRID_SUPPORT_IMPORT  nur aus dem Netz laden (Faktor = Anteil der AC-Ladeleistung)
    FORCED_CHARGE        aus Netz und PV laden, nicht entladen
    IDLE                 weder laden noch entladen

`NON_EXPORT` ist also keine Einspeisebegrenzung, wie der Name vermuten laesst,
sondern die Entladesperre: Energie fuer eine teurere Stunde zurueckhalten. Im
Herbst ist das die haeufigste Anweisung.

ABBILDUNG AUF set_power_mode (0 NORMAL, 1 IDLE, 3 CHARGE)
---------------------------------------------------------
    SELF_CONSUMPTION, PEAK_SHAVING   → 0 NORMAL
    IDLE                             → 1 IDLE
    GRID_SUPPORT_IMPORT, FORCED_CHARGE → 3 CHARGE, Leistung = Faktor × 4500 W
    NON_EXPORT                       → 0 oder 1, siehe unten

Gemessen am 01.11.2026: Modus 3 laedt mit der vorgegebenen Leistung und nimmt
dafuer zuerst PV, den Rest aus dem NETZ (4,5 kW Vorgabe bei 1,6 kW PV → 3,6 kW
Netzbezug). Er ist also Zwangsladen und taugt nicht fuer "nur aus PV laden".
Ein reines "PV laden, nicht entladen" kennt set_power_mode nicht.

`NON_EXPORT` wird deshalb aus dem beobachteten Fluss gebildet: Steht der
Speicher auf NORMAL und entlaedt, geht er auf IDLE. Steht er auf IDLE und es
fliesst PV-Ueberschuss ins Netz, geht er zurueck auf NORMAL und laedt ihn.
Nachts bleibt er so dauerhaft auf IDLE, tagsueber laedt er, was uebrig ist.
Der Takt ist eine Minute; eine Minute falscher Zustand kostet Wattstunden.

ZWEI SCHUTZREGELN, DIE EOS' PLAN UEBERSTIMMEN
--------------------------------------------
1. Laedt das Auto (go-e > 1 kW), wird nicht entladen. Sonst leert die Wallbox
   den Hausakku mit 4,5 kW — gesehen am 30.10.2026: 76 % → 8 % zwischen 12 und
   15 Uhr, abends zum teuersten Preis dann leer.
2. Netzladen nur, wenn es sich nach Wirkungsgrad lohnt: der aktuelle Preis
   muss unter dem teuersten der naechsten 24 h mal Rundlauf-Wirkungsgrad
   liegen, abzueglich einer Marge. Das ist eine Plausibilitaetspruefung gegen
   Fehlplaene, keine zweite Optimierung.

Sicherer Rueckfall ist immer NORMAL — der e3dc regelt dann wie ohne EOS. Das
gilt bei nicht abrufbarem oder veraltetem Plan, unbekanntem Modus und wenn die
Pausendatei existiert (`EOS_PAUSE_FILE`, Standard: `eos-steuerung-pause` neben
diesem Skript). Sie gilt fuer Akku und Wallbox zugleich.

Standardmaessig TROCKENLAUF. Scharf ueber BATTERY_EXECUTOR_ARM=1 in der Unit.
Alle anlagenspezifischen Werte kommen aus der Umgebung, siehe `.env.example`.

    battery_executor.py [--verbose]
"""

import json
import os
import sys
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

EOS_URL = os.environ.get('EOS_URL', 'http://127.0.0.1:8503').rstrip('/')
HASS_URL = os.environ.get('HASS_URL', '').rstrip('/')
ARMED = os.environ.get('BATTERY_EXECUTOR_ARM', '') == '1'

BRIDGE = Path(__file__).parent
LOG_PATH = Path(os.environ.get('BATTERY_EXECUTOR_LOG', str(BRIDGE / 'battery-executor.jsonl')))
PAUSE_FILE = Path(os.environ.get('EOS_PAUSE_FILE', str(BRIDGE / 'eos-steuerung-pause')))

# Geraete-ID des Speichers in der EOS-Config (devices.batteries[].device_id).
ACTUATOR = os.environ.get('EOS_BATTERY_ID', 'e3dc_s10e')
# Geraete-ID des E3DC in Home Assistant (Einstellungen → Geraete → URL).
DEVICE_ID = os.environ.get('E3DC_DEVICE_ID', '')
MAX_PLAN_ALTER_MIN = 30

MAX_CHARGE_W = int(os.environ.get('BATTERY_MAX_CHARGE_W', '4500'))   # sensor.<praefix>_system_maximum_charge
MIN_CHARGE_W = 500
SOC_VOLL = 98                # darueber kein Netzladen mehr
# Reserve (z. B. fuer den Winter): bei diesem Ladestand endet das Entladen, PV-
# Ueberschuss laedt weiter. 0 = aus. Die Untergrenze in EOS (`min_soc_percentage`)
# gilt nur fuer den Plan — im Normalbetrieb entlaedt der e3dc bis zu seiner
# eigenen Grenze (gemessen 19.12.2026: 4 % bei min_soc 10). Dieselben Werte
# gehoeren in die EOS-Config (`reserve_soc_percentage`,
# `reserve_soc_time_windows`, ab 0.4.1), damit der Plan dazu passt und EOS die
# Reserve in guenstigen Stunden nachlaedt. Siehe docs/geraete-e3dc.md.
RESERVE_SOC = float(os.environ.get('BATTERY_RESERVE_SOC', '0') or 0)
RESERVE_MONATE = {int(m) for m in os.environ.get('BATTERY_RESERVE_MONTHS', '11,12,1,2').split(',') if m.strip()}
RUNDLAUF = float(os.environ.get('BATTERY_ROUNDTRIP', '0.85'))
MARGE_EUR_KWH = float(os.environ.get('BATTERY_MARGIN', '0.02'))

EV_LAEDT_W = 1000
ENTLADEN_KW = 0.15           # darunter gilt der Speicher als ruhend
EXPORT_KW = 0.20             # darunter ist kein nennenswerter Ueberschuss da

NORMAL, IDLE, CHARGE = '0', '1', '3'

# Die Integration e3dc_rscp benennt ihre Entitaeten nach dem Geraetenamen.
P = os.environ.get('E3DC_PREFIX', 's10e')

ENT = {
    'mode': f'sensor.{P}_current_operation_mode',
    'value': f'sensor.{P}_current_power_value',
    'soc': f'sensor.{P}_state_of_charge',
    'pv': f'sensor.{P}_solar_production',
    'haus': f'sensor.{P}_house_consumption',
    'laden': f'sensor.{P}_battery_charge',
    'entladen': f'sensor.{P}_battery_discharge',
    'export': f'sensor.{P}_export_to_grid',
    'netz': f'sensor.{P}_consumption_from_grid',
    # Ladeleistung der Wallbox in W. Leer lassen, wenn es keine gibt — dann
    # entfaellt Schutzregel 1.
    'goe_w': os.environ.get('EV_POWER_ENTITY', ''),
}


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


def ha_states() -> dict:
    """Alle benoetigten Zustaende in einem Aufruf. Fehlt HA, ist das leer."""
    try:
        alle = _req(f'{HASS_URL}/api/states', headers={'Authorization': f'Bearer {TOKEN}'})
    except Exception:
        return {}
    by_id = {e['entity_id']: e.get('state') for e in alle or []}
    return {k: by_id.get(v) for k, v in ENT.items()}


def num(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def set_mode(mode: str, watt: int | None, log: list) -> None:
    payload = {'device_id': DEVICE_ID, 'power_mode': mode}
    if watt is not None:
        payload['power_value'] = watt
    text = f'e3dc_rscp.set_power_mode {json.dumps(payload, sort_keys=True)}'
    if not ARMED:
        log.append({'wuerde': text})
        return
    try:
        _req(f'{HASS_URL}/api/services/e3dc_rscp/set_power_mode', method='POST',
             body=payload, headers={'Authorization': f'Bearer {TOKEN}'})
        log.append({'gesetzt': text})
    except Exception as ex:
        log.append({'fehler': text, 'grund': str(ex)})


def anweisung(plan: dict, now: datetime):
    """Juengste faellige Anweisung fuer den Speicher, oder None."""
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


def preise(now: datetime):
    """(Preis jetzt, teuerster Preis der naechsten 24 h) in EUR/kWh, oder (None, None)."""
    try:
        d = _req(f'{EOS_URL}/v1/prediction/series?key=elecprice_marketprice_wh')
    except Exception:
        return None, None
    jetzt_p, spaeter = None, []
    for ts, wert in (d.get('data') or {}).items():
        if wert is None:
            continue
        try:
            t = datetime.fromisoformat(ts)
        except ValueError:
            continue
        kwh = float(wert) * 1000
        if t <= now < t + timedelta(hours=1):
            jetzt_p = kwh
        elif now < t <= now + timedelta(hours=24):
            spaeter.append(kwh)
    return jetzt_p, (max(spaeter) if spaeter else None)


def halten(ist: dict, ist_mode: str | None) -> tuple[str, str]:
    """NON_EXPORT nachbilden: PV-Ueberschuss laden, aber nie entladen."""
    entladen, export = num(ist.get('entladen')) or 0.0, num(ist.get('export')) or 0.0
    if ist_mode == IDLE:
        if export > EXPORT_KW:
            return NORMAL, f'Ueberschuss {export:.2f} kW geht ins Netz → laden lassen'
        return IDLE, 'kein Ueberschuss → weiter Leerlauf'
    if ist_mode == NORMAL:
        if entladen > ENTLADEN_KW:
            return IDLE, f'entlaedt {entladen:.2f} kW → Leerlauf'
        return NORMAL, 'laedt bzw. ruht → so lassen'
    pv, haus = num(ist.get('pv')) or 0.0, num(ist.get('haus')) or 0.0
    return (NORMAL, 'PV deckt das Haus') if pv - haus > EXPORT_KW else (IDLE, 'PV deckt das Haus nicht')


def reserve_gilt(now: datetime) -> bool:
    return RESERVE_SOC > 0 and now.astimezone().month in RESERVE_MONATE


def entscheide(a, ist: dict, now: datetime, satz: dict) -> tuple[str, int | None, str]:
    """Plan umsetzen, aber an der Winterreserve nicht weiter entladen."""
    mode, watt, grund = _nach_plan(a, ist, now, satz)
    soc = num(ist.get('soc'))
    if mode == NORMAL and soc is not None and soc <= RESERVE_SOC and reserve_gilt(now):
        # NORMAL hiesse: der e3dc darf entladen. `halten` ist auf seinem eigenen
        # Ergebnis stabil, ein schon gehaltener Zustand aendert sich hier nicht.
        mode, warum = halten(ist, ist.get('mode'))
        satz['reserve'] = {'soc': soc, 'grenze': RESERVE_SOC}
        grund = f'{grund} — Winterreserve ({soc:.0f} % ≤ {RESERVE_SOC:.0f} %), halten: {warum}'
    return mode, watt, grund


def _nach_plan(a, ist: dict, now: datetime, satz: dict) -> tuple[str, int | None, str]:
    ist_mode = ist.get('mode')
    ev_w = num(ist.get('goe_w')) or 0.0
    soc = num(ist.get('soc'))

    if a is None:
        return NORMAL, None, 'keine faellige Anweisung — e3dc regelt selbst'
    m = a['mode']

    if m in ('GRID_SUPPORT_IMPORT', 'FORCED_CHARGE'):
        faktor = a.get('factor')
        faktor = 1.0 if not isinstance(faktor, (int, float)) else max(0.0, min(1.0, faktor))
        watt = int(round(faktor * MAX_CHARGE_W / 100.0)) * 100
        p_jetzt, p_max = preise(now)
        satz['preis'] = {'jetzt': p_jetzt, 'max_24h': p_max}
        if soc is not None and soc >= SOC_VOLL:
            return NORMAL, None, f'EOS: {m}, aber Akku voll ({soc:.0f} %)'
        if soc is not None and soc < RESERVE_SOC and reserve_gilt(now):
            # Die Reserve soll da sein, nicht sich rechnen: EOS hat die
            # guenstigste Stunde dafuer schon gewaehlt.
            watt = max(MIN_CHARGE_W, min(MAX_CHARGE_W, watt))
            return CHARGE, watt, (f'EOS: {m} (Faktor {faktor:.2f}) → Netzladen {watt} W '
                                  f'fuer die Winterreserve ({soc:.0f} % < {RESERVE_SOC:.0f} %)')
        if p_jetzt is None or p_max is None:
            m_ersatz = 'Preise unbekannt'
        elif p_jetzt > p_max * RUNDLAUF - MARGE_EUR_KWH:
            m_ersatz = (f'lohnt nicht: {p_jetzt:.3f} €/kWh jetzt, '
                        f'max. {p_max:.3f} in 24 h × {RUNDLAUF}')
        else:
            watt = max(MIN_CHARGE_W, min(MAX_CHARGE_W, watt))
            return CHARGE, watt, f'EOS: {m} (Faktor {faktor:.2f}) → Netzladen {watt} W'
        mode, warum = halten(ist, ist_mode)
        return mode, None, f'EOS: {m}, {m_ersatz} — stattdessen halten: {warum}'

    if m == 'IDLE':
        return IDLE, None, 'EOS: IDLE'

    if m == 'NON_EXPORT':
        mode, warum = halten(ist, ist_mode)
        return mode, None, f'EOS: NON_EXPORT (halten) — {warum}'

    if m in ('SELF_CONSUMPTION', 'PEAK_SHAVING'):
        if ev_w > EV_LAEDT_W:
            mode, warum = halten(ist, ist_mode)
            return mode, None, f'EOS: {m}, aber Auto laedt ({ev_w:.0f} W) — halten: {warum}'
        return NORMAL, None, f'EOS: {m}'

    return NORMAL, None, f'unbekannter Modus {m!r} — e3dc regelt selbst'


def main() -> int:
    verbose = '--verbose' in sys.argv
    if ARMED and not DEVICE_ID:
        print('E3DC_DEVICE_ID fehlt — scharf geht nur mit Geraete-ID', file=sys.stderr)
        return 2
    now = datetime.now(timezone.utc)
    log: list = []
    satz = {'ts': now.isoformat(), 'modus': 'scharf' if ARMED else 'trockenlauf'}

    ist = ha_states()
    satz['ist'] = ist

    plan, fallback = None, None
    if PAUSE_FILE.exists():
        fallback = f'pausiert ({PAUSE_FILE.name})'
    else:
        try:
            plan = _req(f'{EOS_URL}/v1/energy-management/plan')
        except Exception as ex:
            fallback = f'Plan nicht abrufbar ({ex})'

    alter_min = None
    if plan is not None:
        try:
            gen = datetime.fromisoformat(str(plan.get('generated_at')).replace('Z', '+00:00'))
            alter_min = round((now - gen).total_seconds() / 60, 1)
            if alter_min > MAX_PLAN_ALTER_MIN:
                fallback = f'Plan {alter_min} min alt (> {MAX_PLAN_ALTER_MIN})'
        except Exception:
            fallback = 'generated_at unlesbar'
    satz['plan_alter_min'] = alter_min

    if fallback:
        mode, watt, grund = NORMAL, None, f'sicherer Rueckfall: {fallback}'
        satz['fallback'] = fallback
    elif not ist:
        # Ohne Messwerte laesst sich NON_EXPORT nicht bilden. Den Befehl schicken
        # wir trotzdem: erreicht er HA, ist NORMAL der richtige Zustand.
        mode, watt, grund = NORMAL, None, 'HA-Zustaende nicht lesbar — e3dc regelt selbst'
        satz['fallback'] = 'ha'
    else:
        a = anweisung(plan, now)
        satz['anweisung'] = {'mode': a['mode'], 'factor': a.get('factor'),
                             'since': a['at'].isoformat()} if a else None
        mode, watt, grund = entscheide(a, ist, now, satz)

    satz['soll'] = {'mode': mode, 'watt': watt, 'grund': grund}

    # Nur bei Abweichung schreiben. Nach einem HA-Neustart steht die Integration
    # wieder auf 0 — das faellt hier als Abweichung auf und wird nachgezogen.
    ist_mode, ist_w = ist.get('mode'), num(ist.get('value'))
    if ist_mode != mode or (watt is not None and (ist_w is None or abs(ist_w - watt) >= 100)):
        set_mode(mode, watt, log)

    satz['log'] = log
    satz['aktion'] = 'geschrieben' if any('gesetzt' in x or 'wuerde' in x for x in log) else (
        'fehler' if log else 'unveraendert')

    try:
        with LOG_PATH.open('a') as fh:
            fh.write(json.dumps(satz, ensure_ascii=False) + '\n')
    except OSError as ex:
        print(f'Log nicht schreibbar: {ex}', file=sys.stderr)

    print(f"{satz['modus']}: {satz['aktion']} — {grund}")
    if verbose:
        print(json.dumps(satz, indent=2, ensure_ascii=False))
    return 1 if satz['aktion'] == 'fehler' else 0


if __name__ == '__main__':
    sys.exit(main())
