#!/usr/bin/env python3
"""Alle 5-Minuten-Werte aus HA nach EOS — ein Lauf, ein PUT.

Liest die Ladestände von Hausakku und Auto und vier Zählerstände aus Home
Assistant und schreibt sie als Messwerte nach EOS.

Geschrieben wird in **einem** PUT auf den Stundenanfang. EOS rundet
`ems.start_datetime` auf die Stunde ab und sucht per Exact-Match; wiederholte
Pushes innerhalb einer Stunde überschreiben, gewollt — pro Stunde zählt der
letzte Stand. Mehrere Keys im selben Record sind für die SoC-Werte sogar
notwendig, weil EOS' `key_to_value` nur den nächstgelegenen Record nach
Zeitstempel prüft, nicht welche Felder darin stehen.

Env:
  HASS_URL, HASS_TOKEN oder HASS_TOKEN_FILE   Home Assistant (Pflicht)
  EOS_URL                                     default http://127.0.0.1:8503
  alles Weitere siehe .env.example
"""

import json
import os
import subprocess
import sys
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path


def hass_token():
    tok = os.environ.get('HASS_TOKEN')
    if tok:
        return tok
    return Path(os.environ['HASS_TOKEN_FILE']).read_text().strip()


from eos_schema import neues_schema

EOS_URL = os.environ.get('EOS_URL', 'http://127.0.0.1:8503').rstrip('/')
HASS_URL = os.environ['HASS_URL'].rstrip('/')
HASS_TOKEN = hass_token()

AKKU_ID = os.environ.get('EOS_BATTERY_ID', 'e3dc_s10e')
EV_ID = os.environ.get('EOS_EV_ID', 'ev')
EV_KEY = f'{EV_ID}-soc-factor'

# Ladestände. EOS erwartet sie als Faktor 0..1, nicht als Prozent. Die Keys
# sind die Messwert-Namen, die EOS je Gerät anlegt: <device_id>-soc-factor.
SOC_ENTITIES = {
    f'{AKKU_ID}-soc-factor': os.environ.get('BATTERY_SOC_ENTITY', 'sensor.s10e_state_of_charge'),
    EV_KEY:                  os.environ.get('EV_SOC_ENTITY', 'sensor.ev_soc'),
}
# Kommt der Ladestand des Autos über einen eigenen Abfrage-Dienst (systemd-Unit),
# gilt er als veraltet, wenn dieser Dienst so lange nicht erfolgreich lief.
EV_SOC_POLLER_UNIT = os.environ.get('EV_SOC_POLLER_UNIT', '')
EV_SOC_MAX_AGE_S = 1800

# Zählerstände in kWh für die vier `*_emr_keys` in der EOS-Config. Gebraucht
# werden fortlaufende Zähler. Für PV und Hauslast gibt es am E3DC keinen
# Lebensdauer-Zähler, und die `_today`-Sensoren springen um Mitternacht auf
# null — dort helfen Riemann-Integral-Helfer in HA über die kW-Sensoren.
# Leere Einträge werden übersprungen.
METERS = {k: v for k, v in {
    'grid-import-kwh':   os.environ.get('METER_GRID_IMPORT_ENTITY', ''),
    'grid-export-kwh':   os.environ.get('METER_GRID_EXPORT_ENTITY', ''),
    'pv-production-kwh': os.environ.get('METER_PV_ENTITY', ''),
    'house-load-kwh':    os.environ.get('METER_HOUSE_ENTITY', ''),
}.items() if v}

# Optionaler Versatz je Zählerreihe, {"grid-import-kwh": 123.4, …}. Nötig, wenn
# vorher eine Historie nach EOS importiert wurde: ohne Versatz wäre der nächste
# Push ein Rückwärtssprung, für EOS ein Zählerwechsel. Fehlt die Datei, wird
# ohne Versatz gepusht.
OFFSETS_FILE = Path(__file__).parent / 'offsets.json'


def http(method, url, headers=None, body=None):
    req = urllib.request.Request(url, method=method, headers=headers or {})
    if body is not None:
        req.data = json.dumps(body).encode()
        req.add_header('Content-Type', 'application/json')
    with urllib.request.urlopen(req, timeout=20) as r:
        txt = r.read().decode()
        return json.loads(txt) if txt else {}


def ha_state(entity):
    return http('GET', f'{HASS_URL}/api/states/{entity}',
                headers={'Authorization': f'Bearer {HASS_TOKEN}'})


def numeric(state):
    raw = (state or {}).get('state')
    if raw in (None, '', 'unknown', 'unavailable'):
        return None
    try:
        return float(raw)
    except ValueError:
        return None


