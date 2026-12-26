#!/usr/bin/env python3
"""Traffic collector — Ulhasnagar corridor project.

Runs ONE collection pass over every segment in config/segments.csv using the
TomTom Flow Segment Data API, and appends the readings to storage.

It is written to run unattended on GitHub's servers (see
.github/workflows/collect.yml), so your own PC can be switched off.

Usage
    python collect.py --once                # one pass, then exit
    python collect.py --loop --interval 1800  # local use: pass every 30 min
    python collect.py --probe               # fetch 1 segment, print the raw JSON
    python collect.py --dry-run             # show the plan, make no requests

Environment
    TOMTOM_API_KEY   required
    DATABASE_URL     optional; if set, rows go to Postgres instead of CSV
"""

from __future__ import annotations

import argparse
import csv
import json
import os
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import requests

from store import FIELDS, make_store

IST = timezone(timedelta(hours=5, minutes=30))
ROOT = Path(__file__).resolve().parent

# TomTom Traffic API v4 - Flow Segment Data, absolute speeds.
# {zoom} is filled in from --zoom (default 14). TomTom's docs note that lower
# zoom levels hide lower-importance roads, so a low zoom can snap your bazaar
# street to the highway next to it. 14 keeps tertiary streets resolvable.
# If TomTom retires this path for the newer Orbis Traffic API, only this
# constant and parse_flow() need to change.
DEFAULT_BASE = (
    "https://api.tomtom.com/traffic/services/4/flowSegmentData/absolute/{zoom}/json"
)


# --------------------------------------------------------------------------- #
# segments
# --------------------------------------------------------------------------- #
def load_segments(path: Path) -> list[dict]:
    if not path.exists():
        raise SystemExit(
            f"config file not found: {path}\n"
            "Create it with: python scripts/make_segments.py --geojson <export.geojson>"
        )
    with open(path, newline="", encoding="utf-8") as fh:
        rows = list(csv.DictReader(fh))
    usable = [r for r in rows if (r.get("lat") or "").strip() and (r.get("lon") or "").strip()]
    if not usable:
        raise SystemExit(f"{path} has no rows with lat/lon filled in")
    if len(usable) != len(rows):
        print(f"warning: skipped {len(rows) - len(usable)} segment(s) without lat/lon", file=sys.stderr)
    return usable


# --------------------------------------------------------------------------- #
# api
# --------------------------------------------------------------------------- #
def fetch_one(session: requests.Session, base: str, key: str, seg: dict, timeout: int = 12, zoom: int = 14):
    """Return (http_status, payload, error). Retries once on any failure."""
    url = base.replace("{zoom}", str(zoom))
    # Parameter values are case-sensitive per the TomTom docs: "kmph", not "KMPH".
    params = {
        "key": key,
        "point": f"{seg['lat']},{seg['lon']}",
        "unit": "kmph",
        "thickness": 1,
    }
    last_err = None
    for attempt in (1, 2):
        try:
            resp = session.get(url, params=params, timeout=timeout)
            if resp.status_code == 200:
                return 200, resp.json(), None
            if resp.status_code == 429:
                return 429, None, "quota exceeded (HTTP 429) — daily free-tier limit reached"
            if resp.status_code in (401, 403):
                return resp.status_code, None, "authentication failed — check TOMTOM_API_KEY"
            last_err = f"HTTP {resp.status_code}: {resp.text[:200]}"
        except requests.RequestException as exc:
            last_err = f"{type(exc).__name__}: {exc}"
        if attempt == 1:
            time.sleep(1.5)
    return None, None, last_err


def parse_flow(payload: dict, seg: dict, now_utc: datetime) -> dict:
    """Flatten one TomTom response into a row. Missing fields stay empty."""
    if not isinstance(payload, dict) or not isinstance(payload.get("flowSegmentData"), dict):
        raise ValueError(
            "unexpected response shape — top-level keys were "
            f"{list(payload)[:8] if isinstance(payload, dict) else type(payload).__name__}. "
            "Run: python collect.py --probe"
        )
    fsd = payload["flowSegmentData"]
    cur = fsd.get("currentSpeed")
    free = fsd.get("freeFlowSpeed")
    congestion = ""
    if isinstance(cur, (int, float)) and isinstance(free, (int, float)) and free > 0:
        congestion = round(1 - (cur / free), 4)

    row = {k: "" for k in FIELDS}
    row.update(
        segment_id=seg.get("segment_id", ""),
        name=seg.get("name", ""),
        osm_way_id=seg.get("osm_way_id", ""),
        observed_at_utc=now_utc.strftime("%Y-%m-%dT%H:%M:%SZ"),
        observed_at_ist=now_utc.astimezone(IST).strftime("%Y-%m-%dT%H:%M:%S+05:30"),
        current_speed_kmh=cur if cur is not None else "",
        free_flow_speed_kmh=free if free is not None else "",
        current_travel_time_s=fsd.get("currentTravelTime", ""),
        free_flow_travel_time_s=fsd.get("freeFlowTravelTime", ""),
        confidence=fsd.get("confidence", ""),
        road_closed=int(bool(fsd.get("roadClosure", False))),
        frc=fsd.get("frc", ""),
        congestion_index=congestion,
        http_status=200,
        error="",
    )
    return row


