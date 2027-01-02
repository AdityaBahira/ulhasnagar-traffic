#!/usr/bin/env python3
"""Fill the weather and holiday tables for every hour of readings we hold.

Two outputs, both idempotent (re-running only adds what is missing):

    data/weather/weather_hourly.csv   one row per hour, IST
    data/calendar/holidays.csv        one row per date that is a public holiday

Weather comes from Open-Meteo (free, no key). The archive endpoint (ERA5
reanalysis) is used for older days; recent days, which the archive lags by a
few days, fall back to the forecast API's past_days. Each row records which
source it came from.

Run it by hand any time:

    python scripts/enrich.py
    python scripts/enrich.py --days 30        # only the last 30 days
"""

from __future__ import annotations

import argparse
import csv
import json
import os
import sys
import time
import urllib.parse
import urllib.request
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
READINGS = ROOT / "data" / "readings"
WEATHER_OUT = ROOT / "data" / "weather" / "weather_hourly.csv"
HOLIDAY_OUT = ROOT / "data" / "calendar" / "holidays.csv"
LOCAL_EVENTS = ROOT / "data" / "calendar" / "local_events.csv"

ARCHIVE = "https://archive-api.open-meteo.com/v1/archive"
FORECAST = "https://api.open-meteo.com/v1/forecast"
HOURLY_VARS = [
    "temperature_2m", "precipitation", "rain", "relative_humidity_2m",
    "wind_speed_10m", "visibility", "weather_code",
]
FIELDS = ["hour_ist", "temperature_c", "precipitation_mm", "rain_mm",
          "humidity_pct", "wind_kmh", "visibility_m", "weather_code", "source"]
UA = "ulhasnagar-traffic-project/1.0"
IST = timezone(timedelta(hours=5, minutes=30))


# --------------------------------------------------------------------------- #
def corridor_centre() -> tuple[float, float]:
    cfg = ROOT / "config" / "segments.csv"
    if not cfg.exists():
        return 19.2236, 73.1672
    with open(cfg, newline="", encoding="utf-8") as fh:
        rows = [r for r in csv.DictReader(fh) if (r.get("lat") or "").strip()]
    if not rows:
        return 19.2236, 73.1672
    lat = sum(float(r["lat"]) for r in rows) / len(rows)
    lon = sum(float(r["lon"]) for r in rows) / len(rows)
    return round(lat, 4), round(lon, 4)


def reading_span() -> tuple[date, date] | None:
    files = sorted(READINGS.glob("*.csv"))
    if not files:
        return None
    dates = []
    for f in files:
        try:
            dates.append(datetime.strptime(f.stem, "%Y-%m-%d").date())
        except ValueError:
            continue
    if not dates:
        return None
    return min(dates), max(dates)


def get_json(url: str, params: dict) -> dict | None:
    full = url + "?" + urllib.parse.urlencode(params)
    req = urllib.request.Request(full, headers={"User-Agent": UA})
    try:
        with urllib.request.urlopen(req, timeout=40) as resp:
            return json.loads(resp.read().decode())
    except Exception as exc:  # noqa: BLE001
        print(f"  request failed ({type(exc).__name__}: {exc}) — {url}", file=sys.stderr)
        return None


def rows_from_payload(payload: dict, source: str) -> list[dict]:
    h = (payload or {}).get("hourly") or {}
    times = h.get("time") or []
    out = []
    for i, t in enumerate(times):
        def v(key):
            arr = h.get(key) or []
            return arr[i] if i < len(arr) else None
        if v("temperature_2m") is None:
            continue
        out.append({
            "hour_ist": t,
            "temperature_c": v("temperature_2m"),
            "precipitation_mm": v("precipitation"),
            "rain_mm": v("rain"),
            "humidity_pct": v("relative_humidity_2m"),
            "wind_kmh": v("wind_speed_10m"),
            "visibility_m": v("visibility"),
            "weather_code": v("weather_code"),
            "source": source,
        })
    return out


