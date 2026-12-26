#!/usr/bin/env python3
"""One-command setup: build config/segments.csv for the Ulhasnagar corridor.

Run this on your own laptop (your internet can reach OpenStreetMap; the GitHub
runner cannot be asked to do this step because the result should be reviewed by you):

    python bootstrap.py

What it does
  1. Asks OpenStreetMap (Overpass) for every primary / secondary / tertiary /
     unclassified road inside the Ulhasnagar box.
  2. Scores each road: class, length, whether it has a name, and whether its
     name mentions Kalyan / Badlapur / Ulhasnagar (the state-highway spine).
  3. Picks the best 25, capped at 3 per ~330 m cell so they spread along the
     corridor instead of piling up at one junction.
  4. Writes config/segments.csv (the file the collector reads) and a preview
     map you can open in a browser: config/segments_preview.html
  5. If TOMTOM_API_KEY is set, probes ONE segment to confirm the API answers.

Options
    --count 25        number of segments (25 fits 20,000 requests/month at hourly)
    --bbox ...        "19.19,73.145,19.255,73.180"  (default: Ulhasnagar)
    --geojson FILE    use a local GeoJSON export instead of Overpass
    --no-probe        skip the API probe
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

ROOT = Path(__file__).resolve().parent
DEFAULT_BBOX = "19.190,73.145,19.255,73.180"  # Ulhasnagar, Thane (OpenStreetMap boundary)
CLASSES = ["primary", "secondary", "tertiary", "unclassified"]
WEIGHT = {"primary": 3.0, "secondary": 2.0, "tertiary": 1.5, "unclassified": 1.0}
OVERPASS = [
    "https://overpass-api.de/api/interpreter",
    "https://overpass.kumi.systems/api/interpreter",
    "https://overpass.private.coffee/api/interpreter",
]
UA = "ulhasnagar-traffic-project/1.0 (student project)"


# --------------------------------------------------------------------------- #
# geometry helpers
# --------------------------------------------------------------------------- #
def haversine_m(a, b):
    lat1, lon1, lat2, lon2 = map(math.radians, (a[0], a[1], b[0], b[1]))
    h = math.sin((lat2 - lat1) / 2) ** 2 + math.cos(lat1) * math.cos(lat2) * math.sin((lon2 - lon1) / 2) ** 2
    return 2 * 6371000 * math.asin(math.sqrt(h))


def midpoint(coords):
    """coords are (lat, lon) tuples; returns the point at half the line's length."""
    if len(coords) < 2:
        return coords[0]
    legs = [haversine_m(coords[i], coords[i + 1]) for i in range(len(coords) - 1)]
    total = sum(legs)
    if total == 0:
        return coords[0]
    half, walked = total / 2, 0.0
    for i, leg in enumerate(legs):
        if walked + leg >= half:
            frac = (half - walked) / leg if leg else 0.0
            return (
                coords[i][0] + frac * (coords[i + 1][0] - coords[i][0]),
                coords[i][1] + frac * (coords[i + 1][1] - coords[i][1]),
            )
        walked += leg
    return coords[-1]


# --------------------------------------------------------------------------- #
# Overpass
# --------------------------------------------------------------------------- #
def overpass_query(bbox: str, classes: list[str]) -> str:
    s, w, n, e = bbox.split(",")
    cls = "|".join(classes)
    return (
        f"[out:json][timeout:90];\n"
        f'way["highway"~"^({cls})$"]({s},{w},{n},{e});\n'
        f"out geom;"
    )


def fetch_overpass(query: str) -> list[dict]:
    last = None
    for url in OVERPASS:
        for attempt in (1, 2):
            try:
                data = urllib.parse.urlencode({"data": query}).encode()
                req = urllib.request.Request(url, data=data, headers={"User-Agent": UA})
                with urllib.request.urlopen(req, timeout=120) as resp:
                    payload = json.loads(resp.read().decode())
                return payload.get("elements", [])
            except Exception as exc:  # noqa: BLE001
                last = f"{url}: {type(exc).__name__}: {exc}"
                time.sleep(2)
        print(f"  mirror failed, trying the next one ({last})", file=sys.stderr)
    raise SystemExit(f"All Overpass mirrors failed. Last error: {last}")