def failure_row(seg: dict, now_utc: datetime, status, error: str) -> dict:
    row = {k: "" for k in FIELDS}
    row.update(
        segment_id=seg.get("segment_id", ""),
        name=seg.get("name", ""),
        osm_way_id=seg.get("osm_way_id", ""),
        observed_at_utc=now_utc.strftime("%Y-%m-%dT%H:%M:%SZ"),
        observed_at_ist=now_utc.astimezone(IST).strftime("%Y-%m-%dT%H:%M:%S+05:30"),
        road_closed="",
        http_status=status if status is not None else "",
        error=(error or "unknown error")[:300],
    )
    return row


# --------------------------------------------------------------------------- #
# one pass
# --------------------------------------------------------------------------- #
def run_pass(args, segments: list[dict]) -> int:
    key = os.environ.get("TOMTOM_API_KEY", "").strip()
    if not key and not args.dry_run:
        raise SystemExit("TOMTOM_API_KEY is not set")
    base = os.environ.get("TOMTOM_BASE_URL", DEFAULT_BASE).strip()

    now = datetime.now(timezone.utc)
    print(f"pass at {now.strftime('%Y-%m-%dT%H:%M:%SZ')} over {len(segments)} segment(s)")

    if args.dry_run:
        print(f"dry run: would request {min(len(segments), args.max_requests)} segment(s) from {base}")
        return 0

    session = requests.Session()
    session.headers["User-Agent"] = "ulhasnagar-traffic-project/1.0"
    rows, ok, failed, quota_hit = [], 0, 0, False

    for i, seg in enumerate(segments[: args.max_requests], start=1):
        status, payload, err = fetch_one(session, base, key, seg, zoom=args.zoom)
        if status == 429:
            quota_hit = True
            print(f"  {seg['segment_id']}: quota hit, stopping this pass early", file=sys.stderr)
            break
        if payload is None:
            failed += 1
            rows.append(failure_row(seg, now, status, err))
            print(f"  {seg['segment_id']}: FAILED — {err}", file=sys.stderr)
        else:
            try:
                rows.append(parse_flow(payload, seg, now))
                ok += 1
            except ValueError as exc:
                failed += 1
                rows.append(failure_row(seg, now, status, str(exc)))
                print(f"  {seg['segment_id']}: unparseable — {exc}", file=sys.stderr)
        time.sleep(args.sleep)

    store = make_store()
    written = store.append(rows)
    print(f"done: {ok} ok, {failed} failed, {written} row(s) written to {store.describe()}")

    if quota_hit:
        print("warning: daily quota reached; the next scheduled pass will pick it up", file=sys.stderr)
        return 0
    if rows and failed / len(rows) > args.max_failure_rate:
        print(
            f"error: {failed}/{len(rows)} requests failed (over {args.max_failure_rate:.0%}); "
            "failing the job so GitHub emails you",
            file=sys.stderr,
        )
        return 1
    return 0


def probe(args) -> int:
    key = os.environ.get("TOMTOM_API_KEY", "").strip()
    if not key:
        raise SystemExit("TOMTOM_API_KEY is not set")
    segments = load_segments(args.config)
    seg = segments[0]
    base = os.environ.get("TOMTOM_BASE_URL", DEFAULT_BASE).strip()
    print(f"probing segment {seg['segment_id']} at {seg['lat']},{seg['lon']} via {base} (zoom {args.zoom})\n")
    status, payload, err = fetch_one(requests.Session(), base, key, seg, zoom=args.zoom)
    print(f"HTTP {status}")
    if payload is None:
        print(f"error: {err}")
        return 1
    print(json.dumps(payload, indent=2)[:2000])
    print("\nparsed row:")
    print(json.dumps(parse_flow(payload, seg, datetime.now(timezone.utc)), indent=2))
    coords = (payload.get("flowSegmentData") or {}).get("coordinates", {}).get("coordinate") or []
    print(f"\nsegment TomTom returned: {len(coords)} point(s) — first: {coords[0] if coords else None}")
    print("compare those coordinates with the OSM way you exported. If they sit on a different road,")
    print("raise --zoom (e.g. 16) and probe again.")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--config", type=Path, default=ROOT / "config" / "segments.csv")
    ap.add_argument("--once", action="store_true", help="one pass then exit (default)")
    ap.add_argument("--loop", action="store_true", help="keep running locally")
    ap.add_argument("--interval", type=int, default=1800, help="seconds between passes in --loop mode")
    ap.add_argument("--probe", action="store_true", help="fetch one segment and print the raw response")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--limit", type=int, default=None, help="only the first N segments (testing)")
    ap.add_argument("--max-requests", type=int, default=60, help="hard cap per pass, protects the free quota")
    ap.add_argument("--max-failure-rate", type=float, default=0.2)
    ap.add_argument("--sleep", type=float, default=0.15, help="pause between requests, seconds")
    ap.add_argument("--zoom", type=int, default=14, help="TomTom zoom level (0-22); higher resolves smaller roads")
    args = ap.parse_args()

    if args.probe:
        return probe(args)

    segments = load_segments(args.config)
    if args.limit:
        segments = segments[: args.limit]

    if not args.loop:
        return run_pass(args, segments)

    print(f"loop mode: a pass every {args.interval}s. Ctrl-C to stop.")
    while True:
        try:
            run_pass(args, segments)
        except SystemExit as exc:
            print(f"config problem: {exc}", file=sys.stderr)
            return 2
        time.sleep(args.interval)


if __name__ == "__main__":
    sys.exit(main())
