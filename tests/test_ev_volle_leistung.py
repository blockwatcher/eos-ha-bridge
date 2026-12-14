#!/usr/bin/env python3
"""Tests: aus dem Netz laedt der EV-Executor nie gedrosselt.

    python3 -m unittest discover tests
"""
import importlib
import sys
import os
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))


class VolleLeistungTest(unittest.TestCase):
    def setUp(self):
        tmp = Path(tempfile.mkdtemp())
        os.environ.update({'OVERRIDE_STATE': str(tmp / 'state.json'),
                           'EV_EXECUTOR_LOG': str(tmp / 'log.jsonl'),
                           'EV_EXECUTOR_ARM': '', 'HASS_URL': '', 'HASS_TOKEN': ''})
        import ev_executor
        self.x = importlib.reload(ev_executor)

    def soll(self, faktor, pv_kw=None):
        return self.x.soll_aus_anweisung({'mode': 'GRID_SUPPORT_IMPORT', 'factor': faktor}, pv_kw)

    def test_kleiner_faktor_ohne_pv_laedt_voll(self):
        for f in (0.1, 0.4, 0.7, 0.9):
            frc, amp, grund = self.soll(f, 0.0)
            self.assertEqual((frc, amp), ('2', self.x.AMP_MAX), f)
            self.assertIn('volle Leistung', grund)

    def test_pv_unbekannt_laedt_voll(self):
        self.assertEqual(self.soll(0.3, None)[:2], ('2', self.x.AMP_MAX))

    def test_pv_deckt_gedrosselte_leistung_bleibt_beim_faktor(self):
        # Faktor 0,5 → 8 A → 3,6 kW
        frc, amp, grund = self.soll(0.5, 4.0)
        self.assertEqual((frc, amp), ('2', 8))
        self.assertIn('PV liefert', grund)

    def test_pv_zu_klein_laedt_voll(self):
        self.assertEqual(self.soll(0.5, 3.0)[:2], ('2', self.x.AMP_MAX))

    def test_faktor_eins_unveraendert(self):
        self.assertEqual(self.soll(1.0, 0.0)[:2], ('2', self.x.AMP_MAX))

    def test_idle_und_keine_anweisung_unveraendert(self):
        self.assertEqual(self.x.soll_aus_anweisung({'mode': 'IDLE'})[:2], ('1', None))
        self.assertEqual(self.x.soll_aus_anweisung(None)[:2], ('0', None))


if __name__ == '__main__':
    unittest.main()
