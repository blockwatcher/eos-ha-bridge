#!/usr/bin/env python3
"""Compute a PV forecast from open-meteo and feed it to EOS PVForecastImport.

Why this exists: EOS' default provider PVForecastAkkudoktor calls
api.akkudoktor.net, and when that API is down the failing provider takes the
*whole* `manage_energy` job with it — EOS then stops producing plans entirely
(observed 15./16.08.2026, upstream bug Akkudoktor-EOS/EOS#1221). This bridge
removes that single point of failure.

Note that api.akkudoktor.net derives its irradiance from open-meteo as well and
only adds PV-specific modelling on top — which is exactly what this script does
locally. So this is not a downgrade to a different data source, it is the same
source without the intermediary.

Approach mirrors tibber_to_eos.py: write a JSON file into EOS' data volume,
point the provider at it, trigger a reload.

Modes (--mode):
  auto        default. Writes the file every run. Switches EOS to
              PVForecastImport while api.akkudoktor.net is failing and switches
              back once it recovers. Every switch is logged.
  import      pin EOS to PVForecastImport (ignore Akkudoktor health).
  akkudoktor  restore PVForecastAkkudoktor.

Env:
  EOS_URL   EOS REST base URL          (default http://127.0.0.1:8503)
  PV_EOS_FILE  host path for the JSON     (default eos-import/pv-forecast.json next to this script)
  PV_EOS_CONTAINER_FILE  the same file as EOS sees it
  PV_CALIBRATION      site factor on AC power, default 1.0
"""
import argparse
import json
import math
import os
import shutil
import sys
import tempfile
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone

# EOS liest die Datei aus seinem eigenen Dateisystem. Laeuft EOS im Container,
# ist EOS_FILE der Pfad auf dem Host (oder einer Freigabe) und
# EOS_CONTAINER_FILE derselbe Ort aus Sicht des Containers.
EOS_CONTAINER_PATH = os.environ.get("PV_EOS_CONTAINER_FILE", "/data/config/pv-forecast.json")  # path as seen inside EOS
CONTAINER_UID = 100
CONTAINER_GID = 101

OPEN_METEO = "https://api.open-meteo.com/v1/forecast"
AKKUDOKTOR = "https://api.akkudoktor.net/forecast"

# Faiman module temperature model, free-standing mounting (EOS: mountingplace "free").
FAIMAN_U0 = 25.0
FAIMAN_U1 = 6.84
# Temperature coefficient of module power, %/K. Matches the cellCoEff EOS itself
# sends to api.akkudoktor.net, so the two providers stay comparable.
CELL_COEFF_PER_K = -0.0036
ALBEDO = 0.25
SOLAR_CONSTANT = 1361.0
# ASHRAE incidence-angle modifier. Glass reflects more as the beam gets flatter,
# which matters a lot for a 10° tilt: at sunrise the sun hits the east plane at
# ~65° AOI. Without this the model runs visibly high in the morning.
IAM_B0 = 0.05

# Site calibration, applied to AC power. 1.0 = raw physical model.
# See docs/zubringer.md for how this was measured and how to redo it.
CALIBRATION = float(os.environ.get("PV_CALIBRATION", "1.0"))

HOURS_AHEAD = 72


def log(msg):
    print(msg, flush=True)


def http(method, url, headers=None, body=None, soft=False, timeout=30):
    req = urllib.request.Request(url, method=method, headers=headers or {})
    if body is not None:
        req.data = json.dumps(body).encode()
        req.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            txt = r.read().decode()
            return json.loads(txt) if txt else {}
    except urllib.error.HTTPError as e:
        msg = f"HTTP {e.code} from {method} {url}\n{e.read().decode(errors='replace')[:400]}"
        if soft:
            return {"__http_error__": msg, "__code__": e.code}
        raise SystemExit(msg)
    except urllib.error.URLError as e:
        msg = f"unreachable: {method} {url} — {e.reason}"
        if soft:
            return {"__http_error__": msg, "__code__": 0}
        raise SystemExit(msg)
    except TimeoutError:
        # A read timeout is not a URLError; without this it escaped as a
        # traceback and bypassed `soft`.
        msg = f"timed out after {timeout}s: {method} {url}"
        if soft:
            return {"__http_error__": msg, "__code__": 0}
        raise SystemExit(msg)


# ---------------------------------------------------------------- solar geometry


