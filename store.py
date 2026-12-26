#!/usr/bin/env python3
"""Storage for the traffic collector.

Two backends, chosen automatically:

  CsvStore   — appends to data/readings/YYYY-MM-DD.csv (default, zero setup)
  PgStore    — inserts into Postgres when DATABASE_URL is set (Supabase, Neon, local)

Both deduplicate on (segment_id, observed_at_utc), so a retried or duplicated
workflow run can never double-write a reading.
"""

from __future__ import annotations

import csv
import os
from pathlib import Path

ROOT = Path(__file__).resolve().parent

FIELDS = [
    "segment_id",
    "name",
    "osm_way_id",
    "observed_at_utc",
    "observed_at_ist",
    "current_speed_kmh",
    "free_flow_speed_kmh",
    "current_travel_time_s",
    "free_flow_travel_time_s",
    "confidence",
    "road_closed",
    "frc",
    "congestion_index",
    "http_status",
    "error",
]


class CsvStore:
    """One file per IST day, append-only, header written once."""

    def __init__(self, data_dir: Path | None = None):
        self.dir = Path(data_dir or os.environ.get("DATA_DIR") or ROOT / "data" / "readings")
        self.dir.mkdir(parents=True, exist_ok=True)

    def describe(self) -> str:
        return f"csv:{self.dir}"

    def append(self, rows: list[dict]) -> int:
        if not rows:
            return 0
        by_day: dict[str, list[dict]] = {}
        for row in rows:
            by_day.setdefault(row["observed_at_ist"][:10], []).append(row)

        written = 0
        for day, day_rows in by_day.items():
            path = self.dir / f"{day}.csv"
            seen: set[tuple[str, str]] = set()
            if path.exists():
                with open(path, newline="", encoding="utf-8") as fh:
                    for old in csv.DictReader(fh):
                        seen.add((old.get("segment_id", ""), old.get("observed_at_utc", "")))
            fresh = [r for r in day_rows if (r["segment_id"], r["observed_at_utc"]) not in seen]
            if not fresh:
                continue
            write_header = not path.exists() or path.stat().st_size == 0
            with open(path, "a", newline="", encoding="utf-8") as fh:
                writer = csv.DictWriter(fh, fieldnames=FIELDS, extrasaction="ignore")
                if write_header:
                    writer.writeheader()
                for row in fresh:
                    writer.writerow(row)
            written += len(fresh)
        return written


class PgStore:
    """Postgres via psycopg 3. Schema lives in schema.sql."""

    def __init__(self, dsn: str):
        try:
            import psycopg  # noqa: F401
        except ImportError as exc:  # pragma: no cover
            raise SystemExit(
                "DATABASE_URL is set but psycopg is not installed.\n"
                "Run: pip install 'psycopg[binary]'   (or unset DATABASE_URL to use CSV)"
            ) from exc
        self.dsn = dsn

    def describe(self) -> str:
        return "postgres"

    def append(self, rows: list[dict]) -> int:
        if not rows:
            return 0
        import psycopg

        cols = ", ".join(FIELDS)
        placeholders = ", ".join(["%s"] * len(FIELDS))
        sql = (
            f"INSERT INTO traffic_readings ({cols}) VALUES ({placeholders}) "
            "ON CONFLICT (segment_id, observed_at_utc) DO NOTHING"
        )
        values = [
            tuple(None if r.get(f) == "" else r.get(f) for f in FIELDS) for r in rows
        ]
        with psycopg.connect(self.dsn, connect_timeout=15) as conn:
            with conn.cursor() as cur:
                cur.executemany(sql, values)
                written = cur.rowcount
            conn.commit()
        return max(written, 0)


def make_store():
    dsn = os.environ.get("DATABASE_URL", "").strip()
    return PgStore(dsn) if dsn else CsvStore()
