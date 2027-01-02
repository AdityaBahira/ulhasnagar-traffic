#!/usr/bin/env python3
"""Daily coverage check for the collector.

Reads data/readings/*.csv (or Postgres when DATABASE_URL is set) and reports how
much of the expected sampling was actually captured. Exits non-zero when
coverage falls below the threshold, so the GitHub Actions health-check job fails
and GitHub emails you. Run it by hand any time:

    python scripts/report_gaps.py --hours 24 --min-coverage 0.85
"""

from __future__ import annotations

import argparse
import csv
import os
import sys
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
CYCLE_MINUTES = 60  # one reading per segment per hour (the sampling interval)


def load_rows(hours: int) -> list[dict]:
    since = datetime.now(timezone.utc) - timedelta(hours=hours)
    dsn = os.environ.get("DATABASE_URL", "").strip()
    if dsn:
        import psycopg

        with psycopg.connect(dsn, connect_timeout=15) as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT segment_id, observed_at_utc, error FROM traffic_readings "
                    "WHERE observed_at_utc >= %s",
                    (since,),
                )
                return [
                    {"segment_id": r[0], "observed_at_utc": r[1].strftime("%Y-%m-%dT%H:%M:%SZ"), "error": r[2] or ""}
                    for r in cur.fetchall()
                ]

    data_dir = Path(os.environ.get("DATA_DIR") or ROOT / "data" / "readings")
    rows: list[dict] = []
    for path in sorted(data_dir.glob("*.csv")):
        with open(path, newline="", encoding="utf-8") as fh:
            for row in csv.DictReader(fh):
                ts = row.get("observed_at_utc", "")
                try:
                    when = datetime.strptime(ts, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
                except ValueError:
                    continue
                if when >= since:
                    rows.append(row)
    return rows


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--hours", type=int, default=24)
    ap.add_argument("--segments", type=int, default=None, help="expected segment count (default: read config)")
    ap.add_argument("--min-coverage", type=float, default=0.85)
    args = ap.parse_args()

    expected_segments = args.segments
    if expected_segments is None:
        cfg = ROOT / "config" / "segments.csv"
        if cfg.exists():
            with open(cfg, newline="", encoding="utf-8") as fh:
                expected_segments = sum(1 for _ in csv.DictReader(fh))
    if not expected_segments:
        print("cannot work out the segment count; pass --segments N", file=sys.stderr)
        return 2

    rows = load_rows(args.hours)
    if not rows:
        print(f"FAIL: no readings at all in the last {args.hours} h — is the collector running?")
        return 1

    cycles = max(1, int(args.hours * 60 / CYCLE_MINUTES))
    expected = cycles * expected_segments
    ok_rows = [r for r in rows if not (r.get("error") or "").strip()]
    coverage = len(ok_rows) / expected

    by_cycle: dict[str, int] = defaultdict(int)
    per_segment: dict[str, int] = defaultdict(int)
    errors: dict[str, int] = defaultdict(int)
    for row in ok_rows:
        by_cycle[row["observed_at_utc"][:16]] += 1
        per_segment[row["segment_id"]] += 1
    for row in rows:
        if (row.get("error") or "").strip():
            errors[row["error"][:60]] += 1

    print(f"window           : last {args.hours} h ({cycles} expected cycles x {expected_segments} segments)")
    print(f"good readings    : {len(ok_rows)} of {expected} expected  ({coverage:.1%})")
    print(f"cycles seen      : {len(by_cycle)} of {cycles}")

    thin = sorted(per_segment.items(), key=lambda kv: kv[1])[:5]
    if thin:
        print("thinnest segments: " + ", ".join(f"{k}={v}" for k, v in thin))
    if errors:
        print("error breakdown  :")
        for msg, count in sorted(errors.items(), key=lambda kv: -kv[1])[:5]:
            print(f"   {count:>5} x {msg}")

    if coverage < args.min_coverage:
        print(
            f"\nFAIL: coverage {coverage:.1%} is below the {args.min_coverage:.0%} threshold.",
            file=sys.stderr,
        )
        return 1
    print(f"\nOK: coverage {coverage:.1%} meets the {args.min_coverage:.0%} threshold.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