def solar_position(dt, lat, lon):
    """Sun elevation and compass azimuth in degrees (NOAA algorithm).

    Azimuth uses the same convention as EOS' `surface_azimuth`:
    0 = north, 90 = east, 180 = south, 270 = west.
    """
    jd = dt.replace(tzinfo=timezone.utc).timestamp() / 86400.0 + 2440587.5
    n = jd - 2451545.0

    mean_long = math.radians((280.460 + 0.9856474 * n) % 360)
    mean_anom = math.radians((357.528 + 0.9856003 * n) % 360)
    ecl_long = mean_long + math.radians(
        1.915 * math.sin(mean_anom) + 0.020 * math.sin(2 * mean_anom)
    )
    obliq = math.radians(23.439 - 0.0000004 * n)

    decl = math.asin(math.sin(obliq) * math.sin(ecl_long))
    right_asc = math.atan2(math.cos(obliq) * math.sin(ecl_long), math.cos(ecl_long))

    gmst = (18.697374558 + 24.06570982441908 * n) % 24
    lmst = math.radians((gmst * 15.0 + lon) % 360)
    hour_angle = (lmst - right_asc + math.pi) % (2 * math.pi) - math.pi

    lat_r = math.radians(lat)
    elev = math.asin(
        math.sin(lat_r) * math.sin(decl)
        + math.cos(lat_r) * math.cos(decl) * math.cos(hour_angle)
    )
    az = math.atan2(
        -math.sin(hour_angle) * math.cos(decl),
        math.cos(lat_r) * math.sin(decl) - math.sin(lat_r) * math.cos(decl) * math.cos(hour_angle),
    )
    return math.degrees(elev), math.degrees(az) % 360


def poa_irradiance(ghi, dhi, dni, sun_elev, sun_az, tilt, azimuth, day_of_year):
    """Plane-of-array irradiance via the Hay-Davies transposition model."""
    if sun_elev <= 0.5:
        # Sun at or below the horizon: only isotropic diffuse and ground reflection
        # survive, and R_b would blow up. Cut beam entirely.
        cos_aoi, r_b, aniso = 0.0, 0.0, 0.0
    else:
        elev_r, tilt_r = math.radians(sun_elev), math.radians(tilt)
        delta_az = math.radians(sun_az - azimuth)
        cos_aoi = max(
            0.0,
            math.cos(elev_r) * math.sin(tilt_r) * math.cos(delta_az)
            + math.sin(elev_r) * math.cos(tilt_r),
        )
        r_b = cos_aoi / math.sin(elev_r)
        # Extraterrestrial normal irradiance incl. eccentricity correction.
        e0 = SOLAR_CONSTANT * (1 + 0.033 * math.cos(math.radians(360 * day_of_year / 365.0)))
        aniso = min(1.0, max(0.0, dni / e0))

    tilt_r = math.radians(tilt)
    # Reflection loss on the beam component (ASHRAE IAM). Guard the grazing case:
    # below ~10° the correction runs away, and the beam is negligible anyway.
    iam = 1.0 - IAM_B0 * (1.0 / cos_aoi - 1.0) if cos_aoi > 0.17 else 0.0
    beam = dni * cos_aoi * max(0.0, iam)
    diffuse = dhi * (aniso * r_b + (1 - aniso) * (1 + math.cos(tilt_r)) / 2)
    ground = ghi * ALBEDO * (1 - math.cos(tilt_r)) / 2
    return max(0.0, beam + diffuse + ground)


def plane_power(poa, t_air, wind, plane):
    """DC and AC power in W for one plane."""
    if poa <= 0:
        return 0.0, 0.0
    peak_w = float(plane["peakpower"]) * 1000.0
    t_cell = t_air + poa / (FAIMAN_U0 + FAIMAN_U1 * wind)
    dc = peak_w * (poa / 1000.0) * (1 + CELL_COEFF_PER_K * (t_cell - 25.0))
    dc = max(0.0, dc) * (1 - float(plane.get("loss") or 0.0) / 100.0)
    paco = plane.get("inverter_paco")
    ac = min(dc, float(paco)) if paco else dc
    return dc, ac * CALIBRATION


# ---------------------------------------------------------------- data sources


def fetch_open_meteo(lat, lon):
    """Hourly irradiance and weather, UTC.

    open-meteo's radiation variables are *backward* averages: the value labelled
    t is the mean over [t-1h, t). EOS wants the value labelled t to describe
    [t, t+1h), so every series gets shifted by one index in build_series().
    Verified against shortwave_radiation_instant on 16.08.2026 (at 19:00 the
    average is 13 W/m² while the instantaneous value is already 0).
    """
    q = urllib.parse.urlencode(
        {
            "latitude": lat,
            "longitude": lon,
            "hourly": "shortwave_radiation,diffuse_radiation,direct_normal_irradiance,"
            "temperature_2m,wind_speed_10m",
            "timezone": "UTC",
            "forecast_days": 4,
            "past_days": 1,
        }
    )
    d = http("GET", f"{OPEN_METEO}?{q}")
    hourly = d.get("hourly") or {}
    if not hourly.get("time"):
        raise SystemExit("open-meteo returned no hourly data")
    return hourly


