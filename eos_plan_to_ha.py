#!/usr/bin/env python3
"""EOS-Planung als Sensoren nach Home Assistant — Grundlage des Dashboards „EOS“.

Schreibt per REST (`POST /api/states/...`). Solche Zustände verschwinden bei
einem HA-Neustart, bis der nächste Lauf sie neu anlegt. Der Timer läuft alle 5 Minuten, also passend zu EOS.

    sensor.eos_plan           Stundentabelle der nächsten 24 h (Attribut `stunden`)
    sensor.eos_akku_modus     was der Akku gerade tut, mit Grund des Executors
    sensor.eos_auto_modus     was die Wallbox gerade tut, mit Ladeziel und Grund
    sensor.eos_kosten_24h     Netzkosten laut Plan für die nächsten 24 h (€)
    sensor.eos_auto_ladeziel  Ladeziel des Autos (%), falls ein Skript es in
                              ev-ziel-state.json ablegt
    binary_sensor.eos_steuerung  an = EOS steuert, aus = pausiert/Trockenlauf
    binary_sensor.eos_ladeauftrag  an = ein Ladeauftrag überstimmt EOS an der Wallbox

    eos_plan_to_ha.py [--dry-run]
"""

import json
import os
import sys
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

EOS_URL = os.environ.get('EOS_URL', 'http://127.0.0.1:8503').rstrip('/')
HASS_URL = os.environ['HASS_URL'].rstrip('/')
HASS_TOKEN = os.environ.get('HASS_TOKEN') or Path(os.environ['HASS_TOKEN_FILE']).read_text().strip()

import battery_executor
import ev_executor

BRIDGE = Path(__file__).parent
PAUSE_FILE = ev_executor.PAUSE_FILE
# Geräte-IDs aus der EOS-Config: so heißen die Spalten der Lösung.
AKKU_ID = os.environ.get('EOS_BATTERY_ID', 'e3dc_s10e')
EV_ID = ev_executor.ACTUATOR

AKKU = {'SELF_CONSUMPTION': ('Normal', '🔋'), 'PEAK_SHAVING': ('Entladen', '🔋'),
        'NON_EXPORT': ('Halten', '⏸️'), 'GRID_SUPPORT_IMPORT': ('Netzladen', '⚡'),
        'FORCED_CHARGE': ('Netzladen', '⚡'), 'IDLE': ('Ruhe', '⏸️')}
AUTO = {'GRID_SUPPORT_IMPORT': ('Laden', '🚗⚡'), 'IDLE': ('Nicht laden', '—')}
E3DC_MODUS = {'0': 'Normal', '1': 'Halten', '3': 'Netzladen'}
GOE_FRC = {'0': 'go-e regelt selbst', '1': 'Nicht laden', '2': 'Laden'}


WOCHENTAG = ['Mo', 'Di', 'Mi', 'Do', 'Fr', 'Sa', 'So']


def zeit_de(t):
    t = t.astimezone()
    return f"{WOCHENTAG[t.weekday()]} {t:%H:%M}"


def get(url, headers=None, timeout=30):
    req = urllib.request.Request(url, headers=headers or {})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode() or 'null')


def ha_set(entity, state, attrs, dry):
    body = {'state': state, 'attributes': attrs}
    if dry:
        print(entity, '=', state, json.dumps(attrs, ensure_ascii=False)[:300])
        return
    req = urllib.request.Request(f'{HASS_URL}/api/states/{entity}', method='POST',
                                 data=json.dumps(body).encode(),
                                 headers={'Authorization': f'Bearer {HASS_TOKEN}',
                                          'Content-Type': 'application/json'})
    urllib.request.urlopen(req, timeout=20).read()


def letzte_zeile(pfad):
    try:
        with open(pfad, 'rb') as fh:
            fh.seek(0, 2)
            fh.seek(max(0, fh.tell() - 8192))
            return json.loads(fh.read().decode(errors='replace').strip().splitlines()[-1])
    except (OSError, ValueError, IndexError):
        return {}


def json_datei(pfad):
    try:
        return json.loads(Path(pfad).read_text())
    except (OSError, ValueError):
        return {}


def scharf(var):
    """Scharf geschaltet? Setzt voraus, dass alle Units dieselbe .env laden."""
    return os.environ.get(var, '') == '1'


