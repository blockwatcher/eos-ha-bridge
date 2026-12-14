#!/usr/bin/env python3
"""Measure the systematic bias of the PV model in openmeteo_pv_to_eos.py.

What this calibrates — and what it deliberately does not:

The forecast that reaches EOS carries two independent errors. One is *weather
forecast* error (open-meteo predicted more sun than the day delivered). The
other is *model* error (given the irradiance that actually occurred, our
irradiance→AC-power chain is systematically off). Only the second one may be
corrected by a constant factor; folding weather error into it would tune the
model to whatever the recent weather happened to do.

So this script feeds the model with open-meteo's *retrospective* irradiance for
past days — the best estimate of what actually hit the roof — and compares the
result against the measured production from Home Assistant's hourly long-term
statistics. Weather error cancels out by construction; what remains is the
model bias, which is exactly what PV_CALIBRATION is for.

Usage:
  ./pv_calibration.py [--days 60] [--verbose] [--report-dir DIR]

Needs Home Assistant's recorder in PostgreSQL and the `psycopg2` package; the
connection comes from HA_DB_HOST, HA_DB_PORT, HA_DB_NAME, HA_DB_USER and
HA_DB_PASSWORD. Changes nothing — it prints a recommendation.
"""
import argparse
import datetime as dt
import os
import pathlib
import statistics
import sys
import urllib.parse

import openmeteo_pv_to_eos as m

PV_SENSOR = os.environ.get("PV_POWER_ENTITY", "sensor.s10e_solar_production")  # kW, hourly mean, hour-start UTC
SOC_SENSOR = os.environ.get("BATTERY_SOC_ENTITY", "sensor.s10e_state_of_charge")
EXPORT_SENSOR = os.environ.get("GRID_EXPORT_POWER_ENTITY", "sensor.s10e_export_to_grid")
# Below this the hour carries no information about a multiplicative bias — a
# 20 W error on a 50 W hour swamps the ratio without mattering for planning.
MIN_KW = 0.5


def connect():
    import psycopg2

    return psycopg2.connect(
        host=os.environ.get("HA_DB_HOST", "127.0.0.1"),
        port=int(os.environ.get("HA_DB_PORT", "5432")),
        dbname=os.environ.get("HA_DB_NAME", "homeassistant"),
        user=os.environ["HA_DB_USER"],
        password=os.environ["HA_DB_PASSWORD"],
    )


def hourly_stat(cur, statistic_id, since):
    """{hour(UTC) -> mean} from Home Assistant long-term statistics."""
    cur.execute(
        """SELECT s.start_ts, s.mean FROM statistics s
             JOIN statistics_meta sm ON sm.id = s.metadata_id
            WHERE sm.statistic_id = %s AND s.start_ts >= %s""",
        (statistic_id, since.timestamp()),
    )
    return {
        dt.datetime.fromtimestamp(ts, dt.timezone.utc): val
        for ts, val in cur.fetchall()
        if val is not None
    }


def past_weather(lat, lon, days):
    """Retrospective hourly irradiance, same shape as the live fetch."""
    q = urllib.parse.urlencode(
        {
            "latitude": lat,
            "longitude": lon,
            "hourly": "shortwave_radiation,diffuse_radiation,direct_normal_irradiance,"
            "temperature_2m,wind_speed_10m",
            "timezone": "UTC",
            "past_days": min(days + 1, 92),
            "forecast_days": 1,
        }
    )
    d = m.http("GET", f"{m.OPEN_METEO}?{q}")
    hourly = d.get("hourly") or {}
    if not hourly.get("time"):
        raise SystemExit("open-meteo returned no hourly data")
    return hourly


def model_series(hourly, lat, lon, planes):
    """{hour(UTC) -> modelled AC kW}, raw model with no calibration applied."""
    times = [dt.datetime.fromisoformat(t).replace(tzinfo=dt.timezone.utc) for t in hourly["time"]]
    out = {}
    for i, hour in enumerate(times):
        # Same one-hour shift as the live bridge: open-meteo's mean over
        # [t, t+1h) is labelled t+1h.
        src = i + 1
        if src >= len(times):
            break
        vals = [hourly[k][src] for k in
                ("shortwave_radiation", "diffuse_radiation", "direct_normal_irradiance",
                 "temperature_2m", "wind_speed_10m")]
        if any(v is None for v in vals):
            continue
        ghi, dhi, dni, t_air, wind = vals
        mid = hour + dt.timedelta(minutes=30)
        elev, az = m.solar_position(mid, lat, lon)
        total = 0.0
        for plane in planes:
            poa = m.poa_irradiance(ghi, dhi, dni, elev, az,
                                   float(plane["surface_tilt"]), float(plane["surface_azimuth"]),
                                   mid.timetuple().tm_yday)
            total += m.plane_power(poa, t_air, wind / 3.6, plane)[1]
        out[hour] = total / 1000.0
    return out