def akkudoktor_healthy(lat, lon, planes):
    """True if api.akkudoktor.net answers 2xx for the request EOS actually makes.

    This must mirror EOS' real call, not a reduced one. Measured 16.08.2026:
    the bare forecast call returns 200 while `past_days>=1` or any `hourly=`
    variable returns 500 — with the body "Request failed with status code 429",
    i.e. akkudoktor itself being rate-limited by its upstream (open-meteo).
    EOS always sends both parameters, so a probe without them reports healthy
    while EOS keeps failing.
    """
    parts = [
        f"lat={lat}",
        f"lon={lon}",
        "timezone=Europe/Berlin",
        "past_days=5",
        "hourly=" + urllib.parse.quote("relativehumidity_2m,windspeed_10m"),
    ]
    for p in planes:
        # EOS maps its compass azimuth (180 = south) to the API's convention
        # (0 = south, negative = east).
        parts.append(f"power={int(float(p['peakpower']) * 1000)}")
        parts.append(f"azimuth={float(p['surface_azimuth']) - 180.0:g}")
        parts.append(f"tilt={float(p['surface_tilt']):g}")
        parts.append(f"powerInverter={int(p.get('inverter_paco') or 10000)}")
        parts.append("horizont=0,0")
    r = http("GET", f"{AKKUDOKTOR}?{'&'.join(parts)}", soft=True, timeout=25)
    err = r.get("__http_error__") if isinstance(r, dict) else None
    return (err is None), (err.splitlines()[0] if err else "")


# ---------------------------------------------------------------- series


def build_series(hourly, lat, lon, planes, start):
    """AC/DC power per hour from `start`, hour-start-forward convention."""
    times = [datetime.fromisoformat(t).replace(tzinfo=timezone.utc) for t in hourly["time"]]
    index = {t: i for i, t in enumerate(times)}

    ac_series, dc_series, hours = [], [], []
    for step in range(HOURS_AHEAD):
        hour = start + timedelta(hours=step)
        # Shift by one: open-meteo's [t, t+1h) mean carries the label t+1h.
        src = index.get(hour + timedelta(hours=1))
        if src is None:
            break

        ghi = hourly["shortwave_radiation"][src]
        dhi = hourly["diffuse_radiation"][src]
        dni = hourly["direct_normal_irradiance"][src]
        t_air = hourly["temperature_2m"][src]
        wind = hourly["wind_speed_10m"][src]
        if None in (ghi, dhi, dni, t_air, wind):
            break
        # open-meteo reports wind in km/h; the Faiman model wants m/s.
        wind = wind / 3.6

        # Evaluate the geometry at the centre of the hour the value describes.
        mid = hour + timedelta(minutes=30)
        elev, az = solar_position(mid, lat, lon)

        ac_total = dc_total = 0.0
        for plane in planes:
            poa = poa_irradiance(
                ghi, dhi, dni, elev, az,
                float(plane["surface_tilt"]), float(plane["surface_azimuth"]),
                mid.timetuple().tm_yday,
            )
            dc, ac = plane_power(poa, t_air, wind, plane)
            dc_total += dc
            ac_total += ac

        hours.append(hour)
        ac_series.append(round(ac_total, 1))
        dc_series.append(round(dc_total, 1))

    if not ac_series:
        raise SystemExit("no forecast hours could be built from the open-meteo response")
    return hours, ac_series, dc_series


def write_atomic(path, payload):
    d = os.path.dirname(path)
    os.makedirs(d, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".pv-forecast.", dir=d)
    try:
        with os.fdopen(fd, "w") as f:
            json.dump(payload, f)
        if os.geteuid() == 0:
            try:
                os.chown(tmp, CONTAINER_UID, CONTAINER_GID)
            except OSError:
                pass  # CIFS-Share (forceuid) kennt kein chown; lesbar ist die Datei trotzdem
        os.chmod(tmp, 0o644)
        shutil.move(tmp, path)
    except Exception:
        if os.path.exists(tmp):
            os.unlink(tmp)
        raise


