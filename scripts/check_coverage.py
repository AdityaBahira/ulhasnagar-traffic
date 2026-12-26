#!/usr/bin/env python3
"""Coverage check: does TomTom actually have traffic data on YOUR roads?

The probe showed a segment 10 km away from the point you asked for, at every
zoom. That usually means one of two things: the points are not on TomTom's
network, or TomTom has no flow coverage in Ulhasnagar at all and is handing
back the nearest road that does have data.

This script answers that in about a minute. For every segment in
config/segments.csv it asks the API for that point, then measures how far the
returned geometry is from the point you asked for:

    < 300 m   good  - TomTom matched your road
    300-1000  loose - it matched a road nearby; worth a look
    > 1000 m  miss  - it returned some other road entirely

It also probes one control point in central Mumbai. If the control matches but
Ulhasnagar does not, the API is fine and the problem is local coverage.

    python scripts/check_coverage.py
    python scripts/check_coverage.py --zoom 18
    python scripts/check_coverage.py --control 19.0176,72.8562
"""

from __future__ import annotations

import argparse
import csv
import json
import math
import os
import sys
import time
import urllib.parse
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
BASE = os.environ.get("TOMTOM_BASE_URL") or "https://api.tomtom.com/traffic/services/4/flowSegmentData/absolute/{zoom}/json"
DEFAULT_CONTROL = "19.0176,72.8562"  # Dadar, Mumbai — a road TomTom certainly covers


def haversine_m(lat1, lon1, lat2, lon2):
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = p2 - p1
    dl = math.radians(lon2 - lon1)
    h = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * 6371000 * math.asin(math.sqrt(h))


def nearest_distance_m(lat, lon, coords):
    """Shortest distance from the queried point to any vertex TomTom returned."""
    if not coords:
        return None
    return min(haversine_m(lat, lon, c["latitude"], c["longitude"]) for c in coords)


def fetch(lat, lon, key, zoom):
    qs = urllib.parse.urlencode({"key": key, "point": f"{lat},{lon}", "unit": "kmph", "thickness": 1})
    url = BASE.format(zoom=zoom) + "?" + qs
    req = urllib.request.Request(url, headers={"User-Agent": "ulhasnagar-traffic-project/1.0"})
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            return json.loads(resp.read().decode()), None
    except Exception as exc:  # noqa: BLE001
        return None, f"{type(exc).__name__}: {exc}"


def grade(d):
    if d is None:
        return "no data"
    if d < 300:
        return "good"
    if d < 1000:
        return "loose"
    return "MISS"


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--config", type=Path, default=ROOT / "config" / "segments.csv")
    ap.add_argument("--zoom", type=int, default=14)
    ap.add_argument("--control", default=DEFAULT_CONTROL, help="lat,lon of a point known to be covered; '' to skip")
    ap.add_argument("--limit", type=int, default=None)
    args = ap.parse_args()

    key = os.environ.get("TOMTOM_API_KEY", "").strip()
    if not key:
        print("TOMTOM_API_KEY is not set", file=sys.stderr)
        return 2

    with open(args.config, newline="", encoding="utf-8") as fh:
        rows = [r for r in csv.DictReader(fh) if (r.get("lat") or "").strip()]
    if args.limit:
        rows = rows[: args.limit]
    if not rows:
        print(f"no segments in {args.config}", file=sys.stderr)
        return 2

    print(f"checking {len(rows)} segment(s) at zoom {args.zoom}\n")
    print(f"{'segment':<9} {'dist_m':>8}  {'grade':<7} {'speed':>6} {'free':>5}  name")
    results = []
    for r in rows:
        lat, lon = float(r["lat"]), float(r["lon"])
        payload, err = fetch(lat, lon, key, args.zoom)
        if err:
            print(f"{r['segment_id']:<9} {'':>8}  ERROR   {err}")
            results.append((r["segment_id"], None))
            time.sleep(0.2)
            continue
        fsd = (payload or {}).get("flowSegmentData") or {}
        coords = (fsd.get("coordinates") or {}).get("coordinate") or []
        d = nearest_distance_m(lat, lon, coords)
        print(f"{r['segment_id']:<9} {d if d is None else round(d):>8}  {grade(d):<7} "
              f"{fsd.get('currentSpeed',''):>6} {fsd.get('freeFlowSpeed',''):>5}  {(r.get('name') or '')[:38]}")
        results.append((r["segment_id"], d))
        time.sleep(0.2)

    ok = sum(1 for _, d in results if d is not None and d < 300)
    loose = sum(1 for _, d in results if d is not None and 300 <= d < 1000)
    miss = sum(1 for _, d in results if d is not None and d >= 1000)
    errs = sum(1 for _, d in results if d is None)
    print(f"\nsummary: {ok} good, {loose} loose, {miss} miss, {errs} error  (of {len(results)})")

    if args.control:
        try:
            clat, clon = (float(x) for x in args.control.split(","))
        except ValueError:
            print("bad --control value; use lat,lon", file=sys.stderr)
            return 2
        payload, err = fetch(clat, clon, key, args.zoom)
        if err:
            print(f"control point failed: {err}")
        else:
            fsd = (payload or {}).get("flowSegmentData") or {}
            coords = (fsd.get("coordinates") or {}).get("coordinate") or []
            d = nearest_distance_m(clat, clon, coords)
            print(f"control point {clat},{clon}: {round(d) if d is not None else '?'} m from the returned road "
                  f"({grade(d)}), speed {fsd.get('currentSpeed','?')} / free-flow {fsd.get('freeFlowSpeed','?')}")

    print("\nhow to read it:")
    print("  control good + most segments MISS  -> TomTom has no flow coverage on these roads; the API is fine.")
    print("  control good + most segments good  -> the probe point was the problem; use these segments as they are.")
    print("  control also bad                   -> the key or the endpoint is the problem, not the location.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
