#!/usr/bin/env python3
"""Turn an OpenStreetMap export into config/segments.csv.

Workflow
  1. In JOSM, QGIS or Overpass Turbo, select the roads of your corridor and
     export as GeoJSON. Keep the tags (name, highway, lanes).
  2. Run:
        python scripts/make_segments.py --geojson ulhasnagar.geojson \
               --out config/segments.csv --classes primary secondary tertiary unclassified
  3. Check the printed count. The proposal targets 25 segments; the script
     warns outside 20-25.

Each row of the output is one segment, positioned at the MIDPOINT of the way —
the point TomTom's Flow Segment Data call needs.
"""

from __future__ import annotations

import argparse
import csv
import json
import math
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_CLASSES = ["primary", "secondary", "tertiary", "unclassified"]


def haversine_m(a: tuple[float, float], b: tuple[float, float]) -> float:
    lat1, lon1, lat2, lon2 = map(math.radians, (a[0], a[1], b[0], b[1]))
    dlat, dlon = lat2 - lat1, lon2 - lon1
    h = math.sin(dlat / 2) ** 2 + math.cos(lat1) * math.cos(lat2) * math.sin(dlon / 2) ** 2
    return 2 * 6371000 * math.asin(math.sqrt(h))


def midpoint(coords: list[list[float]]) -> tuple[float, float]:
    """Point at half the length of the line. coords are [lon, lat] pairs."""
    if len(coords) < 2:
        lon, lat = coords[0][:2]
        return float(lat), float(lon)
    pts = [(c[1], c[0]) for c in coords]
    legs = [haversine_m(pts[i], pts[i + 1]) for i in range(len(pts) - 1)]
    total = sum(legs)
    if total == 0:
        return pts[0]
    half, walked = total / 2, 0.0
    for i, leg in enumerate(legs):
        if walked + leg >= half:
            frac = (half - walked) / leg if leg else 0.0
            lat = pts[i][0] + frac * (pts[i + 1][0] - pts[i][0])
            lon = pts[i][1] + frac * (pts[i + 1][1] - pts[i][1])
            return lat, lon
        walked += leg
    return pts[-1]


def iter_lines(geometry: dict):
    kind = geometry.get("type")
    if kind == "LineString":
        yield geometry.get("coordinates") or []
    elif kind == "MultiLineString":
        for part in geometry.get("coordinates") or []:
            yield part


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--geojson", type=Path, required=True)
    ap.add_argument("--out", type=Path, default=ROOT / "config" / "segments.csv")
    ap.add_argument("--classes", nargs="+", default=DEFAULT_CLASSES)
    ap.add_argument("--min-length-m", type=float, default=80.0, help="drop tiny stubs")
    ap.add_argument("--prefix", default="ULH", help="segment_id prefix")
    args = ap.parse_args()

    data = json.loads(args.geojson.read_text(encoding="utf-8"))
    features = data.get("features") if data.get("type") == "FeatureCollection" else [data]

    rows, seen = [], set()
    for feat in features or []:
        props = feat.get("properties") or {}
        highway = (props.get("highway") or "").strip()
        if highway not in args.classes:
            continue
        osm_id = str(props.get("id") or props.get("@id") or props.get("osm_id") or "")
        key = (osm_id, props.get("name"))
        if osm_id and key in seen:
            continue
        seen.add(key)
        for coords in iter_lines(feat.get("geometry") or {}):
            if len(coords) < 2:
                continue
            length = sum(
                haversine_m((coords[i][1], coords[i][0]), (coords[i + 1][1], coords[i + 1][0]))
                for i in range(len(coords) - 1)
            )
            if length < args.min_length_m:
                continue
            lat, lon = midpoint(coords)
            rows.append(
                {
                    "segment_id": "",
                    "osm_way_id": osm_id,
                    "name": props.get("name") or "",
                    "highway": highway,
                    "lanes": props.get("lanes") or "",
                    "length_m": round(length),
                    "lat": f"{lat:.6f}",
                    "lon": f"{lon:.6f}",
                }
            )

    if not rows:
        print(
            "No segments matched. Check the --classes list against the highway tags "
            "in your export (open the file and search for \"highway\").",
            file=sys.stderr,
        )
        return 1

    rows.sort(key=lambda r: (r["highway"], r["name"] or "", r["osm_way_id"]))
    for i, row in enumerate(rows, start=1):
        row["segment_id"] = f"{args.prefix}-{i:03d}"

    args.out.parent.mkdir(parents=True, exist_ok=True)
    with open(args.out, "w", newline="", encoding="utf-8") as fh:
        writer = csv.DictWriter(fh, fieldnames=list(rows[0].keys()))
        writer.writeheader()
        writer.writerows(rows)

    print(f"wrote {len(rows)} segment(s) to {args.out}")
    by_class: dict[str, int] = {}
    for row in rows:
        by_class[row["highway"]] = by_class.get(row["highway"], 0) + 1
    print("by class:", ", ".join(f"{k}={v}" for k, v in sorted(by_class.items())))
    if len(rows) < 20:
        print("warning: fewer than 20 segments — widen the corridor or add a road class", file=sys.stderr)
    elif len(rows) > 25:
        print(
            "warning: more than 25 segments — at an hourly interval that exceeds the 20,000/month "
            "free allowance; trim to the busiest 25",
            file=sys.stderr,
        )
    print("next: python collect.py --probe   (confirm the API answers for one segment)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
