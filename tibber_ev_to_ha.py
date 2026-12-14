#!/usr/bin/env python3
"""Ladestand eines E-Autos aus der Tibber Data API nach Home Assistant.

Wozu: EOS braucht den Ladestand des Autos. Seit VW die WeConnect-Schnittstelle
für Community-Clients gesperrt hat, liefert ihn keine der freien Integrationen
mehr. Wer sein Auto in der Tibber-App verbunden hat, bekommt ihn über die
Tibber Data API (`data-api.tibber.com`, im Hintergrund Enode).

Zwei Dinge, die Zeit gekostet haben:

  * Der Ladestand kommt NUR über die Data API (REST). Das Feld
    `electricVehicles` der älteren GraphQL-API ist für so verbundene Autos leer.
    Der Weg ist homes → devices → Gerät → `storage.stateOfCharge`.
  * Fehlt ein Wert (etwa `charging.timeToFullyCharged`, sobald nicht geladen
    wird), darf er nicht als `null` nach HA gehen: HA antwortet mit HTTP 400,
    und der Lauf bräche mitten im Durchgang ab. Der Ladestand stünde noch, der
    Rest fröre ein. Fehlende Werte werden als `unknown` geschrieben.

Geschrieben werden, mit EV_ENTITY_PREFIX=ev:

    sensor.ev_soc               Ladestand in %
    sensor.ev_target_soc        Ladegrenze, die im Auto eingestellt ist
    sensor.ev_range             Reichweite in km
    sensor.ev_time_to_full      Zeit bis voll
    sensor.ev_charging_status   Ladestatus
    sensor.ev_plug_status       Stecker
    binary_sensor.ev_online     Auto erreichbar

Zugang: ein OAuth2-Client bei Tibber (TIBBER_CLIENT_ID, TIBBER_CLIENT_SECRET)
und eine Token-Datei, die das Skript selbst erneuert. Einmalige Anmeldung:

    tibber_ev_to_ha.py --login

    tibber_ev_to_ha.py [--dry-run] [--list]
"""
import argparse
import base64
import hashlib
import json
import os
import secrets
import sys
import time
import urllib.parse
import urllib.request
from pathlib import Path

HERE = Path(__file__).parent
TOKEN_FILE = Path(os.environ.get('TIBBER_TOKEN_FILE', str(HERE / '.tibber-vehicle-tokens.json')))
AUTH_URL = 'https://thewall.tibber.com/connect/authorize'
TOKEN_URL = 'https://thewall.tibber.com/connect/token'
BASE = 'https://data-api.tibber.com/v1'
SCOPE = 'openid profile email offline_access data-api-user-read data-api-vehicles-read'

PREFIX = os.environ.get('EV_ENTITY_PREFIX', 'ev')
NAME = os.environ.get('EV_NAME', 'Auto')
# Optional: Geräte-ID aus `--list`, falls mehr als ein Fahrzeug verbunden ist.
DEVICE_ID = os.environ.get('TIBBER_DEVICE_ID', '')


def client():
    try:
        return os.environ['TIBBER_CLIENT_ID'], os.environ['TIBBER_CLIENT_SECRET']
    except KeyError as ex:
        raise SystemExit(f'{ex.args[0]} fehlt in der Umgebung')


def _post_form(url, data):
    req = urllib.request.Request(url, data=urllib.parse.urlencode(data).encode(),
                                 headers={'Content-Type': 'application/x-www-form-urlencoded'})
    return json.load(urllib.request.urlopen(req, timeout=25))


def speichere_token(tok):
    """Atomar und nur für den Besitzer lesbar. Geht das Refresh-Token verloren,
    hilft nur eine neue Anmeldung."""
    tok['obtained_at'] = time.time()
    tmp = TOKEN_FILE.with_suffix('.tmp')
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, 'w') as fh:
        json.dump(tok, fh)
    os.replace(tmp, TOKEN_FILE)


def get_access_token():
    try:
        tok = json.loads(TOKEN_FILE.read_text())
    except OSError:
        raise SystemExit(f'{TOKEN_FILE} fehlt — einmal mit --login anmelden')
    # Ein noch gültiges Access-Token weiterverwenden (60 s Reserve), statt bei
    # jedem Lauf das Refresh-Token zu verbrauchen.
    if tok.get('access_token') and tok.get('obtained_at', 0) + tok.get('expires_in', 0) - 60 > time.time():
        return tok['access_token']
    cid, secret = client()
    neu = _post_form(TOKEN_URL, {'grant_type': 'refresh_token', 'refresh_token': tok['refresh_token'],
                                 'client_id': cid, 'client_secret': secret})
    neu.setdefault('refresh_token', tok['refresh_token'])   # bleibt, wenn nicht rotiert
    speichere_token(neu)
    return neu['access_token']


