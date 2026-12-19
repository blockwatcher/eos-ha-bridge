#!/usr/bin/env python3
"""Setzt EOS' `min_soc_percentage` für das Auto nach Fahrtag und Preislage.

EOS kennt für das Auto weder Abfahrtszeit noch Fahrtage — nur ein statisches
SoC-Band und die Strafe `ev_soc_miss`. Ohne Zutun hält es also an jedem Tag
denselben Mindeststand vor. Dieses Skript bewegt den Mindeststand:

    Grundwert                                → MIN_SOC_FAHRTAG / MIN_SOC_RUHETAG

    ein teurer Tag in den nächsten 4 Tagen   → 80 %
    zwei teure Tage                          → 90 %
    drei oder mehr                           → 100 %

"Teuer" heißt: das billigste 7-Stunden-Fenster dieses Tages (18 Uhr am
Vorabend bis 18 Uhr) liegt mindestens EV_TEUER_CT über dem billigsten Fenster
der nächsten 24 h. Verglichen wird bewusst Fenster gegen Fenster, nicht der
Tagesmittelwert: das Auto lädt auch an einem teuren Tag in dessen billigsten
Stunden. Teuer ist ein Tag also nur, wenn selbst die zu teuer sind. 7 h ≈ ein
voller Ladevorgang mit 7,2 kW. Quelle ist EpexPredictor, dieselbe Prognose,
die tibber_to_eos.py anhängt.

Am Wochenende gilt eine eigene Untergrenze (MIN_SOC_WOCHENENDE, 0 = aus): Ist
der maßgebliche Tag ein Samstag oder Sonntag, wird das Ziel darauf angehoben,
egal was die Preisregeln sagen — auch die Warte-Regel senkt es dann nicht.
Damit bis zum Morgen wirklich geladen ist, holt ev_executor.py am Wochenende
genauso nach wie vor Fahrtagen.

Liegt das Ziel über 80 %, wird EOS' max_soc mit angehoben. Liegt es über der
Ladegrenze, die im Auto selbst eingestellt ist (EV_CHARGE_LIMIT_ENTITY), legt
das Skript einen Hinweis nach NOTIFY_DIR: Empfehlung, die Grenze in der App
des Autos hochzusetzen. Endet die Phase, folgt einmal die Empfehlung, sie
zurückzustellen.

Läuft gerade eine Absicht (override_executor.py) auf min_soc oder max_soc des
Autos, ändert dieses Skript nichts. Sonst überschriebe es das Ziel nach
spätestens 30 Minuten, und der Rückweg der Absicht würde danach einen
veralteten Vorwert zurückschreiben.

**Welcher Tag zählt.** Nicht „heute", sondern der nächste Morgen, an dem das
Auto losfährt. Vor 07:00 ist das der laufende Tag, danach der folgende. Sonst
stünde die Grenze abends noch auf dem Wert des zu Ende gehenden Tages — und
genau in der Nacht davor müsste EOS laden. Der Lookahead ist der Kern dieser
Brücke, nicht ein Detail.

Geschrieben wird nur bei Änderung: jeder Config-Schreibvorgang zieht ein
Speichern auf Platte nach sich, und ein unveränderter Wert alle 15 Minuten wäre
nur Verschleiß.

**Abfahrtszeit und Ladebeginn (Trockenlauf seit 2026-12-18).** EOS ab 0.4.0
kennt beides selbst: `min_soc_deadline_datetime` (bis wann das Ziel erreicht
sein muss) und `charge_start_datetime` (ab wann das Auto laden kann). Damit
könnte der Planer übernehmen, was die Nachhol-Regel in ev_executor.py heute
von Hand macht. Dieses Skript rechnet beide Zeitpunkte bei jedem Lauf aus und
schreibt sie in `ev-fristen-trockenlauf.jsonl` — an EOS gehen sie nur mit
`EV_FRISTEN_ARM=1`. Regeln:

    Abfahrt      nächster Morgen 07:00, wenn er Fahrtag oder Wochenende ist
                 (dieselbe Regel wie `abfahrt()` in ev_executor.py), sonst keine
    Ladebeginn   Auto nicht angesteckt und es ist vor EV_ANSTECK_H Uhr (18)
                 → heute EV_ANSTECK_H:00; sonst keiner

Die Ansteckzeit 18 Uhr ist eine Annahme, kein Messwert; das Protokoll hält den
Ansteck-Zustand je Lauf fest, damit sie sich später daran prüfen lässt.
Gemessen an der Testinstanz (18.12.2026): verpasst das Auto die Frist, lädt
EOS danach NICHT weiter. Die Nachhol-Regel bleibt deshalb bestehen.

    min_soc_to_eos.py [--dry-run]
"""