# --------------------------------------------------------------------------- #
# scoring and selection
# --------------------------------------------------------------------------- #
def ways_to_candidates(elements: list[dict], classes: list[str], min_length_m: float) -> list[dict]:
    out, seen = [], set()
    for el in elements:
        tags = el.get("tags") or {}
        hw = tags.get("highway")
        if hw not in classes:
            continue
        geom = el.get("geometry") or []
        coords = [(p["lat"], p["lon"]) for p in geom if "lat" in p and "lon" in p]
        if len(coords) < 2:
            continue
        length = sum(haversine_m(coords[i], coords[i + 1]) for i in range(len(coords) - 1))
        if length < min_length_m:
            continue
        key = str(el.get("id"))
        if key in seen:
            continue
        seen.add(key)
        name = (tags.get("name") or "").strip()
        lat, lon = midpoint(coords)
        bonus = 0.0
        low = name.lower()
        if any(t in low for t in ("kalyan", "badlapur", "ulhasnagar")):
            bonus += 1.5
        if name:
            bonus += 0.5
        score = WEIGHT.get(hw, 1.0) * (1 + min(length, 1500) / 1500) + bonus
        out.append(
            {
                "osm_way_id": key,
                "name": name,
                "highway": hw,
                "lanes": tags.get("lanes") or "",
                "length_m": round(length),
                "lat": round(lat, 6),
                "lon": round(lon, 6),
                "score": round(score, 2),
                "coords": coords,
            }
        )
    return out


def pick_spread(candidates: list[dict], count: int, quotas: dict | None = None,
                per_cell: int = 3, cell_deg: float = 0.003) -> list[dict]:
    """Best-scoring first, with two guards: at most `per_cell` per ~330 m cell
    (so the 25 spread along the corridor, not pile up at one junction), and a
    quota per road class (so you get the highway spine AND the bazaar streets)."""
    quotas = quotas or {"primary": 8, "secondary": 8, "tertiary": 6, "unclassified": 3}
    ranked = sorted(candidates, key=lambda c: -c["score"])
    chosen: list[dict] = []
    used: dict[tuple, int] = {}

    def take(c: dict, cap: int) -> bool:
        cell = (round(c["lat"] / cell_deg), round(c["lon"] / cell_deg))
        if used.get(cell, 0) >= cap:
            return False
        chosen.append(c)
        used[cell] = used.get(cell, 0) + 1
        return True

    for cap in (per_cell, per_cell + 2, 10 ** 6):  # relax only if we run short
        for cls, quota in quotas.items():
            have = sum(1 for c in chosen if c["highway"] == cls)
            for c in ranked:
                if have >= quota or len(chosen) >= count:
                    break
                if c["highway"] != cls or c in chosen:
                    continue
                if take(c, cap):
                    have += 1
        for c in ranked:  # fill any slots left over
            if len(chosen) >= count:
                break
            if c not in chosen:
                take(c, cap)
        if len(chosen) >= count:
            break
    return chosen[:count]


# --------------------------------------------------------------------------- #
# outputs
# --------------------------------------------------------------------------- #
def write_segments(rows: list[dict], out: Path, prefix: str = "ULH") -> None:
    out.parent.mkdir(parents=True, exist_ok=True)
    fields = ["segment_id", "osm_way_id", "name", "highway", "lanes", "length_m", "lat", "lon"]
    with open(out, "w", newline="", encoding="utf-8") as fh:
        w = csv.DictWriter(fh, fieldnames=fields, extrasaction="ignore")
        w.writeheader()
        for i, r in enumerate(rows, start=1):
            r["segment_id"] = f"{prefix}-{i:03d}"
            w.writerow(r)


def write_preview(rows: list[dict], out: Path) -> None:
    """A tiny MapLibre page: open it in a browser and check the 25 points sit on roads."""
    feats = [
        {
            "type": "Feature",
            "properties": {"id": r["segment_id"], "name": r["name"] or "(unnamed)", "highway": r["highway"]},
            "geometry": {"type": "Point", "coordinates": [r["lon"], r["lat"]]},
        }
        for r in rows
    ]
    gj = json.dumps({"type": "FeatureCollection", "features": feats})
    html = """<!doctype html><meta charset="utf-8"><title>Ulhasnagar segments</title>
<link href="https://unpkg.com/maplibre-gl@4.7.1/dist/maplibre-gl.css" rel="stylesheet">
<script src="https://unpkg.com/maplibre-gl@4.7.1/dist/maplibre-gl.js"></script>
<style>html,body,#m{margin:0;height:100%%}#m{width:100%%}</style>
<div id="m"></div>
<script>
const gj = %s;
const map = new maplibregl.Map({container:'m', style:'https://tiles.openfreemap.org/styles/liberty',
  center:[73.1672,19.2236], zoom:13});
map.on('load', () => {
  map.addSource('seg', {type:'geojson', data: gj});
  map.addLayer({id:'seg', type:'circle', source:'seg', paint:{
    'circle-radius':6, 'circle-color':'#1F3864', 'circle-stroke-color':'#fff', 'circle-stroke-width':2}});
  map.addLayer({id:'lbl', type:'symbol', source:'seg', layout:{
    'text-field':['get','id'], 'text-size':11, 'text-offset':[0,1.1]},
    paint:{'text-color':'#1F3864','text-halo-color':'#fff','text-halo-width':2}});
  new maplibregl.NavigationControl().addTo(map);
  map.on('click','seg', e => { const p = e.features[0].properties;
    new maplibregl.Popup().setLngLat(e.lngLat).setHTML('<b>'+p.id+'</b><br>'+p.name+'<br>'+p.highway).addTo(map); });
});
</script>""" % gj
    out.write_text(html, encoding="utf-8")