# ---------------------------------------------------------------- main


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--mode", choices=("auto", "import", "akkudoktor"), default="auto")
    ap.add_argument("--dry-run", action="store_true",
                    help="compute and print, touch neither the file nor EOS")
    args = ap.parse_args()

    eos_url = os.environ.get("EOS_URL", "http://127.0.0.1:8503").rstrip("/")
    eos_file = os.environ.get(
        "PV_EOS_FILE",
        os.path.join(os.path.dirname(os.path.abspath(__file__)), "eos-import", "pv-forecast.json"))

    cfg = http("GET", f"{eos_url}/v1/config")
    lat = cfg["general"]["latitude"]
    lon = cfg["general"]["longitude"]
    planes = cfg["pvforecast"].get("planes") or []
    if not planes:
        raise SystemExit("EOS has no pvforecast.planes configured — nothing to model")
    provider_now = cfg["pvforecast"].get("provider")

    # Restore mode needs no forecast data at all.
    if args.mode == "akkudoktor":
        if args.dry_run:
            log(f"DRY-RUN would set pvforecast provider {provider_now} -> PVForecastAkkudoktor")
            return
        http("PUT", f"{eos_url}/v1/config/pvforecast/provider", body="PVForecastAkkudoktor")
        log(f"OK provider {provider_now} -> PVForecastAkkudoktor (restored on request)")
        return

    hourly = fetch_open_meteo(lat, lon)
    start = datetime.now(timezone.utc).replace(minute=0, second=0, microsecond=0)
    hours, ac, dc = build_series(hourly, lat, lon, planes, start)

    peak = max(ac)
    peak_at = hours[ac.index(peak)]
    total_kwh = sum(ac) / 1000.0
    summary = (
        f"{len(ac)}h from {hours[0]:%Y-%m-%d %H:%M}Z, "
        f"peak {peak / 1000:.2f} kW at {peak_at:%H:%M}Z, sum {total_kwh:.1f} kWh"
    )

    if args.dry_run:
        log(f"DRY-RUN {summary}")
        for h, a in zip(hours[:48], ac[:48]):
            if a > 0:
                log(f"  {h:%m-%d %H:%M}Z  {a / 1000:6.2f} kW")
        return

    payload = {
        "start_datetime": hours[0].strftime("%Y-%m-%d %H:%M:%S"),
        "interval": "1 hour",
        "pvforecast_ac_power": ac,
        "pvforecast_dc_power": dc,
    }
    write_atomic(eos_file, payload)

    # Point the import provider at the file (idempotent).
    #
    # The config key moved between EOS versions: up to the image of 22.05.2026
    # it was `provider_settings/PVForecastImport`, from the 08.08.2026 image on
    # it is the flattened `pvforecastimport` (matching elecprice). Pick by what
    # the running instance actually exposes, so a rollback keeps working.
    if "pvforecastimport" in cfg["pvforecast"]:
        path_key = f"{eos_url}/v1/config/pvforecast/pvforecastimport/import_file_path"
    else:
        path_key = (
            f"{eos_url}/v1/config/pvforecast/provider_settings/PVForecastImport/import_file_path"
        )
    # The GET yields a bare string (or null when never populated), not an object.
    current = http("GET", path_key, soft=True)
    if not isinstance(current, str) or current != EOS_CONTAINER_PATH:
        http("PUT", path_key, body=EOS_CONTAINER_PATH)

    # Decide which provider should be active.
    want = "PVForecastImport"
    if args.mode == "auto":
        healthy, why = akkudoktor_healthy(lat, lon, planes)
        if healthy:
            want = "PVForecastAkkudoktor"
        else:
            log(f"NOTE api.akkudoktor.net unhealthy ({why or 'no 2xx'}) — using open-meteo import")

    if provider_now != want:
        http("PUT", f"{eos_url}/v1/config/pvforecast/provider", body=want)
        log(f"SWITCH pvforecast provider {provider_now} -> {want}")

    if want != "PVForecastImport":
        # Akkudoktor is back and active again; the file stays fresh for next time.
        log(f"OK wrote {summary} (provider stays {want}, file kept warm)")
        return

    # Trigger a reload now instead of waiting for the next scheduler tick.
    #
    # As in tibber_to_eos.py: this endpoint names one provider but EOS updates
    # all of them and fails the call if any single one errors. Judge by outcome,
    # not by status code.
    #
    # EOS serves this call only after a running optimization finishes, and a
    # GENETIC run takes 34-37 s on a Raspberry Pi 5 (every 5 min). 30 s timed out
    # whenever the hourly run landed inside one — ~2 failures a day.
    err = http(
        "POST",
        f"{eos_url}/v1/prediction/update/PVForecastImport?force_update=true",
        soft=True,
        timeout=120,
    ).get("__http_error__")
    if not err:
        log(f"OK wrote {summary}")
        return

    series = http("GET", f"{eos_url}/v1/prediction/series?key=pvforecast_ac_power", soft=True)
    data = series.get("data") if isinstance(series, dict) else None
    have = max(data) if data else None
    want_until = hours[-1].strftime("%Y-%m-%dT%H:%M:%SZ")
    if have and have >= want_until:
        log(f"OK wrote {summary}")
        print(
            f"NOTE reload call errored (another provider), but pvforecast reaches {have} "
            f"— not treating as failure",
            file=sys.stderr,
        )
        return

    raise SystemExit(
        f"forecast did NOT reach EOS.\nexpected horizon {want_until}, EOS holds {have or 'nothing'}.\n{err}"
    )


if __name__ == "__main__":
    main()