def write_drop(body, verdict, report_dir):
    """Write the result as a Markdown report, e.g. into an agent's inbox."""
    stamp = dt.datetime.now().strftime("%Y%m%d-%H%M%S")
    report_dir = pathlib.Path(report_dir)
    report_dir.mkdir(parents=True, exist_ok=True)
    trigger = report_dir / f"eos-pv-kalibrierung-{stamp}.md"
    trigger.write_text(
        f"""# PV-Prognose — Quartals-Kalibrierung {stamp}

Routinemessung des PV-Modells in `openmeteo_pv_to_eos.py`.
**Kein Alarm** — ein Bericht.

```
{body}
```

## Was gemessen wurde

Das Modell wurde mit open-meteos **rückblickender** Einstrahlung gefüttert und
gegen die gemessene Erzeugung verglichen. Dadurch fällt der Wetterprognose-Fehler
heraus; übrig bleibt der Modellfehler — nur der darf per Faktor korrigiert werden.

## Was du tun sollst

1. **Fasse das für den Betreiber der Anlage zusammen.**
   Höchstens vier Zeilen, alltagssprachlich.
2. **Nichts ändern.** `PV_CALIBRATION` setzt der Betreiber selbst, wenn er will.
3. Sag klar, ob Handlungsbedarf besteht oder nicht — „alles unverändert gut"
   ist ein vollwertiges Ergebnis und soll nicht nach Problem klingen.

## Format

> ☀️ *PV-Prognose — Quartalscheck*
>
> <zwei bis drei Zeilen Befund>
> <eine Zeile: Handlungsbedarf ja/nein>
""",
        encoding="utf-8",
    )
    print(f"Bericht geschrieben: {trigger}")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--days", type=int, default=60)
    ap.add_argument("--verbose", action="store_true", help="print a per-day table")
    ap.add_argument("--report-dir", metavar="DIR", default=None,
                    help="write a Markdown report into DIR instead of printing")
    args = ap.parse_args()

    # Always measure the bare model, whatever the environment currently says.
    m.CALIBRATION = 1.0

    cfg = m.http("GET", m.os.environ.get("EOS_URL", "http://127.0.0.1:8503").rstrip("/") + "/v1/config")
    lat, lon = cfg["general"]["latitude"], cfg["general"]["longitude"]
    planes = cfg["pvforecast"]["planes"]

    since = dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=args.days)
    conn = connect()
    cur = conn.cursor()
    actual = hourly_stat(cur, PV_SENSOR, since)
    soc = hourly_stat(cur, SOC_SENSOR, since)
    export = hourly_stat(cur, EXPORT_SENSOR, since)
    cur.close()
    conn.close()

    modelled = model_series(past_weather(lat, lon, args.days), lat, lon, planes)

    pairs, skipped_full = [], 0
    for hour, mod in sorted(modelled.items()):
        act = actual.get(hour)
        if act is None or hour < since or mod < MIN_KW:
            continue
        # A full battery with no export headroom means the inverter may have
        # been throttled — the roof could have made more than was measured.
        # Such hours say nothing about model bias, so drop them.
        if (soc.get(hour, 0) or 0) >= 99 and (export.get(hour, 0) or 0) <= 0.05:
            skipped_full += 1
            continue
        pairs.append((hour, mod, act))

    if len(pairs) < 20:
        msg = f"only {len(pairs)} usable hours — too thin to calibrate"
        if args.report_dir:
            # Say so rather than staying silent: a quarterly job that produces
            # nothing looks identical to one that never ran.
            write_drop(f"Zu wenig Datengrundlage: {msg}", None, args.report_dir)
            return
        raise SystemExit(msg)

    sum_mod = sum(p[1] for p in pairs)
    sum_act = sum(p[2] for p in pairs)
    factor = sum_act / sum_mod
    ratios = [p[2] / p[1] for p in pairs]

    def rmse(f):
        return (sum((f * mo - ac) ** 2 for _, mo, ac in pairs) / len(pairs)) ** 0.5

    days_covered = len({p[0].date() for p in pairs})
    lines = [
        f"Zeitraum      : {pairs[0][0]:%Y-%m-%d} bis {pairs[-1][0]:%Y-%m-%d} "
        f"({days_covered} Tage, {len(pairs)} Stunden > {MIN_KW} kW)",
    ]
    if skipped_full:
        lines.append(
            f"Ausgeschlossen: {skipped_full} h mit vollem Akku ohne Einspeisung (evtl. abgeregelt)"
        )
    lines += [
        f"Energie       : Modell {sum_mod:.0f} kWh vs. Ist {sum_act:.0f} kWh",
        f"Median-Verhalt: {statistics.median(ratios):.3f}  (Ist/Modell je Stunde)",
        f"RMSE roh      : {rmse(1.0):.3f} kW",
        f"RMSE kalibr.  : {rmse(factor):.3f} kW",
        "",
        f"→ empfohlener PV_CALIBRATION = {factor:.3f}",
    ]
    # The factor may only fix a systematic offset. If it does not move the RMSE,
    # what is left is scatter — and no constant corrects scatter.
    if rmse(factor) >= rmse(1.0):
        verdict = ("Der Faktor verbessert den RMSE NICHT — das ist Streuung, keine "
                   "Schieflage. Nicht übernehmen, bei 1.0 bleiben.")
    elif abs(1 - factor) < 0.03:
        verdict = (f"Abweichung unter 3 % — das Modell ist gut genug. Korrektur auf "
                   f"{factor:.3f} optional, kein Handlungsdruck.")
    else:
        verdict = (f"Systematische Abweichung von {abs(1 - factor) * 100:.0f} %. "
                   f"PV_CALIBRATION={factor:.3f} in der .env setzen.")
    lines.append(f"  {verdict}")

    if args.report_dir:
        write_drop("\n".join(lines), verdict, args.report_dir)
        return

    print("\n".join(lines))

    if args.verbose:
        by_day = {}
        for hour, mod, act in pairs:
            d = hour.date()
            a, b = by_day.get(d, (0.0, 0.0))
            by_day[d] = (a + mod, b + act)
        print("\nTag          Modell    Ist   Verh.")
        for d in sorted(by_day):
            mo, ac = by_day[d]
            print(f"{d}  {mo:6.1f} {ac:6.1f}  {ac / mo:5.2f}")


if __name__ == "__main__":
    main()