import argparse
import json
import os
import sys
import urllib.error
import urllib.request
from collections import defaultdict
from datetime import datetime, time, timedelta, timezone
from pathlib import Path

from eos_schema import eos_pfad

EOS_URL = os.environ.get('EOS_URL', 'http://127.0.0.1:8503').rstrip('/')
HASS_URL = os.environ['HASS_URL'].rstrip('/')
HASS_TOKEN = os.environ.get('HASS_TOKEN') or Path(os.environ['HASS_TOKEN_FILE']).read_text().strip()

SOC_FAHRTAG = int(os.environ.get('MIN_SOC_FAHRTAG', '50'))
SOC_RUHETAG = int(os.environ.get('MIN_SOC_RUHETAG', '50'))
# Untergrenze, wenn der maßgebliche Tag ein Samstag oder Sonntag ist. 0 = aus.
SOC_WOCHENENDE = int(os.environ.get('MIN_SOC_WOCHENENDE', '80'))

# Preis-Stufen: Anzahl teurer Tage → min_soc. Mehr Tage als die größte Stufe
# nehmen die größte.
STUFEN = {1: 80, 2: 90, 3: 100}
TEUER_CT = float(os.environ.get('EV_TEUER_CT', '5'))   # brutto, ct/kWh
# Unter diesem Endpreis wird immer auf BILLIG_ZIEL geladen: der Vergleich mit
# einem Festtarif — billiger als der ist immer gut.
BILLIG_EUR = float(os.environ.get('EV_BILLIG_EUR', '0.35'))
BILLIG_ZIEL = 80
# Obergrenze, wenn Tage nur gegen den üblichen Preis teuer sind (teure Phase
# mittendrin, kein Preisunterschied absehbar).
ABS_MAX = int(os.environ.get('EV_ABS_MAX', '80'))
# Warten auf einen billigeren Tag (meist das Wochenende): nur so viel, wie das
# Auto bis dahin braucht: Reserve plus Verbrauch je Fahrtag, beides in
# Prozentpunkten des Akkus.
WARTE_RESERVE = int(os.environ.get('EV_WAIT_RESERVE_PCT', '20'))
VERBRAUCH_FAHRTAG = int(os.environ.get('EV_DRIVEDAY_USE_PCT', '15'))
REF_TAGE = 30
REF_URL = 'https://api.energy-charts.info/price?bzn=DE-LU&start={a}&end={b}'
TIBBER_FILE = os.environ.get(
    'PRICE_EOS_FILE', str(Path(__file__).parent / 'eos-import' / 'tibber-prices.json'))
DEFAULT_AUFSCHLAG = float(os.environ.get('PRICE_OFFSET_DEFAULT', '0.1728'))
FENSTER_H = 7
TAGE_VORAUS = 4
MAX_SOC_GRUND = 80
VAT = 1.19
FORECAST_URL = os.environ.get(
    'PRICE_FORECAST_URL',
    'https://epexpredictor.batzill.com/prices?region=DE&hours=120&unit=EUR_PER_KWH')

BRIDGE = Path(__file__).parent
OVERRIDE_STATE = Path(os.environ.get('OVERRIDE_STATE', str(BRIDGE / 'override-state.json')))
EMPFEHLUNG_STATE = BRIDGE / 'ev-ladegrenze-state.json'
REF_CACHE = BRIDGE / 'ev-preisreferenz.json'
ZIEL_STATE = BRIDGE / 'ev-ziel-state.json'
NOTIFY_DIR = os.environ.get('NOTIFY_DIR', '')
ENT_FAHRTAG_HEUTE = os.environ.get('EV_DRIVEDAY_TODAY_ENTITY') or 'binary_sensor.ev_fahrtag'
ENT_FAHRTAG_MORGEN = os.environ.get('EV_DRIVEDAY_TOMORROW_ENTITY') or 'binary_sensor.ev_fahrtag_morgen'
# Ladegrenze, die im Auto selbst eingestellt ist (%). Leer = nicht prüfen.
ENT_LADEGRENZE = os.environ.get('EV_CHARGE_LIMIT_ENTITY', '')

