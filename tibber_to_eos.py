#!/usr/bin/env python3
"""Pull Tibber hourly prices from HA and feed them to EOS ElecPriceImport.

Approach: write a JSON file into EOS's data volume, then trigger a provider update.
We don't POST the data via the import endpoint because EOS 0.3.0.dev has a bug
where it tries json.dumps() on a parsed Pydantic model.

Env:
  HASS_URL            Home Assistant base URL (required)
  HASS_TOKEN          Long-lived access token, or HASS_TOKEN_FILE (required)
  EOS_URL             EOS REST base URL, default http://127.0.0.1:8503
  PRICE_EOS_FILE            Host path to write the JSON to
  PRICE_EOS_CONTAINER_FILE  The same file as EOS sees it
"""
import json
import os
import re
import shutil
import sys
import tempfile
import urllib.error
import urllib.request
from collections import defaultdict
from datetime import datetime, timedelta, timezone

# EOS liest die Datei aus seinem eigenen Dateisystem. Laeuft EOS im Container,
# ist EOS_FILE der Pfad auf dem Host (oder einer Freigabe) und
# EOS_CONTAINER_FILE derselbe Ort aus Sicht des Containers.
EOS_CONTAINER_PATH = os.environ.get("PRICE_EOS_CONTAINER_FILE", "/data/config/tibber-prices.json")  # path as seen inside EOS
CONTAINER_UID = 100
CONTAINER_GID = 101


def hass_token():
    """HASS_TOKEN aus der Umgebung, sonst aus der Datei in HASS_TOKEN_FILE."""
    tok = os.environ.get("HASS_TOKEN")
    if tok:
        return tok
    with open(os.environ["HASS_TOKEN_FILE"]) as fh:
        return fh.read().strip()


def http(method, url, headers=None, body=None, soft=False):
    """Call EOS/HA. With soft=True an HTTP error is returned instead of fatal.

    Used for the reload trigger, where a non-2xx does not necessarily mean our
    own job failed — see the comment at the call site.
    """
    req = urllib.request.Request(url, method=method, headers=headers or {})
    if body is not None:
        req.data = json.dumps(body).encode()
        req.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            txt = r.read().decode()
            return json.loads(txt) if txt else {}
    except urllib.error.HTTPError as e:
        body_text = e.read().decode(errors="replace")
        msg = f"HTTP {e.code} from {method} {url}\n{body_text}"
        if soft:
            return {"__http_error__": msg, "__code__": e.code}
        raise SystemExit(msg)


def failing_provider(error_text):
    """Name the provider EOS blamed, so the log points at the real culprit."""
    m = re.search(r"Provider (\w+) fails on update", error_text or "")
    return m.group(1) if m else "unknown provider"


def current_price_horizon(eos_url):
    """Last timestamp EOS actually holds for the price series, or None.

    EOS trims past hours, so the value count says nothing — only how far the
    series reaches into the future does.
    """
    d = http(
        "GET",
        f"{eos_url}/v1/prediction/series?key=elecprice_marketprice_wh",
        soft=True,
    )
    data = d.get("data") if isinstance(d, dict) else None
    return max(data) if data else None


# Prognose für die Stunden, die Tibber noch nicht kennt.
#
# Tibber veröffentlicht den Folgetag gegen 13:00. Bis dahin endet die Reihe um
# Mitternacht — um 10 Uhr sah EOS also nur 14 Stunden voraus und plante die
# Nacht und den nächsten Morgen blind. Gerade dort liegt im Winter die Frage,
# ob der Akku für die Morgenspitze aufgehoben werden soll.
#
# Die Lücke füllt EpexPredictor. Der liefert den Börsenpreis; Tibbers
# Endpreis ist darauf eine feste Abbildung: brutto = 1,19 × (Börse + Aufschlag).
# Gemessen an einem Anschluss: brutto = 0,1728 + 1,19 × Börse, Restfehler
# 3e-5 €/kWh über 14 Stunden. Der Aufschlag (Netzentgelt, Abgaben, Tibber) wird bei jedem
# Lauf aus den Stunden neu bestimmt, die beide kennen — ändert sich ein
# Netzentgelt, zieht die Prognose von selbst nach.
FORECAST_URL = os.environ.get(
    "PRICE_FORECAST_URL",
    "https://epexpredictor.batzill.com/prices?region=DE&hours=72&unit=EUR_PER_KWH")
