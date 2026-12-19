#!/usr/bin/env python3
"""Tests fuer den Rueckweg des Override-Executors, gegen ein nachgestelltes EOS.

    python3 -m unittest discover tests

Anlass: Einmal wurde eine laufende Absicht um die Akku-Untergrenze
erweitert. Der Vorwert fehlte, der Rueckweg liess 100 % stehen, und EOS hat den
Akku zwei Tage nicht entladen.
"""
import importlib
import sys
import json
import os
import tempfile
import threading
import unittest
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

EV_MIN = 'devices/electric_vehicles/0/min_soc_percentage'
EV_MAX = 'devices/electric_vehicles/0/max_soc_percentage'
AKKU_MIN = 'devices/batteries/0/min_soc_percentage'

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))


class FalschesEos(BaseHTTPRequestHandler):
    werte: dict = {}

    def _pfad(self):
        return self.path.removeprefix('/v1/config/')

    def do_GET(self):
        self._antwort(self.werte.get(self._pfad()))

    def do_PUT(self):
        n = int(self.headers.get('Content-Length') or 0)
        self.werte[self._pfad()] = json.loads(self.rfile.read(n))
        self._antwort(None)

    def _antwort(self, wert):
        roh = json.dumps(wert).encode()
        self.send_response(200)
        self.send_header('Content-Type', 'application/json')
        self.send_header('Content-Length', str(len(roh)))
        self.end_headers()
        self.wfile.write(roh)

    def log_message(self, *a):
        pass