def fetch_weather(lat: float, lon: float, start: date, end: date) -> dict[str, dict]:
    """Returns {hour_ist: row}. Archive first, forecast past_days for the rest."""
    got: dict[str, dict] = {}

    # 1. archive (reanalysis) — lags a few days behind today
    payload = get_json(ARCHIVE, {
        "latitude": lat, "longitude": lon,
        "start_date": start.isoformat(), "end_date": end.isoformat(),
        "hourly": ",".join(HOURLY_VARS), "timezone": "Asia/Kolkata",
    })
    if payload:
        for row in rows_from_payload(payload, "archive"):
            got[row["hour_ist"]] = row

    # 2. forecast past_days for anything the archive did not cover
    need_recent = end >= (date.today() - timedelta(days=10))
    if need_recent:
        past = min(92, max(1, (date.today() - start).days + 1))
        payload = get_json(FORECAST, {
            "latitude": lat, "longitude": lon,
            "hourly": ",".join(HOURLY_VARS), "past_days": past,
            "forecast_days": 1, "timezone": "Asia/Kolkata",
        })
        if payload:
            for row in rows_from_payload(payload, "forecast_past"):
                got.setdefault(row["hour_ist"], row)
    return got


def write_weather(got: dict[str, dict]) -> int:
    existing: dict[str, dict] = {}
    if WEATHER_OUT.exists():
        with open(WEATHER_OUT, newline="", encoding="utf-8") as fh:
            for r in csv.DictReader(fh):
                existing[r["hour_ist"]] = r
    added = 0
    for k, row in got.items():
        if k not in existing:
            existing[k] = row
            added += 1
    WEATHER_OUT.parent.mkdir(parents=True, exist_ok=True)
    with open(WEATHER_OUT, "w", newline="", encoding="utf-8") as fh:
        w = csv.DictWriter(fh, fieldnames=FIELDS)
        w.writeheader()
        for k in sorted(existing):
            w.writerow({f: existing[k].get(f, "") for f in FIELDS})
    return added


# --------------------------------------------------------------------------- #
def write_holidays(start: date, end: date) -> int:
    try:
        import holidays as hlib
    except ImportError:
        print("the 'holidays' package is not installed — skipping holidays "
              "(pip install holidays)", file=sys.stderr)
        return 0

    years = list(range(start.year, end.year + 1))
    cal = hlib.country_holidays("IN", subdiv="MH", years=years)
    rows: dict[str, str] = {d.isoformat(): name for d, name in cal.items()}

    # optional hand-maintained extras: date,name,type
    if LOCAL_EVENTS.exists():
        with open(LOCAL_EVENTS, newline="", encoding="utf-8") as fh:
            for r in csv.DictReader(fh):
                d = (r.get("date") or "").strip()
                if d:
                    rows[d] = (r.get("name") or "local event").strip()

    HOLIDAY_OUT.parent.mkdir(parents=True, exist_ok=True)
    with open(HOLIDAY_OUT, "w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh)
        w.writerow(["date", "name"])
        for d in sorted(rows):
            w.writerow([d, rows[d]])
    return len(rows)


# --------------------------------------------------------------------------- #
def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--days", type=int, default=None, help="only the last N days of readings")
    args = ap.parse_args()

    span = reading_span()
    if span is None:
        print("no readings yet — nothing to enrich")
        return 0
    start, end = span
    if args.days:
        start = max(start, end - timedelta(days=args.days))
    lat, lon = corridor_centre()
    print(f"weather for {start} to {end} at {lat},{lon} (corridor centre)")

    got = fetch_weather(lat, lon, start, end)
    added = write_weather(got)
    print(f"weather: {len(got)} hour(s) fetched, {added} new, "
          f"{sum(1 for _ in open(WEATHER_OUT)) - 1} total in {WEATHER_OUT.relative_to(ROOT)}")

    n_hol = write_holidays(start, end)
    print(f"holidays: {n_hol} date(s) written to {HOLIDAY_OUT.relative_to(ROOT)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