# Vor dieser Stunde zählt der laufende Tag, danach der folgende.
ABFAHRT_H = int(os.environ.get('EV_DEPARTURE_HOUR', '7'))

# Config-Pfad des Autos in EOS: bis 0.3 per Index, ab 0.4 per Geräte-ID.
EV_CFG = os.environ.get('EOS_EV_CONFIG_PATH', 'devices/electric_vehicles/0').strip('/')
CONFIG_PATH = f'{EV_CFG}/min_soc_percentage'
MAX_PATH = f'{EV_CFG}/max_soc_percentage'

# Abfahrtszeit und Ladebeginn an EOS geben (ab 0.4.0). Ohne ARM nur Protokoll.
FRISTEN_ARM = os.environ.get('EV_FRISTEN_ARM', '') == '1'
FRISTEN_LOG = Path(os.environ.get('EV_FRISTEN_LOG', str(BRIDGE / 'ev-fristen-trockenlauf.jsonl')))
# Ab dieser Stunde gilt ein nicht angestecktes Auto als wieder da.
ANSTECK_H = int(os.environ.get('EV_ANSTECK_H', '18'))
# on = Auto ist angesteckt. Leer = unbekannt, dann wird kein Ladebeginn gesetzt.
ENT_CAR = os.environ.get('EV_PLUGGED_ENTITY') or (
    f"binary_sensor.{os.environ['GOE_PREFIX']}_car_0" if os.environ.get('GOE_PREFIX') else '')
FRIST_FELD = 'min_soc_deadline_datetime'
START_FELD = 'charge_start_datetime'


def http(method, url, headers=None, body=None, null=False):
    # null=True schickt auch `None` als JSON-null (ein Feld in EOS leeren).
    data = json.dumps(body).encode() if body is not None or null else None
    hdrs = dict(headers or {})
    if data:
        hdrs['Content-Type'] = 'application/json'
    req = urllib.request.Request(url, data=data, headers=hdrs, method=method)
    with urllib.request.urlopen(req, timeout=25) as r:
        raw = r.read().decode()
        return json.loads(raw) if raw else None


def ha_bool(entity):
    d = http('GET', f'{HASS_URL}/api/states/{entity}',
             {'Authorization': f'Bearer {HASS_TOKEN}'})
    state = (d or {}).get('state')
    if state not in ('on', 'off'):
        raise RuntimeError(f'{entity} = {state!r}')
    return state == 'on', (d or {}).get('attributes', {})


def current_ev():
    ev = http('GET', f'{EOS_URL}/v1/config/{eos_pfad(EOS_URL, EV_CFG)}')
    if not isinstance(ev, dict):
        raise RuntimeError(f'kein Auto unter {EV_CFG} in der EOS-Config')
    return ev


def fristen_soll(now, faehrt, angesteckt):
    """(Abfahrt, Ladebeginn) als Zeitpunkte mit Zeitzone oder None.

    now         Ortszeit mit Zeitzone
    faehrt      True, wenn der maßgebliche Morgen Fahrtag oder Wochenende ist
    angesteckt  True/False, None = unbekannt (dann kein Ladebeginn: lieber
                planen, als wäre das Auto da, als eine Sperre raten)
    """
    tag = now.date() if now.hour < ABFAHRT_H else now.date() + timedelta(days=1)
    frist = (datetime(tag.year, tag.month, tag.day, ABFAHRT_H, tzinfo=now.tzinfo)
             if faehrt else None)
    start = None
    if angesteckt is False and now.hour < ANSTECK_H:
        start = now.replace(hour=ANSTECK_H, minute=0, second=0, microsecond=0)
        if frist is not None and start >= frist:
            start = None        # eine Sperre bis nach der Abfahrt ergibt keinen Plan
    return frist, start