class RueckwegTest(unittest.TestCase):
    def setUp(self):
        FalschesEos.werte = {EV_MIN: 50, EV_MAX: 80, AKKU_MIN: 10}
        self.server = HTTPServer(('127.0.0.1', 0), FalschesEos)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.tmp = Path(tempfile.mkdtemp())
        os.environ.update({
            'EOS_URL': f'http://127.0.0.1:{self.server.server_port}',
            'EOS_OVERRIDE_ARM': '1', 'HASS_URL': '', 'HASS_TOKEN': '',
            'OVERRIDE_INTENT': str(self.tmp / 'absicht.json'),
            'OVERRIDE_STATE': str(self.tmp / 'state.json'),
            'OVERRIDE_LOG': str(self.tmp / 'log.jsonl'),
            'OVERRIDE_NOTIFY_DIR': str(self.tmp / 'drop'),
        })
        import override_executor
        self.x = importlib.reload(override_executor)
        self.uhr = datetime(2026, 11, 22, 12, 40, tzinfo=timezone.utc)
        self.x.jetzt = lambda: self.uhr

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()

    def absicht(self, eos, bis='2026-11-23T05:00:00Z'):
        (self.tmp / 'absicht.json').write_text(json.dumps(
            {'ziel': 'Test', 'gueltig_bis': bis, 'eos': eos}))

    def weiter(self, **kw):
        self.uhr += timedelta(**kw)
        return self.x.lauf()

    def test_spaeter_ergaenzter_pfad_wird_zurueckgestellt(self):
        self.absicht({EV_MIN: 100, EV_MAX: 100})
        self.x.lauf()
        self.absicht({EV_MIN: 100, EV_MAX: 100, AKKU_MIN: 100})
        self.weiter(minutes=2)
        self.assertEqual(FalschesEos.werte[AKKU_MIN], 100)
        satz = self.weiter(hours=17)
        self.assertEqual(satz['aktion'], 'rueckweg')
        self.assertEqual(FalschesEos.werte, {EV_MIN: 50, EV_MAX: 80, AKKU_MIN: 10})

    def test_entfallener_pfad_bekommt_vorwert_sofort(self):
        self.absicht({EV_MIN: 100, AKKU_MIN: 100})
        self.x.lauf()
        self.absicht({EV_MIN: 100})
        self.weiter(minutes=1)
        self.assertEqual(FalschesEos.werte[AKKU_MIN], 10)
        self.assertEqual(FalschesEos.werte[EV_MIN], 100)
        self.weiter(hours=17)
        self.assertEqual(FalschesEos.werte[EV_MIN], 50)

    def test_hoechstdauer_wandert_nicht_mit(self):
        self.absicht({AKKU_MIN: 100}, bis='2026-12-31T00:00:00Z')
        self.x.lauf()
        for _ in range(11):
            self.assertEqual(self.weiter(hours=1)['aktion'], 'angewendet')
        self.assertEqual(self.weiter(hours=1, minutes=1)['aktion'], 'rueckweg')
        self.assertEqual(FalschesEos.werte[AKKU_MIN], 10)

    def test_geaenderte_absicht_zaehlt_neu(self):
        self.absicht({AKKU_MIN: 100}, bis='2026-12-31T00:00:00Z')
        self.x.lauf()
        self.weiter(hours=11)
        self.absicht({AKKU_MIN: 90}, bis='2026-12-31T00:00:00Z')
        self.assertEqual(self.weiter(hours=2)['aktion'], 'angewendet')
        self.assertEqual(FalschesEos.werte[AKKU_MIN], 90)
        self.assertEqual(self.weiter(hours=12, minutes=1)['aktion'], 'rueckweg')
        self.assertEqual(FalschesEos.werte[AKKU_MIN], 10)


    # ── Ladeauftrag ──

    def auftrag(self, laden, **mehr):
        (self.tmp / 'absicht.json').write_text(json.dumps(
            {'ziel': 'Test', 'laden': laden, **mehr}))

    def state(self):
        return json.loads((self.tmp / 'state.json').read_text())

    def test_auftrag_sofort_landet_geprueft_im_state(self):
        self.auftrag({'ziel_soc': 90})
        self.assertEqual(self.x.lauf()['aktion'], 'angewendet')
        st = self.state()
        self.assertEqual(st['laden']['ziel_soc'], 90)
        self.assertIsNone(st['laden']['bis'])
        # EOS kennt das Ziel, max zieht mit — und bleibt ueber Laeufe stabil.
        self.weiter(minutes=1)
        self.assertEqual(FalschesEos.werte[EV_MIN], 90)
        self.assertEqual(FalschesEos.werte[EV_MAX], 90)
        # Ohne gueltig_bis endet der Auftrag nach 24 h, nicht nie.
        self.assertEqual(self.weiter(hours=23)['aktion'], 'angewendet')
        self.assertEqual(self.weiter(hours=1)['aktion'], 'rueckweg')
        self.assertEqual(FalschesEos.werte, {EV_MIN: 50, EV_MAX: 80, AKKU_MIN: 10})
        self.assertFalse(self.state().get('laden'))
        self.assertEqual(len(list((self.tmp / 'drop').glob('ladeauftrag-*.md'))), 1)

    def test_auftrag_unter_max_laesst_max_stehen(self):
        self.auftrag({'ziel_soc': 60})
        self.x.lauf()
        self.weiter(minutes=1)
        self.assertEqual(FalschesEos.werte[EV_MIN], 60)
        self.assertEqual(FalschesEos.werte[EV_MAX], 80)

    def test_auftrag_mit_uhrzeit_endet_zur_uhrzeit(self):
        self.auftrag({'ziel_soc': 80, 'bis': '2026-11-23T05:00:00Z'})
        self.x.lauf()
        self.assertEqual(self.state()['laden']['gueltig_bis'], '2026-11-23T05:00:00+00:00')
        self.assertEqual(self.weiter(hours=16)['aktion'], 'angewendet')
        self.assertEqual(self.weiter(minutes=21)['aktion'], 'rueckweg')

    def test_auftrag_mit_akku_pfad_bleibt_bei_12h(self):
        self.auftrag({'ziel_soc': 80}, eos={AKKU_MIN: 100})
        self.x.lauf()
        self.assertEqual(self.weiter(hours=12, minutes=1)['aktion'], 'rueckweg')
        self.assertEqual(FalschesEos.werte[AKKU_MIN], 10)

    def test_kaputter_auftrag_laedt_nicht(self):
        for laden in ({'ziel_soc': 'voll'}, {'ziel_soc': 80, 'bis': 'morgen frueh'}, {}):
            self.auftrag(laden)
            self.assertEqual(self.x.lauf()['aktion'], 'verworfen')
            self.assertFalse(self.state().get('laden') if (self.tmp / 'state.json').exists() else None)

    def test_auftrag_entfaellt_wenn_absicht_geloescht(self):
        self.auftrag({'ziel_soc': 100})
        self.x.lauf()
        (self.tmp / 'absicht.json').unlink()
        self.assertEqual(self.weiter(minutes=1)['aktion'], 'rueckweg')
        self.assertFalse(self.state().get('laden'))
        self.assertEqual(FalschesEos.werte[EV_MAX], 80)


class PfadMitGeraeteId(unittest.TestCase):
    """Seit EOS 0.4.x darf eine Absicht das Geraet per ID nennen."""

    def test_id_pfad_wird_wie_index_pfad_behandelt(self):
        import eos_schema
        import override_executor as o
        eos_schema._ids_cache[(o.EOS_URL, 'batteries')] = ['e3dc_s10e']
        try:
            a, hinweise = o.pruefe_gegen_rahmen({
                'gueltig_bis': (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat(),
                'eos': {'devices/batteries/e3dc_s10e/min_soc_percentage': 20,
                        'devices/batteries/fremd/min_soc_percentage': 20}})
        finally:
            eos_schema._ids_cache.pop((o.EOS_URL, 'batteries'), None)
        self.assertEqual(a['eos'], {'devices/batteries/0/min_soc_percentage': 20})
        self.assertTrue(any('fremd' in h for h in hinweise))


if __name__ == '__main__':
    unittest.main()