def login():
    """Einmalige Anmeldung: Authorization Code mit PKCE.

    Die Redirect-URI muss genau so beim OAuth-Client hinterlegt sein. Sie muss
    nicht erreichbar sein: nach der Anmeldung zeigt der Browser eine
    Fehlerseite, und die Adresszeile enthält den Code.
    """
    cid, secret = client()
    redirect = os.environ.get('TIBBER_REDIRECT_URI', 'http://localhost:8765/callback')
    verifier = secrets.token_urlsafe(48)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b'=').decode()
    state = secrets.token_urlsafe(12)
    url = AUTH_URL + '?' + urllib.parse.urlencode({
        'response_type': 'code', 'client_id': cid, 'redirect_uri': redirect, 'scope': SCOPE,
        'state': state, 'code_challenge': challenge, 'code_challenge_method': 'S256'})
    print('1. Diese Adresse im Browser öffnen und bei Tibber anmelden:\n\n' + url + '\n')
    print('2. Danach die vollständige Adresse aus der Adresszeile hier einfügen:')
    antwort = urllib.parse.parse_qs(urllib.parse.urlparse(input('> ').strip()).query)
    if antwort.get('state', [''])[0] != state:
        raise SystemExit('state stimmt nicht — abgebrochen')
    if 'code' not in antwort:
        raise SystemExit(f"keine Freigabe: {antwort.get('error', ['kein code in der Adresse'])[0]}")
    tok = _post_form(TOKEN_URL, {'grant_type': 'authorization_code', 'code': antwort['code'][0],
                                 'redirect_uri': redirect, 'client_id': cid, 'client_secret': secret,
                                 'code_verifier': verifier})
    if not tok.get('refresh_token'):
        raise SystemExit('kein Refresh-Token erhalten — fehlt der Scope offline_access am Client?')
    speichere_token(tok)
    print(f'Angemeldet. Token liegt in {TOKEN_FILE} (nur für den Besitzer lesbar).')


def api(path, at):
    req = urllib.request.Request(BASE + path, headers={'Authorization': 'Bearer ' + at})
    return json.load(urllib.request.urlopen(req, timeout=20))


def waehle_fahrzeug(devs):
    if DEVICE_ID:
        ev = next((d for d in devs if d['id'] == DEVICE_ID), None)
        if ev is None:
            raise SystemExit(f'TIBBER_DEVICE_ID {DEVICE_ID!r} nicht unter den Geräten (siehe --list)')
        return ev
    if not devs:
        raise SystemExit('kein Gerät im Tibber-Konto gefunden')
    if len(devs) > 1:
        print(f'{len(devs)} Geräte im Konto, nehme das erste — sonst TIBBER_DEVICE_ID setzen '
              '(siehe --list)', file=sys.stderr)
    return devs[0]


def hass():
    url = os.environ['HASS_URL'].rstrip('/')
    tok = os.environ.get('HASS_TOKEN') or Path(os.environ['HASS_TOKEN_FILE']).read_text().strip()
    return url, tok


def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('--login', action='store_true', help='einmalige Anmeldung bei Tibber')
    ap.add_argument('--list', action='store_true', help='verbundene Geräte zeigen und beenden')
    ap.add_argument('--dry-run', action='store_true', help='lesen und anzeigen, nichts nach HA schreiben')
    args = ap.parse_args()

    if args.login:
        login()
        return 0

    at = get_access_token()
    hid = api('/homes', at)['homes'][0]['id']
    devs = api(f'/homes/{hid}/devices', at)['devices']
    if args.list:
        for d in devs:
            info = d.get('info') or {}
            print(f"{d['id']}  {info.get('brand', '?')} {info.get('model', '?')}")
        return 0

    ev = waehle_fahrzeug(devs)
    det = api(f'/homes/{hid}/devices/' + urllib.parse.quote(ev['id'], safe=''), at)
    caps = {c['id']: c for c in det.get('capabilities', [])}
    attrs_raw = {a['id']: a['value'] for a in det.get('attributes', [])}

    def cap(cid):
        return caps.get(cid, {}).get('value')

    basis = {'last_seen': det.get('status', {}).get('lastSeen'), 'source': 'tibber-data-api'}
    rng = cap('range.remaining')
    werte = [
        (f'sensor.{PREFIX}_soc', cap('storage.stateOfCharge'),
         {'friendly_name': f'{NAME} Ladestand', 'unit_of_measurement': '%',
          'device_class': 'battery', 'state_class': 'measurement'}),
        (f'sensor.{PREFIX}_target_soc', cap('storage.targetStateOfCharge'),
         {'friendly_name': f'{NAME} Ziel-Ladestand', 'unit_of_measurement': '%'}),
        (f'sensor.{PREFIX}_range', round(rng / 1000) if rng is not None else None,
         {'friendly_name': f'{NAME} Reichweite', 'unit_of_measurement': 'km', 'device_class': 'distance'}),
        (f'sensor.{PREFIX}_time_to_full', cap('charging.timeToFullyCharged'),
         {'friendly_name': f'{NAME} Zeit bis voll', 'unit_of_measurement': 'h'}),
        (f'sensor.{PREFIX}_charging_status', cap('charging.status'),
         {'friendly_name': f'{NAME} Ladestatus'}),
        (f'sensor.{PREFIX}_plug_status', cap('connector.status'),
         {'friendly_name': f'{NAME} Stecker'}),
        (f'binary_sensor.{PREFIX}_online', 'on' if attrs_raw.get('isOnline') else 'off',
         {'friendly_name': f'{NAME} Online', 'device_class': 'connectivity'}),
    ]

    if args.dry_run:
        for entity, state, _ in werte:
            print(f"  {entity} = {'unknown' if state is None else state}")
    else:
        url, tok = hass()
        for entity, state, attrs in werte:
            body = json.dumps({'state': 'unknown' if state is None else state,
                               'attributes': {**basis, **attrs}}).encode()
            req = urllib.request.Request(f'{url}/api/states/{entity}', data=body, method='POST',
                                         headers={'Authorization': 'Bearer ' + tok,
                                                  'Content-Type': 'application/json'})
            urllib.request.urlopen(req, timeout=15).read()

    print(f"OK  SoC={cap('storage.stateOfCharge')}%  Ziel={cap('storage.targetStateOfCharge')}%  "
          f"Reichweite={round(rng / 1000) if rng else '?'}km  laden={cap('charging.status')}  "
          f"stecker={cap('connector.status')}")
    return 0


if __name__ == '__main__':
    sys.exit(main())