def _zeit(wert):
    """EOS-Zeitangabe als Zeitpunkt mit Zeitzone, None bleibt None."""
    if not wert:
        return None
    t = datetime.fromisoformat(str(wert).replace('Z', '+00:00'))
    return t if t.tzinfo else t.astimezone()


def fristen_lauf(now, faehrt, ev, ziel, dry_run):
    """Abfahrt und Ladebeginn ausrechnen, protokollieren und (nur scharf) setzen.

    Scheitert hier etwas, bleibt das Ladeziel davon unberührt: Rückgabe ist nur
    ein Text für die Ausgabe.
    """
    try:
        try:
            angesteckt = ha_bool(ENT_CAR)[0] if ENT_CAR else None
        except Exception:
            angesteckt = None
        frist, start = fristen_soll(now.astimezone(), faehrt, angesteckt)
        kann = FRIST_FELD in ev and START_FELD in ev      # EOS ab 0.4.0
        ist_frist, ist_start = _zeit(ev.get(FRIST_FELD)), _zeit(ev.get(START_FELD))
        aendern = [(feld, soll) for feld, soll, ist in
                   ((FRIST_FELD, frist, ist_frist), (START_FELD, start, ist_start))
                   if soll != ist]
        scharf = FRISTEN_ARM and kann and not dry_run
        satz = {'ts': now.astimezone().isoformat(timespec='seconds'),
                'modus': 'scharf' if scharf else 'trocken',
                'angesteckt': angesteckt, 'faehrt': faehrt, 'ziel': ziel,
                'abfahrt': frist.isoformat() if frist else None,
                'ladebeginn': start.isoformat() if start else None,
                'eos_abfahrt': ist_frist.isoformat() if ist_frist else None,
                'eos_ladebeginn': ist_start.isoformat() if ist_start else None,
                'eos_kann': kann}
        if scharf and aendern:
            for feld, soll in aendern:
                pfad = eos_pfad(EOS_URL, f'{EV_CFG}/{feld}')
                http('PUT', f'{EOS_URL}/v1/config/{pfad}',
                     body=soll.isoformat() if soll else None, null=True)
            http('PUT', f'{EOS_URL}/v1/config/file')
            satz['gesetzt'] = [feld for feld, _ in aendern]
        if not dry_run:
            with FRISTEN_LOG.open('a', encoding='utf-8') as f:
                f.write(json.dumps(satz, ensure_ascii=False) + '\n')
        text = (f"Abfahrt {frist:%a %H:%M}" if frist else 'keine Abfahrt') + ', ' + \
               (f"Ladebeginn {start:%H:%M}" if start else 'kein Ladebeginn') + \
               f" (angesteckt: {'?' if angesteckt is None else 'ja' if angesteckt else 'nein'})"
        if not kann:
            return f'Fristen [EOS kennt die Felder nicht]: {text}'
        if scharf:
            return f"Fristen: {text}" + (' — gesetzt' if aendern else ' — unverändert')
        return f"Fristen [Trockenlauf]: würde setzen: {text}"
    except Exception as exc:                                 # noqa: BLE001
        return f'Fristen nicht berechnet ({type(exc).__name__}: {exc})'


def override_aktiv():
    """True, wenn eine Absicht gerade min/max_soc des Autos hält."""
    try:
        st = json.loads(OVERRIDE_STATE.read_text())
    except (OSError, ValueError):
        return False
    if not st.get('aktiv'):
        return False
    pfade = (st.get('vorwerte') or {}).keys()
    return any(p in (CONFIG_PATH, MAX_PATH) for p in pfade)


def _stundenpreise_prognose():
    """{Stunde (lokal): Börsenpreis €/kWh} aus EpexPredictor."""
    with urllib.request.urlopen(FORECAST_URL, timeout=30) as r:
        slots = json.load(r).get('prices') or []
    stunden = defaultdict(list)
    for sl in slots:
        try:
            t = datetime.fromisoformat(sl['startsAt'].replace('Z', '+00:00')).astimezone()
            stunden[t.replace(minute=0, second=0, microsecond=0)].append(float(sl['total']))
        except (KeyError, TypeError, ValueError):
            continue
    return {t: sum(v) / len(v) for t, v in stunden.items()}


