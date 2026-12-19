#!/usr/bin/env python3
"""Tests fuer Abfahrtszeit und Ladebeginn in min_soc_to_eos.py (reine Rechnung).

    python3 -m unittest test_ev_fristen
"""
import os
import unittest
from datetime import datetime, timedelta, timezone

os.environ.setdefault('HASS_URL', 'http://127.0.0.1:9')
os.environ.setdefault('HASS_TOKEN', 'x')
import min_soc_to_eos as m  # noqa: E402

TZ = timezone(timedelta(hours=1))


def um(tag, stunde, minute=0):
    return datetime(2026, 12, tag, stunde, minute, tzinfo=TZ)


class FristenSoll(unittest.TestCase):
    def test_abends_gilt_der_naechste_morgen(self):
        frist, start = m.fristen_soll(um(17, 20, 15), True, True)
        self.assertEqual(frist, um(18, 7))
        self.assertIsNone(start)

    def test_vor_sieben_gilt_der_laufende_tag(self):
        frist, _ = m.fristen_soll(um(18, 5, 30), True, True)
        self.assertEqual(frist, um(18, 7))

    def test_ab_sieben_gilt_der_folgetag(self):
        frist, _ = m.fristen_soll(um(18, 7, 0), True, True)
        self.assertEqual(frist, um(19, 7))

    def test_kein_fahrtag_keine_frist(self):
        frist, start = m.fristen_soll(um(17, 20), False, True)
        self.assertIsNone(frist)
        self.assertIsNone(start)

    def test_nicht_angesteckt_vor_18_uhr_sperrt_bis_18(self):
        frist, start = m.fristen_soll(um(17, 12, 40), True, False)
        self.assertEqual(start, um(17, 18))
        self.assertEqual(frist, um(18, 7))

    def test_nicht_angesteckt_nach_18_uhr_keine_sperre(self):
        _, start = m.fristen_soll(um(17, 21), True, False)
        self.assertIsNone(start)

    def test_unbekannter_zustand_keine_sperre(self):
        _, start = m.fristen_soll(um(17, 12), True, None)
        self.assertIsNone(start)

    def test_sperre_nie_bis_nach_der_abfahrt(self):
        # 05:00, nicht angesteckt, Abfahrt 07:00 — eine Sperre bis 18:00 laege dahinter.
        frist, start = m.fristen_soll(um(18, 5), True, False)
        self.assertEqual(frist, um(18, 7))
        self.assertIsNone(start)

    def test_sperre_ohne_frist_bleibt(self):
        _, start = m.fristen_soll(um(17, 9), False, False)
        self.assertEqual(start, um(17, 18))


class Zeit(unittest.TestCase):
    def test_formen(self):
        self.assertIsNone(m._zeit(None))
        self.assertEqual(m._zeit('2026-12-19T06:00:00Z'), um(19, 7))
        self.assertEqual(m._zeit('2026-12-19T07:00:00+01:00'), um(19, 7))


if __name__ == '__main__':
    unittest.main()