def ladeauftrag_stand(jetzt):
    """Laufender Ladeauftrag, wie ev_executor.py ihn gerade ausführen würde.

    Dieselben Funktionen wie der Executor, nicht dessen letzte Logzeile: beide
    Timer laufen zur selben Sekunde, die Logzeile wäre mal alt, mal neu.
    """
    auftrag = ev_executor.ladeauftrag(jetzt)
    if not auftrag:
        return None
    satz = {}
    try:
        soll = ev_executor.uebersteuern(auftrag, jetzt, satz)
    except Exception as ex:
        soll, satz['ladeauftrag'] = None, {'fehler': str(ex)}
    info = satz.get('ladeauftrag') or {}
    bis = auftrag['bis']
    stunden = [datetime.fromisoformat(t) for t in info.get('stunden') or []]
    if bis is None or (soll and soll[0] == '2'):
        stunden.append(jetzt.replace(minute=0, second=0, microsecond=0))
    return {
        'ziel_soc': round(auftrag['ziel_soc']),
        'art': f'bis {zeit_de(bis)}' if bis else 'sofort',
        'bis': bis.isoformat() if bis else None,
        'soc': info.get('soc'),
        'fehlt_kwh': info.get('bedarf_kwh'),
        'laedt_jetzt': bool(soll and soll[0] == '2'),
        'erfuellt': bool(soll and soll[0] == '1'),
        'grund': soll[2] if soll else 'wartet auf die billigen Stunden — bis dahin entscheidet EOS',
        'stunden_ts': sorted({t.astimezone(timezone.utc) for t in stunden}),
    }


def modus_der_stunde(zeile, geraet):
    """Name des aktiven Modus aus den 0/1-Spalten `<gerät>_<modus>_op_mode`."""
    for k, v in zeile.items():
        if k.startswith(geraet + '_') and k.endswith('_op_mode') and v:
            return k[len(geraet) + 1:-len('_op_mode')].upper()
    return None