def _fenster(preis, von, bis):
    """Mittel der FENSTER_H billigsten Stunden in [von, bis), oder None."""
    v = sorted(p for t, p in preis.items() if von <= t < bis)
    return sum(v[:FENSTER_H]) / FENSTER_H if len(v) >= 18 else None


def _tagesfenster(preis, tag):
    """Ladefenster eines Tages: 18 Uhr am Vorabend bis 18 Uhr."""
    start = datetime.combine(tag, time(0)).astimezone() - timedelta(hours=6)
    return _fenster(preis, start, start + timedelta(hours=24))


def preisreferenz():
    """Üblicher Preis: Median der täglichen Ladefenster der letzten REF_TAGE (Börse, €/kWh).

    Aus den eingetretenen Börsenpreisen (energy-charts), einmal am Tag
    gerechnet und zwischengespeichert. So wandert der Maßstab mit Jahreszeit
    und Preisniveau mit — eine feste Zahl wäre in einem teuren Winter an
    jedem Tag überschritten.
    """
    heute = datetime.now().date().isoformat()
    try:
        c = json.loads(REF_CACHE.read_text())
        if c.get('datum') == heute:
            return c['ref']
    except (OSError, ValueError, KeyError):
        pass
    ende = datetime.now().astimezone().replace(hour=0, minute=0, second=0, microsecond=0)
    anfang = ende - timedelta(days=REF_TAGE + 1)
    url = REF_URL.format(a=anfang.date().isoformat(), b=ende.date().isoformat())
    with urllib.request.urlopen(url, timeout=60) as r:
        d = json.load(r)
    stunden = defaultdict(list)
    for ts, v in zip(d.get('unix_seconds', []), d.get('price', [])):
        if v is not None:
            t = datetime.fromtimestamp(ts).astimezone().replace(minute=0, second=0, microsecond=0)
            stunden[t].append(v / 1000.0)
    preis = {t: sum(v) / len(v) for t, v in stunden.items()}
    fenster = [f for i in range(1, REF_TAGE + 1)
               if (f := _tagesfenster(preis, (anfang + timedelta(days=i)).date())) is not None]
    if len(fenster) < REF_TAGE // 2:
        raise RuntimeError(f'nur {len(fenster)} Tage Preisgeschichte')
    ref = sorted(fenster)[len(fenster) // 2]
    REF_CACHE.write_text(json.dumps({'datum': heute, 'ref': ref, 'tage': len(fenster)}))
    return ref


def tibber_aufschlag(preis):
    """Tibbers additiver Aufschlag auf 1,19 × Börse, aus den Stunden, die beide kennen."""
    try:
        d = json.loads(Path(TIBBER_FILE).read_text())
        start = datetime.fromisoformat(d['start_datetime']).replace(tzinfo=timezone.utc)
        diffs = sorted(
            w * 1000 - VAT * preis[t]
            for i, w in enumerate(d['elecprice_marketprice_wh'])
            if (t := (start + timedelta(hours=i)).astimezone()) in preis)
        if len(diffs) >= 6:
            return diffs[len(diffs) // 2]
    except (OSError, ValueError, KeyError):
        pass
    return DEFAULT_AUFSCHLAG


def preislage(now):
    """Bewertet die nächsten Tage für das Auto. Gibt ein dict zurück, oder None + Fehler.

    Alle Vergleiche laufen über Ladefenster (billigste 7 h), nicht über
    Tagesmittel: das Auto lädt an jedem Tag in dessen billigsten Stunden.
      rel_ct  Tag gegen die nächsten 24 h            → Vorladen / Warten
      abs_ct  Tag gegen den üblichen Preis (30 Tage) → teure Phase, auch mittendrin
    """
    try:
        preis = _stundenpreise_prognose()
    except Exception as exc:
        return None, f'Preisprognose nicht abrufbar ({exc})'
    jetzt = now.astimezone()
    jetzt24 = _fenster(preis, jetzt - timedelta(hours=1), jetzt + timedelta(hours=24))
    if jetzt24 is None:
        return None, 'Prognose deckt die nächsten 24 h nicht ab'
    try:
        ref = preisreferenz()
    except Exception as exc:
        ref = None
        print(f'  Preisreferenz nicht verfügbar ({exc}) — nur relativer Vergleich',
              file=sys.stderr)
    aufschlag = tibber_aufschlag(preis)
    tage = []
    for i in range(1, TAGE_VORAUS + 1):
        tag = (jetzt + timedelta(days=i)).date()
        f = _tagesfenster(preis, tag)
        if f is None:
            continue
        rel = (f - jetzt24) * VAT * 100
        abs_ = (f - ref) * VAT * 100 if ref is not None else None
        # Absolut teuer zählt nur, wenn der Tag nicht zugleich billiger ist als
        # die nächsten 24 h — sonst würde eine teure Phase das Auto vor einem
        # Tag vollladen, an dem es billiger ginge.
        teuer = rel >= TEUER_CT or (abs_ is not None and abs_ >= TEUER_CT and rel > -TEUER_CT)
        tage.append({'tag': tag, 'rel': rel, 'abs': abs_, 'teuer': teuer,
                     'billiger': rel <= -TEUER_CT})
    return {'tage': tage, 'jetzt24_brutto': aufschlag + VAT * jetzt24,
            'ref_brutto': aufschlag + VAT * ref if ref is not None else None}, None


def fahrtage_bis(tag, now):
    """Werktage, an denen das Auto bis zum Ladetag noch fährt (Ferien nicht abgezogen)."""
    erster = now.date() if now.hour < ABFAHRT_H else now.date() + timedelta(days=1)
    n, d = 0, erster
    while d < tag:
        n += d.weekday() < 5
        d += timedelta(days=1)
    return n


def ziel_aus_lage(lage, grund_ziel, now):
    """(Ziel, Begründung). Reihenfolge: teure Tage > billige Stunde jetzt > warten > Grundwert."""
    tage = lage['tage']
    teuer = sum(t['teuer'] for t in tage)
    if teuer:
        z = STUFEN[min(teuer, max(STUFEN))]
        if not any(t['rel'] >= TEUER_CT for t in tage) and z > ABS_MAX:
            # Teuer nur gegen das Übliche, nicht gegen die nächsten 24 h: Vollladen
            # sichert dann nur gegen weiter steigende Preise ab, es spart nichts.
            return max(grund_ziel, ABS_MAX), (
                f'{teuer} Tage über dem Üblichen, aber nicht teurer als jetzt → {ABS_MAX} %')
        return max(grund_ziel, z), f'{teuer} teure Tage voraus → {z} %'
    if lage['jetzt24_brutto'] < BILLIG_EUR:
        return max(grund_ziel, BILLIG_ZIEL), (
            f"billigste Stunden bis morgen {lage['jetzt24_brutto']*100:.1f} ct < "
            f'{BILLIG_EUR*100:.0f} ct → {BILLIG_ZIEL} %')
    billig = next((t for t in tage if t['billiger']), None)
    if billig:
        bedarf = WARTE_RESERVE + VERBRAUCH_FAHRTAG * fahrtage_bis(billig['tag'], now)
        z = min(grund_ziel, bedarf)
        if z < grund_ziel:
            return z, (f"{billig['tag']:%a %d.%m.} {billig['rel']:+.1f} ct billiger → "
                       f'nur Bedarf bis dahin, {z} %')
    return grund_ziel, 'keine Preisbesonderheit'


def info_text(lage):
    teile = []
    for t in lage['tage']:
        a = f", übl. {t['abs']:+.1f}" if t['abs'] is not None else ''
        teile.append(f"{t['tag']:%a %d.}: {t['rel']:+.1f}{a} ct{' TEUER' if t['teuer'] else ''}")
    ref = lage['ref_brutto']
    return (f"24h {lage['jetzt24_brutto']*100:.1f} ct"
            + (f", üblich {ref*100:.1f} ct" if ref is not None else '') + ' | ' + '; '.join(teile))


def empfehlung(ziel, auto_grenze, info, dry_run, wochenende=False):
    """Hinweis, wenn die Ladegrenze im Auto das Ziel deckelt — einmal je Phase."""
    try:
        st = json.loads(EMPFEHLUNG_STATE.read_text())
    except (OSError, ValueError):
        st = {}
    empfohlen = st.get('empfohlen')
    text = None
    if auto_grenze is not None and ziel > auto_grenze and empfohlen != ziel:
        if wochenende:
            text = (f'Am Wochenende soll das Auto mindestens {ziel} % haben, im Auto ist '
                    f'die Ladegrenze aber auf {auto_grenze:.0f} % gestellt — mehr lädt es '
                    f'nicht.\n\n**Empfehlung:** in der App des Autos die Ladegrenze dauerhaft '
                    f'auf {ziel} % stellen.')
        else:
            text = (f'Die Preisprognose sieht teure Tage voraus ({info}). EOS soll das '
                    f'Auto deshalb auf {ziel} % laden, im Auto ist die Ladegrenze aber auf '
                    f'{auto_grenze:.0f} % gestellt.\n\n**Empfehlung:** in der App des Autos die '
                    f'Ladegrenze auf {ziel} % stellen.')
        neu = {'empfohlen': ziel}
    # Zurückstellen nur, wenn über die Grundgrenze hinaus empfohlen wurde. Eine
    # Empfehlung bis MAX_SOC_GRUND (Wochenende, 80er-Stufe) bleibt stehen: sonst
    # käme direkt beim nächsten Lauf der Hinweis, sie wieder zurückzunehmen, und
    # jedes Wochenende dasselbe Paar Nachrichten.
    elif empfohlen and empfohlen > MAX_SOC_GRUND and ziel <= MAX_SOC_GRUND:
        text = (f'Die teure Phase ist laut Prognose vorbei. Wer die Ladegrenze im Auto '
                f'auf {empfohlen} % gestellt hat, kann sie in der App des Autos wieder auf '
                f'{MAX_SOC_GRUND} % zurückstellen — das schont den Akku.')
        neu = {}
    if text is None:
        return
    if dry_run:
        print(f'  [dry-run] würde Empfehlung ablegen: {text}')
        return
    if not NOTIFY_DIR:
        print(f'  Empfehlung (kein NOTIFY_DIR gesetzt): {text}')
        EMPFEHLUNG_STATE.write_text(json.dumps(neu))
        return
    Path(NOTIFY_DIR).mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime('%Y%m%d-%H%M%S')
    (Path(NOTIFY_DIR) / f'ev-ladegrenze-{stamp}.md').write_text(f"""# Ladegrenze im Auto — Empfehlung {stamp}

{text}

## Was du tun sollst

1. **Gib das als kurze Empfehlung weiter**, ein bis drei Zeilen,
   alltagssprachlich. Keine Prozentrechnung.
2. Es ist eine Empfehlung. Du stellst nichts selbst ein — die Ladegrenze im Auto
   kann nur jemand in der App des Autos ändern.
3. Sonst nichts ändern.
""", encoding='utf-8')
    EMPFEHLUNG_STATE.write_text(json.dumps(neu))
    print(f'  Empfehlung abgelegt (Ziel {ziel} %, Auto-Grenze {auto_grenze})')


def auto_ladegrenze():
    if not ENT_LADEGRENZE:
        return None
    try:
        d = http('GET', f'{HASS_URL}/api/states/{ENT_LADEGRENZE}',
                 {'Authorization': f'Bearer {HASS_TOKEN}'})
        return float((d or {}).get('state'))
    except Exception:
        return None


def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('--dry-run', action='store_true')
    args = ap.parse_args()

    now = datetime.now()
    massgeblich = 'heute' if now.hour < ABFAHRT_H else 'morgen'
    entity = ENT_FAHRTAG_HEUTE if massgeblich == 'heute' else ENT_FAHRTAG_MORGEN

    # Fehlt der Sensor, wird nichts geändert. Ein geratener Mindeststand ist
    # schlimmer als ein veralteter: zu niedrig heißt morgens zu wenig Reichweite.
    try:
        fahrtag, attrs = ha_bool(entity)
    except urllib.error.HTTPError as exc:
        # 404 = HA kennt den Sensor gerade nicht. Die Fahrtag-Sensoren werden
        # per REST-API gesetzt und verschwinden bei jedem HA-Neustart, bis
        # fahrtag_to_ha.py (stündlich) sie neu anlegt. Das ist kein Versagen
        # dieses Dienstes — also Exit 0, sonst meldet der Health-Check jeden
        # HA-Neustart als EOS-Ausfall. Bleibt der Sensor weg, fällt der
        # Fahrtag-Dienst auf, nicht dieser hier.
        # Andere HTTP-Fehler (401, 5xx) bleiben ein Fehlschlag.
        print(f'  {entity} nicht verwertbar ({exc}) — min_soc bleibt unverändert',
              file=sys.stderr)
        return 0 if exc.code == 404 else 1
    except Exception as exc:
        print(f'  {entity} nicht verwertbar ({exc}) — min_soc bleibt unverändert',
              file=sys.stderr)
        return 1

    grund_ziel = SOC_FAHRTAG if fahrtag else SOC_RUHETAG
    lage, fehler = preislage(now)
    if lage is None:
        ziel, warum, info = grund_ziel, 'ohne Prognose: Grundwert', fehler
    else:
        (ziel, warum), info = ziel_aus_lage(lage, grund_ziel, now), info_text(lage)
    tag = now.date() if massgeblich == 'heute' else now.date() + timedelta(days=1)
    wochenende = tag.weekday() >= 5 and ziel < SOC_WOCHENENDE
    if wochenende:
        ziel, warum = SOC_WOCHENENDE, (
            f'Wochenende ({tag:%a %d.%m.}) → mindestens {SOC_WOCHENENDE} % (sonst: {warum})')
    max_ziel = max(MAX_SOC_GRUND, ziel)
    # Für das HA-Dashboard (eos_plan_to_ha.py).
    try:
        ZIEL_STATE.write_text(json.dumps({'ziel': ziel, 'warum': warum, 'info': info,
                                          'ts': datetime.now().astimezone().isoformat()},
                                         ensure_ascii=False))
    except OSError:
        pass

    grund = attrs.get('grund', '?')
    kopf = (f"massgeblich: {massgeblich} ({attrs.get('datum','?')}) — "
            f"{'Fahrtag' if fahrtag else 'kein Fahrtag'}, {grund}\n"
            f"  Preise: {info}\n  Ziel: {warum}")

    if override_aktiv():
        print(f'  {kopf}\n  Absicht aktiv — min/max_soc bleiben unverändert')
        return 0

    empfehlung(ziel, auto_ladegrenze(), info, args.dry_run, wochenende)

    ev = current_ev()
    ist, ist_max, device = (ev.get('min_soc_percentage'), ev.get('max_soc_percentage'),
                            ev.get('device_id'))
    kopf += '\n  ' + fristen_lauf(now, bool(fahrtag) or tag.weekday() >= 5, ev, ziel,
                                  args.dry_run)

    if ist == ziel and ist_max == max_ziel:
        print(f'  {kopf}\n  min_soc bleibt bei {ist} %, max_soc bei {ist_max} % ({device})')
        return 0

    if args.dry_run:
        print(f'  {kopf}\n  [dry-run] würde min_soc {ist} → {ziel} %, '
              f'max_soc {ist_max} → {max_ziel} % setzen')
        return 0

    # Reihenfolge: beim Anheben erst max, beim Absenken erst min — sonst läge
    # min_soc kurz über max_soc.
    schritte = [(MAX_PATH, max_ziel), (CONFIG_PATH, ziel)]
    if max_ziel < (ist_max or 0):
        schritte.reverse()
    for pfad, wert in schritte:
        http('PUT', f'{EOS_URL}/v1/config/{eos_pfad(EOS_URL, pfad)}', body=wert)
    http('PUT', f'{EOS_URL}/v1/config/file')      # sonst nur im Speicher

    ev = current_ev()
    if ev.get('min_soc_percentage') != ziel or ev.get('max_soc_percentage') != max_ziel:
        print(f"  Schreiben fehlgeschlagen: min/max stehen auf "
              f"{ev.get('min_soc_percentage')}/{ev.get('max_soc_percentage')}, "
              f"erwartet {ziel}/{max_ziel}", file=sys.stderr)
        return 1

    print(f'  {kopf}\n  min_soc {ist} → {ziel} %, max_soc {ist_max} → {max_ziel} % '
          f'gesetzt ({device})')
    return 0


if __name__ == '__main__':
    sys.exit(main())
