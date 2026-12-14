#!/usr/bin/env python3
"""Schulferien und einen daraus abgeleiteten Fahrtag des Autos nach HA schreiben.

Hintergrund: EOS kennt für das Auto keine Abfahrtszeit und kein Fahrmuster — nur
ein statisches SoC-Band. Das Muster muss von außen kommen. Dafür braucht es die
Frage „fährt das Auto an diesem Tag?" als Entität.

Die HA-Workday-Integration deckt Wochenenden und **gesetzliche Feiertage** ab.
**Schulferien deckt sie nicht.** Wer mit dem Auto an Schultagen fährt, hat
damit rund 75 freie Tage im Jahr, die Workday nicht kennt, gegenüber etwa
11 Feiertagen.

Geschrieben werden:

  binary_sensor.schulferien   — läuft gerade eine Ferienzeit? (+ Name, Ende,
                                nächste Ferien als Attribute)
  Fahrtag heute / morgen      — Werktag UND keine Schulferien
                                (EV_DRIVEDAY_TODAY_ENTITY / …_TOMORROW_ENTITY)

Ist SCHOOL_SUBDIVISION leer, zählen Ferien nicht: Fahrtag ist dann jeder Werktag.

Voraussetzung in HA: zwei Workday-Sensoren, einer für heute und einer mit
Versatz +1 Tag für morgen (WORKDAY_ENTITY, WORKDAY_TOMORROW_ENTITY).

Quelle der Ferien ist openholidaysapi.org (keine Registrierung).

**Warum stündlich und nicht täglich:** Zustände, die per `POST /api/states`
gesetzt werden, überleben einen HA-Neustart nicht — sie sind erst nach dem
nächsten Lauf wieder da. Ein Tageslauf hieße im schlimmsten Fall 24 h ohne
Sensor. Die Ferienliste selbst wird dabei nicht jedes Mal geholt, sondern aus
einem lokalen Zwischenspeicher bedient (siehe CACHE_MAX_AGE_D).

    fahrtag_to_ha.py [--dry-run] [--refresh]
"""

import argparse
import json
import os
import sys
import urllib.parse
import urllib.request
from datetime import date, datetime, timedelta
from pathlib import Path

HASS_URL = os.environ['HASS_URL'].rstrip('/')
HASS_TOKEN = os.environ.get('HASS_TOKEN') or Path(os.environ['HASS_TOKEN_FILE']).read_text().strip()

# Bundesland nach ISO 3166-2, z. B. DE-BY. Leer = Schulferien zählen nicht.
SUBDIVISION = os.environ.get('SCHOOL_SUBDIVISION', '')
CACHE = Path(__file__).parent / 'schulferien-cache.json'
CACHE_MAX_AGE_D = 7          # Ferientermine stehen lange fest; wöchentlich reicht
WORKDAY_ENTITY = os.environ.get('WORKDAY_ENTITY', 'binary_sensor.workday_sensor')
WORKDAY_TOMORROW_ENTITY = os.environ.get('WORKDAY_TOMORROW_ENTITY', WORKDAY_ENTITY + '_morgen')
FAHRTAG_HEUTE = os.environ.get('EV_DRIVEDAY_TODAY_ENTITY') or 'binary_sensor.ev_fahrtag'
FAHRTAG_MORGEN = os.environ.get('EV_DRIVEDAY_TOMORROW_ENTITY') or 'binary_sensor.ev_fahrtag_morgen'

API = 'https://openholidaysapi.org/SchoolHolidays'


def http_json(url, headers=None, body=None, method='GET'):
    data = json.dumps(body).encode() if body is not None else None
    hdrs = dict(headers or {})
    if data:
        hdrs['Content-Type'] = 'application/json'
    req = urllib.request.Request(url, data=data, headers=hdrs, method=method)
    with urllib.request.urlopen(req, timeout=25) as r:
        raw = r.read().decode()
        return json.loads(raw) if raw else None


def fetch_holidays():
    """Rollendes Fenster statt Kalenderjahr — sonst fehlen im Dezember die
    Weihnachtsferien, die ins Folgejahr reichen."""
    today = date.today()
    params = urllib.parse.urlencode({
        'countryIsoCode': 'DE',
        'subdivisionCode': SUBDIVISION,
        'languageIsoCode': 'DE',
        'validFrom': (today - timedelta(days=30)).isoformat(),
        'validTo': (today + timedelta(days=400)).isoformat(),
    })
    raw = http_json(f'{API}?{params}')
    out = []
    for h in raw or []:
        name = (h.get('name') or [{}])[0].get('text', 'Ferien')
        if h.get('startDate') and h.get('endDate'):
            out.append({'name': name, 'start': h['startDate'], 'end': h['endDate']})
    out.sort(key=lambda x: x['start'])
    return out


