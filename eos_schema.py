#!/usr/bin/env python3
"""Bruecke zwischen den beiden Config-Schemata von EOS.

Bis 0.3 sind die Geraete Listen und werden per Index angesprochen:

    devices/electric_vehicles/0/min_soc_percentage

Ab 0.4.0 sind sie Dicts nach `device_id`; der Index-Pfad gibt 404:

    devices/electric_vehicles/ev/min_soc_percentage

Die Skripte duerfen beide Schreibweisen fuehren (`EOS_EV_CONFIG_PATH`,
`EOS_BATTERY_CONFIG_PATH`). Uebersetzt wird erst an der HTTP-Grenze, und nur,
wenn die laufende Instanz das neue Schema zeigt. So laufen dieselben Skripte
vor und nach einem Update von EOS, und nach einem Rollback.

Gemessen am 18.12.2026 gegen einen 0.3.0-dev-Stand und gegen 0.4.1.
"""
import json
import re
import urllib.error
import urllib.request

_GERAET_ID = re.compile(r'^(devices/([a-z_]+))/([^/]+)(/.*)?$')

# Felder, die EOS ab 0.4.0 unter `profile_adjustment/` fuehrt. Der alte Name ist
# dort noch lesbar (Einzelpfad), aber nicht mehr setzbar (400, "has settings that
# need the new fields") und fehlt in der Gesamt-Config. Gemessen 18.12.2026.
_FELD_NEU = {
    'max_charge_power_w': 'profile_adjustment/max_charge_power_w',
    'capacity_wh': 'profile_adjustment/nominal_capacity_wh',
    'charging_efficiency': 'profile_adjustment/charge_efficiency',
    'discharging_efficiency': 'profile_adjustment/discharge_efficiency',
}
_SPEICHER = ('batteries', 'electric_vehicles')
# Nur fuers Lesen aus der Gesamt-Config (Ontologie-Abgleich); gesetzt wird das nie.
_FELD_NEU_WR = {'max_power_w': 'profile_adjustment/nominal_power_w'}

# (eos_url, gruppe) -> Liste der device_ids (neues Schema) oder None (altes).
_ids_cache: dict = {}


def geraete(wert) -> list:
    """Geraete einer Gruppe als Liste, egal ob EOS sie als Liste oder Dict liefert."""
    if isinstance(wert, dict):
        return list(wert.values())
    return list(wert or [])


def _ids(eos_url: str, gruppe: str, timeout: int):
    key = (eos_url, gruppe)
    if key not in _ids_cache:
        try:
            with urllib.request.urlopen(f'{eos_url}/v1/config/devices/{gruppe}',
                                        timeout=timeout) as r:
                wert = json.loads(r.read().decode() or 'null')
        except urllib.error.HTTPError:
            # Die Gruppe kennt diese Instanz nicht — Pfad unveraendert lassen.
            wert = None
        _ids_cache[key] = list(wert.keys()) if isinstance(wert, dict) else None
    return _ids_cache[key]


def eos_pfad(eos_url: str, pfad: str, timeout: int = 10) -> str:
    """Config-Pfad in die Form uebersetzen, die diese EOS-Instanz versteht.

    Ein Index wird zur Geraete-ID, und die Felder aus `_FELD_NEU` wandern nach
    `profile_adjustment/` — auch wenn der Pfad das Geraet schon per ID nennt.
    Altes Schema, unbekannte Gruppe oder ein Index ohne Geraet: Pfad bleibt, wie
    er ist. Ist EOS nicht erreichbar, kommt der Netzwerkfehler (OSError) durch —
    der Aufrufer waere mit dem eigentlichen Zugriff ohnehin gescheitert.
    """
    m = _GERAET_ID.match(pfad)
    if not m:
        return pfad
    basis, gruppe, wer, rest = m.group(1), m.group(2), m.group(3), m.group(4) or ''
    ids = _ids(eos_url.rstrip('/'), gruppe, timeout)
    if ids is None:
        return pfad
    if wer.isdigit():
        if int(wer) >= len(ids):
            return pfad
        wer = ids[int(wer)]
    elif wer not in ids:
        return pfad
    if gruppe in _SPEICHER and rest[1:] in _FELD_NEU:
        rest = '/' + _FELD_NEU[rest[1:]]
    return f'{basis}/{wer}{rest}'


def index_pfad(eos_url: str, pfad: str, timeout: int = 10) -> str:
    """Gegenrichtung zu `eos_pfad`: Pfad mit `device_id` in den Index-Pfad.

    Fuer Eingaben von aussen (Absichten eines Agenten), die seit 0.4.x auch die neue
    Schreibweise tragen duerfen. Index-Pfade, unbekannte IDs und das alte Schema
    bleiben, wie sie sind; die neuen Feldnamen werden nicht zurueckuebersetzt.
    """
    m = _GERAET_ID.match(pfad)
    if not m or m.group(3).isdigit():
        return pfad
    ids = _ids(eos_url.rstrip('/'), m.group(2), timeout)
    if ids is None or m.group(3) not in ids:
        return pfad
    return f'{m.group(1)}/{ids.index(m.group(3))}{m.group(4) or ""}'


def config_wert(cfg, pfad):
    """Wert an einem Index-Pfad aus der Gesamt-Config, fuer beide Schemata.

    Wirft KeyError/IndexError/TypeError/ValueError, wenn es den Pfad nicht gibt.
    """
    m = _GERAET_ID.match(pfad)
    teile = pfad.split('/')
    wert = cfg
    for i, teil in enumerate(teile):
        if isinstance(wert, list):
            wert = wert[int(teil)]
        elif teil.isdigit() and teil not in wert:
            # Geraete als Dict nach ID — der Index zaehlt die Eintraege.
            wert = geraete(wert)[int(teil)]
        elif teil not in wert and m and i == 3 and '/'.join(teile[3:]) in (
                _FELD_NEU if m.group(2) in _SPEICHER
                else _FELD_NEU_WR if m.group(2) == 'inverters' else {}):
            karte = _FELD_NEU if m.group(2) in _SPEICHER else _FELD_NEU_WR
            for t in karte['/'.join(teile[3:])].split('/'):
                wert = wert[t]
            return wert
        else:
            wert = wert[teil]
    return wert


def neues_schema(eos_url: str, timeout: int = 10) -> bool:
    """True, wenn die Instanz Geraete nach ID fuehrt (EOS ab 0.4.0)."""
    return _ids(eos_url.rstrip('/'), 'batteries', timeout) is not None
