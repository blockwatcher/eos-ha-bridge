#!/usr/bin/env python3
"""Winterreserve im Akku-Executor: an der Grenze nicht weiter entladen."""
import os
import sys
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
os.environ['BATTERY_RESERVE_SOC'] = '20'
import battery_executor as b  # noqa: E402

WINTER = datetime(2026, 12, 19, 9, 0, tzinfo=timezone.utc)
SOMMER = datetime(2027, 6, 19, 9, 0, tzinfo=timezone.utc)
EIGEN = {'mode': 'SELF_CONSUMPTION'}


def ist(soc, mode=b.NORMAL, entladen=0.0, export=0.0):
    return {'soc': soc, 'mode': mode, 'entladen': entladen, 'export': export,
            'pv': 0.0, 'haus': 0.5, 'goe_w': 0}


class Reserve(unittest.TestCase):
    def test_ueber_der_reserve_normal(self):
        self.assertEqual(b.entscheide(EIGEN, ist(21, entladen=1.0), WINTER, {})[0], b.NORMAL)

    def test_an_der_reserve_entladen_stoppt(self):
        satz = {}
        mode, _, grund = b.entscheide(EIGEN, ist(20, entladen=1.0), WINTER, satz)
        self.assertEqual(mode, b.IDLE)
        self.assertIn('Winterreserve', grund)
        self.assertEqual(satz['reserve']['grenze'], 20)

    def test_leerlauf_bleibt_ohne_ueberschuss(self):
        self.assertEqual(b.entscheide(EIGEN, ist(4, mode=b.IDLE), WINTER, {})[0], b.IDLE)

    def test_ueberschuss_darf_laden(self):
        self.assertEqual(b.entscheide(EIGEN, ist(4, mode=b.IDLE, export=1.0), WINTER, {})[0], b.NORMAL)

    def test_ohne_anweisung_gilt_die_reserve_auch(self):
        self.assertEqual(b.entscheide(None, ist(10, entladen=1.0), WINTER, {})[0], b.IDLE)

    def test_im_sommer_keine_reserve(self):
        self.assertEqual(b.entscheide(EIGEN, ist(10, entladen=1.0), SOMMER, {})[0], b.NORMAL)

    def test_ohne_ladestand_keine_sperre(self):
        self.assertEqual(b.entscheide(EIGEN, ist(None, entladen=1.0), WINTER, {})[0], b.NORMAL)

    def test_netzladen_unter_reserve_auch_wenn_es_sich_nicht_rechnet(self):
        with mock.patch.object(b, 'preise', return_value=(0.40, 0.30)):
            a = {'mode': 'FORCED_CHARGE', 'factor': 1.0}
            self.assertEqual(b.entscheide(a, ist(4), WINTER, {})[0], b.CHARGE)
            # Ueber der Reserve entscheidet wieder der Preis.
            self.assertNotEqual(b.entscheide(a, ist(30), WINTER, {})[0], b.CHARGE)
            self.assertNotEqual(b.entscheide(a, ist(4), SOMMER, {})[0], b.CHARGE)


if __name__ == '__main__':
    unittest.main()
