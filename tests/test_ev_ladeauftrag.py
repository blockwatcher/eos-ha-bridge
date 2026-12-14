#!/usr/bin/env python3
"""Tests fuer den Ladeauftrag im EV-Executor: wann er EOS ueberstimmt.

    python3 -m unittest discover tests
"""
import importlib
import sys
import json
import os
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

JETZT = datetime(2026, 11, 26, 14, 20, tzinfo=timezone.utc)
STUNDE = JETZT.replace(minute=0)


class LadeauftragTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        os.environ.update({'OVERRIDE_STATE': str(self.tmp / 'state.json'),
                           'EV_EXECUTOR_LOG': str(self.tmp / 'log.jsonl'),
                           'EV_EXECUTOR_ARM': '', 'HASS_URL': '', 'HASS_TOKEN': ''})
        import ev_executor
        self.x = importlib.reload(ev_executor)
        self.soc = '29'
        self.x.ha_get = lambda e: self.soc
        # Preise fallen von Stunde zu Stunde, 02 und 03 UTC sind besonders billig.
        self.preise = {STUNDE + timedelta(hours=h): 0.50 - h / 100 for h in range(20)}
        for h in (12, 13):
            self.preise[STUNDE + timedelta(hours=h)] = 0.10
        self.preise[STUNDE] = 0.60
        self.x.eos_preise = lambda: self.preise

    def state(self, laden, aktiv=True):
        (self.tmp / 'state.json').write_text(json.dumps({'aktiv': aktiv, 'laden': laden}))

    def entscheide(self, ziel, bis=None, jetzt=JETZT):
        return self.x.uebersteuern({'ziel_soc': ziel, 'bis': bis}, jetzt, {})

    def test_state_wird_nur_gueltig_gelesen(self):
        self.assertIsNone(self.x.ladeauftrag(JETZT))                      # keine Datei
        ok = {'ziel_soc': 80, 'bis': None, 'gueltig_bis': '2026-11-27T00:00:00+00:00'}
        self.state(ok)
        self.assertEqual(self.x.ladeauftrag(JETZT)['ziel_soc'], 80)
        self.state(ok, aktiv=False)
        self.assertIsNone(self.x.ladeauftrag(JETZT))
        self.state(ok)
        self.assertIsNone(self.x.ladeauftrag(JETZT + timedelta(hours=10)))  # Frist um
        self.state({'ziel_soc': 80})                                       # ohne Frist
        self.assertIsNone(self.x.ladeauftrag(JETZT))
        self.state(None)
        self.assertIsNone(self.x.ladeauftrag(JETZT))

    def test_sofort_laedt_bis_zum_ziel(self):
        self.assertEqual(self.entscheide(80)[:2], ('2', 16))
        self.soc = '80'
        self.assertEqual(self.entscheide(80)[0], '1')
        self.soc = 'unavailable'
        self.assertEqual(self.entscheide(80)[0], '2')

    def test_frist_waehlt_billige_stunden(self):
        bis = STUNDE + timedelta(hours=16)        # 06:00 UTC
        # 29 → 50 %: 12,6 kWh, mit Reserve ~2,2 h → 02, 03 UTC und die naechstbillige (15 UTC).
        self.assertIsNone(self.entscheide(50, bis))                        # jetzt teuer: EOS
        self.assertEqual(self.entscheide(50, bis, STUNDE + timedelta(hours=12, minutes=5))[0], '2')
        self.assertIsNone(self.entscheide(50, bis, STUNDE + timedelta(hours=8)))

    def test_frist_spaetester_beginn(self):
        bis = JETZT + timedelta(hours=2)
        self.assertEqual(self.entscheide(80, bis)[0], '2')                 # 4+ h noetig
        self.assertIn('spaetester', self.entscheide(80, bis)[2])

    def test_frist_ohne_preise_laedt(self):
        self.preise = {}
        self.assertEqual(self.entscheide(50, STUNDE + timedelta(hours=16))[0], '2')

    def test_frist_ziel_erreicht(self):
        self.soc = '51'
        self.assertEqual(self.entscheide(50, STUNDE + timedelta(hours=16))[0], '1')


if __name__ == '__main__':
    unittest.main()