def main():
    dry = '--dry-run' in sys.argv
    sol = get(f'{EOS_URL}/v1/energy-management/optimization/solution')
    daten = (sol.get('solution') or {}).get('data') or {}
    pred = (sol.get('prediction') or {}).get('data') or {}
    bekannt_bis = json_datei(BRIDGE / 'tibber-state.json').get('known_until')
    bekannt_bis = datetime.fromisoformat(bekannt_bis) if bekannt_bis else None

    jetzt = datetime.now(timezone.utc)
    pausiert = PAUSE_FILE.exists()
    auftrag = None if pausiert else ladeauftrag_stand(jetzt)
    auftrag_ts = set(auftrag.pop('stunden_ts')) if auftrag else set()
    stunden, kosten = [], 0.0
    for ts in sorted(daten):
        t = datetime.fromisoformat(ts)
        if t + timedelta(hours=1) <= jetzt or t > jetzt + timedelta(hours=24):
            continue
        z, p = daten[ts], pred.get(ts, {})
        akku, auto = modus_der_stunde(z, AKKU_ID), modus_der_stunde(z, EV_ID)
        # EOS lässt GRID_SUPPORT_IMPORT auch bei vollem Auto stehen (in der
        # Simulation gedeckelt) — als „Laden“ zählt nur, was den Ladestand hebt.
        nach = daten.get((t + timedelta(hours=1)).isoformat(), {}).get(f'{EV_ID}_soc_factor')
        if auto == 'GRID_SUPPORT_IMPORT' and nach is not None and nach - (z.get(f'{EV_ID}_soc_factor') or 0) < 0.005:
            auto = 'IDLE'
        preis = p.get('elec_price_amt_kwh')
        kosten += z.get('costs_amt') or 0.0
        stunden.append({
            'zeit': zeit_de(t),
            'ts': t.isoformat(),
            'preis_ct': round(preis * 100, 1) if preis is not None else None,
            'prognose': bool(bekannt_bis and t >= bekannt_bis),
            'pv_kwh': round((p.get('pvforecast_ac_energy_wh') or 0) / 1000, 1),
            'last_kwh': round((z.get('load_energy_wh') or 0) / 1000, 1),
            'netz_kwh': round((z.get('grid_consumption_energy_wh') or 0) / 1000, 1),
            'akku': AKKU.get(akku, (akku or '?', ''))[0],
            'akku_icon': AKKU.get(akku, ('', ''))[1],
            'akku_soc': round((z.get(f'{AKKU_ID}_soc_factor') or 0) * 100),
            'auto': AUTO.get(auto, (auto or '?', ''))[0],
            'auto_icon': AUTO.get(auto, ('', ''))[1],
            'auto_soc': round((z.get(f'{EV_ID}_soc_factor') or 0) * 100),
            'temp': p.get('weather_air_temp_celcius'),
            # Stunde, in der ein Ladeauftrag lädt — der Plan daneben ist EOS' Sicht.
            'auftrag': t.astimezone(timezone.utc) in auftrag_ts,
        })

    gen = sol.get('generated_at')
    alter = round((jetzt - datetime.fromisoformat(gen)).total_seconds() / 60) if gen else None
    akku_ex = letzte_zeile(os.environ.get('BATTERY_EXECUTOR_LOG', str(BRIDGE / 'battery-executor.jsonl')))
    auto_ex = letzte_zeile(ev_executor.LOG_PATH)
    ziel = json_datei(BRIDGE / 'ev-ziel-state.json')
    akku_an = scharf('BATTERY_EXECUTOR_ARM')
    auto_an = scharf('EV_EXECUTOR_ARM')

    jetzt_zeile = stunden[0] if stunden else {}
    # Winterreserve des Hausakkus — None ausserhalb der Reserve-Monate.
    reserve = round(battery_executor.RESERVE_SOC) if battery_executor.reserve_gilt(jetzt) else None
    ha_set('sensor.eos_plan',
           f"Akku {jetzt_zeile.get('akku', '?')} · Auto {jetzt_zeile.get('auto', '?')}",
           {'friendly_name': 'EOS-Plan', 'icon': 'mdi:calendar-clock', 'stunden': stunden,
            'erstellt': gen, 'alter_min': alter,
            'akku_reserve': reserve,
            'preise_bekannt_bis': zeit_de(bekannt_bis) if bekannt_bis else None},
           dry)
    ist_akku = (akku_ex.get('ist') or {}).get('mode')
    ha_set('sensor.eos_akku_modus', E3DC_MODUS.get(ist_akku, ist_akku or 'unbekannt'),
           {'friendly_name': 'Akku (EOS)', 'icon': 'mdi:home-battery',
            'grund': (akku_ex.get('soll') or {}).get('grund'), 'stand': akku_ex.get('ts'),
            'reserve': reserve}, dry)
    ist_frc = (auto_ex.get('ist') or {}).get('frc')
    ha_set('sensor.eos_auto_modus', GOE_FRC.get(ist_frc, ist_frc or 'unbekannt'),
           {'friendly_name': 'Wallbox (EOS)', 'icon': 'mdi:ev-station',
            'grund': (auto_ex.get('soll') or {}).get('grund'), 'stand': auto_ex.get('ts'),
            'ladeziel': ziel.get('ziel'), 'ziel_grund': ziel.get('warum')}, dry)
    ha_set('sensor.eos_kosten_24h', round(kosten, 2),
           {'friendly_name': 'Netzkosten nächste 24 h (Plan)', 'unit_of_measurement': '€',
            'icon': 'mdi:cash', 'state_class': 'measurement'}, dry)
    if ziel.get('ziel') is not None:
        ha_set('sensor.eos_auto_ladeziel', ziel['ziel'],
               {'friendly_name': 'Auto Ladeziel', 'unit_of_measurement': '%',
                'icon': 'mdi:target', 'state_class': 'measurement', 'grund': ziel.get('warum')}, dry)
    steuert = (akku_an or auto_an) and not pausiert
    ha_set('binary_sensor.eos_steuerung', 'on' if steuert else 'off',
           {'friendly_name': 'EOS steuert', 'icon': 'mdi:robot',
            'akku': 'scharf' if akku_an else 'Trockenlauf', 'auto': 'scharf' if auto_an else 'Trockenlauf',
            'pausiert': pausiert}, dry)
    ov = json_datei(ev_executor.OVERRIDE_STATE) if auftrag else {}
    ha_set('binary_sensor.eos_ladeauftrag', 'on' if auftrag else 'off',
           {'friendly_name': 'Ladeauftrag Auto', 'icon': 'mdi:car-electric',
            **({**auftrag, 'text': ov.get('ziel'), 'seit': ov.get('seit'),
                'stunden': ', '.join(r['zeit'] for r in stunden if r['auftrag'])}
               if auftrag else {})}, dry)
    print(f'{len(stunden)} Stunden, Plan {alter} min alt, Kosten 24 h {kosten:.2f} €')
    return 0


if __name__ == '__main__':
    sys.exit(main())
