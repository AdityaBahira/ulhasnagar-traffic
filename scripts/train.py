#!/usr/bin/env python3
"""Weekly retrain: features -> gradient boosting -> evaluate -> promote if better.

Runs from .github/workflows/train.yml (triggered by cron-job.org), reads every
CSV under data/readings/, and trains a 1-hour-ahead congestion model.

The champion/challenger rule
    models/metrics.json holds the score of the model that is live. A new model
    replaces it only if its held-out MAE is better by at least --min-gain
    (default 1%). Otherwise the old model stays. So a bad week cannot make the
    live model worse, and "improvement" means the same thing every week:
    lower error on the most recent week of data the model has never seen.

Usage
    python scripts/train.py
    python scripts/train.py --test-days 7 --valid-days 7 --min-gain 0.01
    python scripts/train.py --force      # promote even if it does not improve
"""

from __future__ import annotations

import argparse
import glob
import json
import sys
from datetime import datetime, timezone
from pathlib import Path

import numpy as np
import pandas as pd
from sklearn.ensemble import HistGradientBoostingRegressor

ROOT = Path(__file__).resolve().parents[1]
READINGS = ROOT / "data" / "readings"
MODELS = ROOT / "models"
MODEL_PATH = MODELS / "model.joblib"
METRICS_PATH = MODELS / "metrics.json"

LAGS = [1, 2, 3, 24, 168]
FEATURES = (
    ["hour", "dow", "is_weekend", "hour_sin", "hour_cos", "dow_sin", "dow_cos", "segment_code"]
    + [f"lag_{l}" for l in LAGS]
    + ["roll24_mean", "roll24_std"]
)


# --------------------------------------------------------------------------- #
def load_readings() -> pd.DataFrame:
    files = sorted(glob.glob(str(READINGS / "*.csv")))
    if not files:
        raise SystemExit(f"no CSV files under {READINGS}")
    frames = []
    for f in files:
        df = pd.read_csv(f, dtype={"segment_id": str, "error": str})
        if "congestion_index" not in df.columns:
            continue
        frames.append(df)
    if not frames:
        raise SystemExit("no readable CSVs with a congestion_index column")
    df = pd.concat(frames, ignore_index=True)

    # keep only rows that produced a real measurement
    err = df.get("error")
    if err is not None:
        df = df[err.isna() | (err.astype(str).str.strip() == "")]
    df["ci"] = pd.to_numeric(df.get("congestion_index"), errors="coerce")
    df["ts"] = pd.to_datetime(df["observed_at_utc"], utc=True, errors="coerce").dt.floor("h")
    df = df.dropna(subset=["ci", "ts", "segment_id"])
    df = df.drop_duplicates(subset=["segment_id", "ts"]).sort_values(["segment_id", "ts"])
    return df


def build_features(df: pd.DataFrame) -> pd.DataFrame:
    """One row per segment-hour, with calendar, lag and rolling features."""
    out = []
    for seg, d in df.groupby("segment_id"):
        d = d.set_index("ts").sort_index()
        full = pd.date_range(d.index.min(), d.index.max(), freq="h", tz="UTC")
        d = d.reindex(full)
        d["segment_id"] = seg
        out.append(d)
    df = pd.concat(out).reset_index().rename(columns={"index": "ts"})
    df = df.sort_values(["segment_id", "ts"]).reset_index(drop=True)

    local = df["ts"].dt.tz_convert("Asia/Kolkata")
    df["hour"] = local.dt.hour
    df["dow"] = local.dt.day_of_week
    df["is_weekend"] = (df["dow"] >= 5).astype(int)
    df["hour_sin"] = np.sin(2 * np.pi * df["hour"] / 24)
    df["hour_cos"] = np.cos(2 * np.pi * df["hour"] / 24)
    df["dow_sin"] = np.sin(2 * np.pi * df["dow"] / 7)
    df["dow_cos"] = np.cos(2 * np.pi * df["dow"] / 7)
    df["segment_code"] = df["segment_id"].astype("category").cat.codes

    g = df.groupby("segment_id")["ci"]
    for l in LAGS:
        df[f"lag_{l}"] = g.shift(l)
    df["roll24_mean"] = g.shift(1).rolling(24, min_periods=12).mean().reset_index(level=0, drop=True)
    df["roll24_std"] = g.shift(1).rolling(24, min_periods=12).std().reset_index(level=0, drop=True)
    return df