def poller_age_min(unit):
    """Minuten seit dem letzten erfolgreichen Lauf des Abfrage-Dienstes.

    Warum nicht `last_updated` des HA-Sensors: **HA hebt den Zeitstempel nicht
    an, wenn Zustand und Attribute unverändert sind.** Der Poller schreibt zwar
    alle 10 Minuten bedingungslos, aber bei einem geparkten Auto mit konstantem
    SoC bleibt `last_updated` stehen — gemessen 60 Minuten alt, während der
    Poller nachweislich sechsmal erfolgreich gelaufen war.

    Eine Staleness-Prüfung auf `last_updated` verwirft den Wert also genau dann,
    wenn er am stabilsten ist: nachts am Stecker. Gemessen wird deshalb der
    Schreiber.
    """
    try:
        r = subprocess.run(
            ['systemctl', 'show', unit, '-p', 'ExecMainExitTimestamp', '-p', 'ExecMainStatus'],
            capture_output=True, text=True, timeout=10)
        vals = dict(l.split('=', 1) for l in r.stdout.strip().splitlines() if '=' in l)
        if vals.get('ExecMainStatus') != '0':
            return None
        stamp = vals.get('ExecMainExitTimestamp', '').strip()
        if not stamp:
            return None
        dt = datetime.strptime(' '.join(stamp.split()[1:3]), '%Y-%m-%d %H:%M:%S')
        return (datetime.now() - dt).total_seconds() / 60
    except Exception:
        return None


def collect():
    """Alle Werte einsammeln. Fehlt einer, fehlt nur sein Key im Payload —
    der bestehende Record bleibt an der Stelle unangetastet."""
    values, notes = {}, []

    # Ladestände
    for key, entity in SOC_ENTITIES.items():
        try:
            st = ha_state(entity)
        except Exception as exc:
            notes.append(f'{entity}: {exc}')
            continue
        v = numeric(st)
        if v is None:
            notes.append(f'{entity}: kein Wert')
            continue
        # Steht der Abfrage-Dienst still, ist ein alter Wert schlimmer als
        # keiner — EOS würde auf veraltetem SoC planen. Gemessen wird der
        # Dienst, nicht der Sensor-Zeitstempel (siehe poller_age_min): letzterer
        # friert bei unverändertem SoC ein.
        if key == EV_KEY and EV_SOC_POLLER_UNIT:
            age_min = poller_age_min(EV_SOC_POLLER_UNIT)
            if age_min is None or age_min > EV_SOC_MAX_AGE_S / 60:
                stand = f'{age_min:.0f} min' if age_min is not None else 'unbekannt'
                notes.append(f'{EV_SOC_POLLER_UNIT} steht ({stand}) — Auto-SoC ausgelassen')
                continue
        values[key] = round(v / 100.0, 4)

    # Zählerstände
    try:
        offsets = json.loads(OFFSETS_FILE.read_text(encoding='utf-8'))
    except Exception:
        offsets = {}
    for key, entity in METERS.items():
        try:
            v = numeric(ha_state(entity))
        except Exception as exc:
            notes.append(f'{entity}: {exc}')
            continue
        if v is None:
            notes.append(f'{entity}: kein Wert')
            continue
        values[key] = round(v + offsets.get(key, 0.0), 4)

    return values, notes, bool(offsets)


def main():
    values, notes, has_offsets = collect()
    if not values:
        print(f"kein einziger Wert lesbar: {'; '.join(notes)}", file=sys.stderr)
        return 1

    hour = datetime.now(timezone.utc).replace(minute=0, second=0, microsecond=0)
    ts = hour.isoformat().replace('+00:00', 'Z')
    http('PUT', f'{EOS_URL}/v1/measurement/data',
         body={'start_datetime': ts, 'interval': '1 hour',
               **{k: [v] for k, v in values.items()}})

    # EOS ab 0.4.0 nimmt einen Ladestand nur, wenn er hoechstens
    # `optimization/measurement_max_age_seconds` alt ist. Der Stundenstempel
    # oben ist das fast nie — EOS plante dann mit 0 % fuer Akku und Auto
    # (gemessen 18.12.2026 gegen 0.4.1). Deshalb dort die Ladestaende
    # zusaetzlich mit dem Stempel von jetzt. Die Grenze in EOS muss ueber dem
    # Takt dieses Skripts liegen: bei 300 s und 5-Minuten-Takt fehlte der
    # Ladestand zeitweise trotzdem, 900 s passt. Scheitert das Schreiben,
    # scheitert der Lauf: ein stiller Plan mit 0 % ist schlimmer als eine rote Unit.
    socs = {k: [v] for k, v in values.items() if k.endswith('soc-factor')}
    frisch = ''
    if socs and neues_schema(EOS_URL):
        jetzt = datetime.now(timezone.utc).replace(microsecond=0)
        http('PUT', f'{EOS_URL}/v1/measurement/data',
             body={'start_datetime': jetzt.isoformat().replace('+00:00', 'Z'),
                   'interval': '5 minutes', **socs})
        frisch = ' [SoC zusaetzlich mit Stempel von jetzt]'

    soc = ', '.join(f'{k[:-len("-soc-factor")]}={v*100:.0f}%'
                    for k, v in values.items() if k.endswith('soc-factor'))
    met = ', '.join(f'{k}={v:.1f}' for k, v in values.items() if k.endswith('kwh'))
    tail = f" | {'; '.join(notes)}" if notes else ''
    print(f"OK {ts}: {soc or '(keine SoCs)'} | {met or '(keine Zähler)'}"
          f"{' [mit Versatz]' if has_offsets else ' [ohne Versatz]'}{frisch}{tail}")
    return 0


if __name__ == '__main__':
    sys.exit(main())