FORECAST_HOURS = int(os.environ.get("PRICE_FORECAST_HOURS", "30"))  # ab jetzt
VAT = 1.19
# Nur der Notwert, falls zu wenige gemeinsame Stunden da sind; je Netzgebiet anders.
DEFAULT_OFFSET = float(os.environ.get("PRICE_OFFSET_DEFAULT", "0.1728"))


def extend_with_forecast(hours, prices_wh, now):
    """Hängt Prognose-Stunden an, bis `now + FORECAST_HOURS` erreicht ist.

    Fehlt die Prognose, bleibt die Reihe, wie sie ist — das ist der alte
    Zustand, kein Fehler.
    """
    want_until = (now.astimezone(timezone.utc) + timedelta(hours=FORECAST_HOURS)).replace(
        minute=0, second=0, microsecond=0)
    if hours[-1] >= want_until:
        return hours, prices_wh, None
    try:
        with urllib.request.urlopen(FORECAST_URL, timeout=30) as r:
            slots = json.load(r).get("prices") or []
    except Exception as e:
        return hours, prices_wh, f"Preisprognose nicht abrufbar ({e}) — nur Tibber-Stunden"

    spot = defaultdict(list)
    for s in slots:
        try:
            ts = datetime.fromisoformat(s["startsAt"].replace("Z", "+00:00")).astimezone(timezone.utc)
            spot[ts.replace(minute=0, second=0, microsecond=0)].append(float(s["total"]))
        except (KeyError, TypeError, ValueError):
            continue
    spot = {h: sum(v) / len(v) for h, v in spot.items()}

    diffs = sorted(p * 1000 - VAT * spot[h] for h, p in zip(hours, prices_wh) if h in spot)
    offset = diffs[len(diffs) // 2] if len(diffs) >= 6 else DEFAULT_OFFSET
    if not 0.05 <= offset <= 0.40:
        return hours, prices_wh, f"Aufschlag {offset:.4f} €/kWh unplausibel — keine Prognose angehängt"

    hours, prices_wh = list(hours), list(prices_wh)
    h = hours[-1] + timedelta(hours=1)
    while h <= want_until and h in spot:
        hours.append(h)
        prices_wh.append((offset + VAT * spot[h]) / 1000.0)
        h += timedelta(hours=1)
    return hours, prices_wh, None


def main():
    hass_url = os.environ["HASS_URL"].rstrip("/")
    token = hass_token()
    eos_url = os.environ.get("EOS_URL", "http://127.0.0.1:8503").rstrip("/")
    eos_file = os.environ.get(
        "PRICE_EOS_FILE",
        os.path.join(os.path.dirname(os.path.abspath(__file__)), "eos-import", "tibber-prices.json"),
    )

    # Bereich explizit angeben. Ohne `start`/`end` liefert tibber.get_prices nur
    # den laufenden Tag — der Horizont schrumpft dann über den Tag hinweg gegen
    # null und ist um Mitternacht leer. EOS optimiert aber 24 h voraus, und das
    # preisoptimierte Nachtladen braucht genau die Stunden nach Mitternacht.
    # Gemessen: ohne Bereich 96 Slots (nur heute), mit Bereich 192.
    #
    # Tibber veröffentlicht den Folgetag gegen 13:00; bis dahin gibt es
    # schlicht weniger zurück, das ist kein Fehler.
    now = datetime.now().astimezone()
    start = now.replace(hour=0, minute=0, second=0, microsecond=0)
    end = start + timedelta(days=2)
    resp = http(
        "POST",
        f"{hass_url}/api/services/tibber/get_prices?return_response",
        headers={"Authorization": f"Bearer {token}"},
        body={"start": start.strftime("%Y-%m-%d %H:%M:%S"),
              "end": end.strftime("%Y-%m-%d %H:%M:%S")},
    )
    homes = resp.get("service_response", {}).get("prices", {})
    if not homes:
        raise SystemExit("no prices returned from HA")
    slots = next(iter(homes.values()))

    buckets = defaultdict(list)
    for s in slots:
        ts = datetime.fromisoformat(s["start_time"]).astimezone(timezone.utc)
        hour = ts.replace(minute=0, second=0, microsecond=0)
        buckets[hour].append(float(s["price"]))

    hours = sorted(buckets)
    if not hours:
        raise SystemExit("no hourly buckets after aggregation")
    prices_wh = [sum(buckets[h]) / len(buckets[h]) / 1000.0 for h in hours]
    known = len(hours)
    # Für das HA-Dashboard (eos_plan_to_ha.py): ab hier ist die Reihe Prognose.
    try:
        with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "tibber-state.json"), "w") as fh:
            json.dump({"known_until": (hours[-1] + timedelta(hours=1)).isoformat()}, fh)
    except OSError:
        pass
    hours, prices_wh, note = extend_with_forecast(hours, prices_wh, now)
    if note:
        print(f"NOTE {note}", file=sys.stderr)
    start_dt = hours[0].strftime("%Y-%m-%d %H:%M:%S")

    payload = {
        "start_datetime": start_dt,
        "interval": "1 hour",
        "elecprice_marketprice_wh": prices_wh,
    }

    # Atomic write so EOS never reads a half-written file.
    dir_ = os.path.dirname(eos_file)
    os.makedirs(dir_, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".tibber-prices.", dir=dir_)
    try:
        with os.fdopen(fd, "w") as f:
            json.dump(payload, f)
        if os.geteuid() == 0:
            try:
                os.chown(tmp, CONTAINER_UID, CONTAINER_GID)
            except OSError:
                pass  # CIFS-Share (forceuid) kennt kein chown; lesbar ist die Datei trotzdem
        os.chmod(tmp, 0o644)
        shutil.move(tmp, eos_file)
    except Exception:
        if os.path.exists(tmp):
            os.unlink(tmp)
        raise

    # Make sure EOS is pointed at this file (idempotent).
    current = http("GET", f"{eos_url}/v1/config/elecprice/elecpriceimport/import_file_path")
    if current != EOS_CONTAINER_PATH:
        http(
            "PUT",
            f"{eos_url}/v1/config/elecprice/elecpriceimport/import_file_path",
            headers={"Content-Type": "application/json"},
            body=EOS_CONTAINER_PATH,
        )
    http(
        "PUT",
        f"{eos_url}/v1/config/elecprice/provider",
        headers={"Content-Type": "application/json"},
        body="ElecPriceImport",
    )

    # Trigger reload now (otherwise EOS waits for the next scheduler tick).
    #
    # The URL names one provider, but EOS updates ALL of them behind it and
    # fails the whole call if any single one errors. When api.akkudoktor.net
    # returned 500 for hours, PVForecastAkkudoktor died on it and this service
    # went to `failed` — while the prices it is responsible for were written
    # correctly. Anyone reading "price service failed" then debugs Tibber and
    # looks in the wrong module.
    #
    # So: don't trust the status code, check the outcome. Fail only if the
    # price series itself is missing or does not reach the horizon we wrote.
    result = http(
        "POST",
        f"{eos_url}/v1/prediction/update/ElecPriceImport?force_update=true",
        soft=True,
    )
    trigger_error = result.get("__http_error__") if isinstance(result, dict) else None

    summary = (
        f"wrote {len(prices_wh)}h ({known} Tibber, {len(prices_wh) - known} Prognose) "
        f"to {eos_file} starting {start_dt}Z "
        f"(first={prices_wh[0]*1000:.4f}, last={prices_wh[-1]*1000:.4f} EUR/kWh)"
    )

    if not trigger_error:
        print(f"OK {summary}")
        return

    want = hours[-1].strftime("%Y-%m-%dT%H:%M:%SZ")
    have = current_price_horizon(eos_url)
    culprit = failing_provider(trigger_error)

    if have and have >= want:
        # Our data is in. Someone else's outage is not our failure.
        print(
            f"OK {summary}\n"
            f"NOTE reload call returned an error caused by {culprit}, but the "
            f"price series is current through {have} — not treating as failure",
            file=sys.stderr,
        )
        return

    raise SystemExit(
        f"prices did NOT reach EOS ({culprit} broke the reload).\n"
        f"expected horizon {want}, EOS holds {have or 'nothing'}.\n{trigger_error}"
    )


if __name__ == "__main__":
    main()
