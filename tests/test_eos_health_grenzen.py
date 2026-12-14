#!/usr/bin/env python3
"""Tests fuer die Grenzen-Pruefung im EOS-Zustandswaechter.

    python3 -m unittest discover tests
"""
import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import eos_health_check as H

AKKU_MIN = 'devices/batteries/0/min_soc_percentage'


def cfg(akku_min=10, akku_max=100, akku_w=4500.0, ev_w=7200.0):
    return {'devices': {
        'batteries': [{'min_soc_percentage': akku_min, 'max_soc_percentage': akku_max,
                       'max_charge_power_w': akku_w}],
        'electric_vehicles': [{'min_soc_percentage': 80, 'max_soc_percentage': 100,
                               'max_charge_power_w': ev_w}]}}


class GrenzenTest(unittest.TestCase):
    def setUp(self):
        self.state = Path(tempfile.mkdtemp()) / 'override-state.json'
        H.OVERRIDE_STATE = self.state

    def test_normalwerte_melden_nichts(self):
        self.assertEqual(H.grenzen_probleme(cfg()), {})

    def test_haengengebliebene_untergrenze_wird_gemeldet(self):
        self.state.write_text(json.dumps({'aktiv': False}))
        p = H.grenzen_probleme(cfg(akku_min=100))
        self.assertEqual(list(p), ['grenze_devices_batteries_0_min_soc_percentage'])
        self.assertIn('steht auf 100, normal ist 10', next(iter(p.values())))

    def test_aktive_absicht_auf_dem_pfad_meldet_nichts(self):
        self.state.write_text(json.dumps({'aktiv': True, 'vorwerte': {AKKU_MIN: 10}}))
        self.assertEqual(H.grenzen_probleme(cfg(akku_min=100)), {})

    def test_aktive_absicht_auf_anderem_pfad_schuetzt_nicht(self):
        self.state.write_text(json.dumps({'aktiv': True, 'vorwerte': {
            'devices/electric_vehicles/0/min_soc_percentage': 50}}))
        self.assertEqual(len(H.grenzen_probleme(cfg(akku_min=100))), 1)

    def test_auto_soc_grenzen_sind_nicht_teil_der_pruefung(self):
        self.assertEqual(H.grenzen_probleme(cfg()), {})

    def test_fehlendes_geraet_ist_kein_fehler(self):
        self.assertEqual(H.grenzen_probleme({'devices': {'batteries': []}}), {})


if __name__ == '__main__':
    unittest.main()