def seasonal_naive(train: pd.DataFrame, test: pd.DataFrame) -> np.ndarray:
    """Baseline: the mean congestion for that segment, weekday and hour."""
    table = train.groupby(["segment_code", "dow", "hour"])["ci"].mean()
    keys = list(zip(test["segment_code"], test["dow"], test["hour"]))
    pred = pd.Series(keys).map(table).to_numpy(dtype=float)
    fallback = train["ci"].mean()
    return np.where(np.isnan(pred), fallback, pred)


# --------------------------------------------------------------------------- #
def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--test-days", type=int, default=7)
    ap.add_argument("--valid-days", type=int, default=7)
    ap.add_argument("--min-days", type=int, default=21, help="refuse to train on less data than this")
    ap.add_argument("--min-gain", type=float, default=0.01, help="promote only if skill improves by this much")
    ap.add_argument("--force", action="store_true", help="promote regardless of the champion score")
    args = ap.parse_args()

    raw = load_readings()
    span_days = (raw["ts"].max() - raw["ts"].min()).total_seconds() / 86400
    print(f"readings: {len(raw):,} rows, {raw['segment_id'].nunique()} segments, "
          f"{raw['ts'].min():%Y-%m-%d} to {raw['ts'].max():%Y-%m-%d} ({span_days:.1f} days)")
    if span_days < args.min_days:
        print(f"not enough data yet: {span_days:.1f} days, need {args.min_days}. Nothing to do.")
        return 0

    df = build_features(raw)
    df = df.dropna(subset=FEATURES + ["ci"])
    if df.empty:
        print("no usable rows after feature building (all lags are empty). Nothing to do.")
        return 0

    end = df["ts"].max()
    test_start = end - pd.Timedelta(days=args.test_days)
    valid_start = test_start - pd.Timedelta(days=args.valid_days)

    train = df[df["ts"] < valid_start]
    valid = df[(df["ts"] >= valid_start) & (df["ts"] < test_start)]
    test = df[df["ts"] >= test_start]
    print(f"split: train {len(train):,} | valid {len(valid):,} | test {len(test):,} "
          f"(test = last {args.test_days} days, from {test_start:%Y-%m-%d %H:%M} UTC)")
    if len(train) < 500 or len(test) < 100:
        print("not enough rows to split. Nothing to do.")
        return 0

    model = HistGradientBoostingRegressor(
        max_iter=300, learning_rate=0.05, max_leaf_nodes=31,
        min_samples_leaf=20, l2_regularization=1.0, random_state=0,
    )
    model.fit(train[FEATURES], train["ci"])

    pred = model.predict(test[FEATURES])
    base = seasonal_naive(train, test)
    mae = float(np.mean(np.abs(pred - test["ci"].to_numpy())))
    base_mae = float(np.mean(np.abs(base - test["ci"].to_numpy())))
    skill = 1 - mae / base_mae if base_mae > 0 else float("nan")

    print(f"model MAE {mae:.4f} | baseline MAE {base_mae:.4f} | skill {skill:+.1%}")

    champion = {}
    if METRICS_PATH.exists():
        try:
            champion = json.loads(METRICS_PATH.read_text())
        except Exception:  # noqa: BLE001
            champion = {}
    old_skill = champion.get("skill")
    old_mae = champion.get("mae")

    promote = args.force or old_skill is None or (skill >= old_skill + args.min_gain)
    if not promote:
        print(f"champion stays: current skill {old_skill:+.1%} (MAE {old_mae:.4f}); "
              f"new skill {skill:+.1%} is not better by {args.min_gain:.0%}")
        return 0

    import joblib

    MODELS.mkdir(parents=True, exist_ok=True)
    joblib.dump({"model": model, "features": FEATURES}, MODEL_PATH)
    metrics = {
        "trained_at_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "mae": round(mae, 4),
        "baseline_mae": round(base_mae, 4),
        "skill": round(float(skill), 4),
        "n_train": int(len(train)),
        "n_valid": int(len(valid)),
        "n_test": int(len(test)),
        "test_start_utc": test_start.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "test_end_utc": end.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "segments": int(df["segment_code"].nunique()),
        "features": FEATURES,
        "previous_skill": old_skill,
    }
    METRICS_PATH.write_text(json.dumps(metrics, indent=2) + "\n")
    print(f"promoted: model saved to {MODEL_PATH.relative_to(ROOT)} "
          f"(previous skill {old_skill if old_skill is not None else 'none'})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