def load_holidays(force=False):
    """Aus dem Zwischenspeicher, sonst holen. Ist die API nicht erreichbar, wird
    ein alter Stand weiterbenutzt — Ferientermine veralten nicht schnell, und ein
    fehlender Sensor wäre schlechter als ein eine Woche alter."""
    if not SUBDIVISION:
        return [], 'Schulferien nicht konfiguriert'
    cached, age_d = None, None
    try:
        c = json.loads(CACHE.read_text(encoding='utf-8'))
        # Ein Zwischenspeicher für ein anderes Bundesland gilt nicht.
        cached = c.get('holidays') if c.get('subdivision') == SUBDIVISION else None
        age_d = (date.today() - date.fromisoformat(c['fetched'])).days
    except Exception:
        pass

    if cached and not force and age_d is not None and age_d < CACHE_MAX_AGE_D:
        return cached, f'Zwischenspeicher ({age_d} d alt)'

    try:
        fresh = fetch_holidays()
        if fresh:
            CACHE.write_text(json.dumps(
                {'fetched': date.today().isoformat(), 'subdivision': SUBDIVISION,
                 'holidays': fresh}, indent=2, ensure_ascii=False), encoding='utf-8')
            return fresh, 'frisch geholt'
    except Exception as exc:
        if cached:
            return cached, f'API nicht erreichbar ({exc}) — alter Stand, {age_d} d'
        raise
    return cached or [], 'leer'


def classify(holidays, today=None):
    today = (today or date.today()).isoformat()
    current = next((h for h in holidays if h['start'] <= today <= h['end']), None)
    upcoming = next((h for h in holidays if h['start'] > today), None)
    return current, upcoming


def set_state(entity, state, attributes, dry=False):
    if dry:
        print(f'  [dry-run] {entity} = {state}  {attributes}')
        return
    http_json(f'{HASS_URL}/api/states/{entity}',
              headers={'Authorization': f'Bearer {HASS_TOKEN}'},
              body={'state': state, 'attributes': attributes}, method='POST')


def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('--dry-run', action='store_true')
    ap.add_argument('--refresh', action='store_true', help='Zwischenspeicher übergehen')
    args = ap.parse_args()

    holidays, source = load_holidays(force=args.refresh)
    current, upcoming = classify(holidays)
    ferien = current is not None

    ferien_attribute = {
        'friendly_name': f'Schulferien {SUBDIVISION[-2:]}',
        'device_class': None,
        'icon': 'mdi:school' if ferien else 'mdi:school-outline',
        'aktuelle_ferien': current['name'] if current else None,
        'ferien_ende': current['end'] if current else None,
        'naechste_ferien': upcoming['name'] if upcoming else None,
        'naechste_ferien_start': upcoming['start'] if upcoming else None,
        'quelle': 'openholidaysapi.org',
        'datenstand': source,
    }
    if SUBDIVISION:
        set_state('binary_sensor.schulferien', 'on' if ferien else 'off',
                  ferien_attribute, args.dry_run)

    # Heute UND morgen. Der Lookahead ist nicht Zierde: EOS plant 24 h voraus,
    # die Entscheidung über das Nachtladen fällt also am Abend für den nächsten
    # Morgen. Ein Sensor, der nur „heute" kennt, kommt dafür zu spät.
    results = []
    for tag, wd_entity, out_entity, offset in [
        ('heute', WORKDAY_ENTITY, FAHRTAG_HEUTE, 0),
        ('morgen', WORKDAY_TOMORROW_ENTITY, FAHRTAG_MORGEN, 1),
    ]:
        # Werktag kommt aus der HA-Workday-Integration. Fehlt sie, wird kein
        # Fahrtag-Sensor geschrieben — ein geratener Wert wäre schlimmer als
        # keiner, weil EOS darauf die Ladeplanung stützen soll.
        try:
            wd = http_json(f'{HASS_URL}/api/states/{wd_entity}',
                           headers={'Authorization': f'Bearer {HASS_TOKEN}'})
            werktag = wd.get('state') == 'on'
        except Exception as exc:
            print(f'  {wd_entity} nicht lesbar: {exc} — {out_entity} wird nicht gesetzt',
                  file=sys.stderr)
            continue

        cur, _ = classify(holidays, date.today() + timedelta(days=offset))
        f = cur is not None
        fahrtag = werktag and not f

        if werktag and f:
            grund = f"Schulferien ({cur['name']} bis {cur['end']})"
        elif not werktag:
            grund = 'kein Werktag (Wochenende oder Feiertag)'
        else:
            grund = 'Werktag, keine Ferien' if SUBDIVISION else 'Werktag'

        set_state(out_entity, 'on' if fahrtag else 'off', {
            'friendly_name': f"Auto Fahrtag{'' if offset == 0 else ' morgen'}",
            'icon': 'mdi:car-clock' if fahrtag else 'mdi:car-off',
            'datum': (date.today() + timedelta(days=offset)).isoformat(),
            'grund': grund,
            'werktag': werktag,
            'schulferien': f,
        }, args.dry_run)
        results.append(f"{tag}={'ja' if fahrtag else 'nein'} ({grund})")

    if not results:
        return 1
    print(f"OK Fahrtag {' | '.join(results)} | {len(holidays)} Zeiträume, {source}")
    return 0


if __name__ == '__main__':
    sys.exit(main())