# --------------------------------------------------------------------------- #
def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--count", type=int, default=25)
    ap.add_argument("--bbox", default=DEFAULT_BBOX)
    ap.add_argument("--geojson", type=Path, help="use a local GeoJSON instead of Overpass")
    ap.add_argument("--min-length-m", type=float, default=80.0)
    ap.add_argument("--out", type=Path, default=ROOT / "config" / "segments.csv")
    ap.add_argument("--no-probe", action="store_true")
    args = ap.parse_args()

    if args.geojson:
        data = json.loads(args.geojson.read_text(encoding="utf-8"))
        feats = data.get("features", [])
        elements = []
        for f in feats:
            g = f.get("geometry") or {}
            props = dict(f.get("properties") or {})
            coords = g.get("coordinates") or []
            if g.get("type") == "LineString":
                coords = [coords]
            geom = [{"lat": c[1], "lon": c[0]} for part in coords for c in part]
            elements.append({"id": props.get("id") or props.get("@id"), "tags": props, "geometry": geom})
        print(f"loaded {len(elements)} feature(s) from {args.geojson}")
    else:
        print(f"asking OpenStreetMap for roads in bbox {args.bbox} ...")
        elements = fetch_overpass(overpass_query(args.bbox, CLASSES))
        print(f"  {len(elements)} way(s) came back")

    cands = ways_to_candidates(elements, CLASSES, args.min_length_m)
    if not cands:
        print("no usable roads found — check the bbox or try --geojson", file=sys.stderr)
        return 1
    print(f"  {len(cands)} usable candidate(s) after filters")
    chosen = pick_spread(cands, args.count)
    chosen.sort(key=lambda c: (-c["score"], c["name"]))

    write_segments(chosen, args.out)
    write_preview(chosen, args.out.parent / "segments_preview.html")

    mix: dict[str, int] = {}
    for r in chosen:
        mix[r["highway"]] = mix.get(r["highway"], 0) + 1
    print(f"\nwrote {len(chosen)} segments to {args.out}  (" + ", ".join(f"{k} {v}" for k, v in sorted(mix.items())) + ")")
    for r in chosen[:8]:
        print(f"   {r['segment_id']}  {r['highway']:<12} {r['length_m']:>5} m  {r['name'][:40] or '(unnamed)'}")
    if len(chosen) > 8:
        print(f"   ... and {len(chosen) - 8} more")
    monthly = len(chosen) * 24 * 31
    print(f"\nbudget: {len(chosen)} segments x 24 hourly = {len(chosen) * 24}/day = {monthly:,}/month (free allowance 20,000)")
    print(f"open {args.out.parent / 'segments_preview.html'} in a browser to check the points sit on your roads")

    key = os.environ.get("TOMTOM_API_KEY", "").strip()
    if key and not args.no_probe and chosen:
        print("\nprobing the API for one segment ...")
        try:
            import subprocess

            rc = subprocess.call([sys.executable, str(ROOT / "collect.py"), "--probe", "--config", str(args.out)])
            if rc != 0:
                print("probe failed — check the key and the message above", file=sys.stderr)
                return rc
        except Exception as exc:  # noqa: BLE001
            print(f"could not run the probe: {exc}", file=sys.stderr)
    else:
        print("\nnext: set TOMTOM_API_KEY, then run  python collect.py --probe  to confirm the API answers")

    print("\nnext steps: commit config/segments.csv and push; add the TOMTOM_API_KEY secret; run the workflow once.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
