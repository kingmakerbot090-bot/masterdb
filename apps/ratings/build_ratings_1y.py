"""
build_ratings_1y.py — rebuild the simulator's player ratings on the LAST 1 YEAR of
all-league T20 ball-by-ball data (recency: pitch & form drift beyond ~12 months).

Replaces the toy's IPL-2008-2016 ratings. Reads the Cricsheet JSON we already have,
keeps only matches with date >= cutoff and match_type T20, maps every legal ball to a
7-way outcome (0/1/2/3/4/6/W) in its phase (powerplay/middle/death), then applies the
same Bayesian shrinkage as ratings.py (n/(n+300) toward the phase baseline).

Output (data/processed/sim_ratings/): baseline.csv, batter_ratings.csv, bowler_ratings.csv
Run: python build_ratings_1y.py
"""
from __future__ import annotations

import glob
import json
from pathlib import Path

import pandas as pd

import ratings as R   # reuse build_ratings() so the sim stays consistent

HERE = Path(__file__).resolve().parent
CRIC = HERE.parent / "edge_dashboard" / "cricsheet"     # TODO(monorepo): -> data/raw
try:
    from cricketlib.paths import PROCESSED
except Exception:
    PROCESSED = HERE.parent.parent / "data" / "processed"
OUT = PROCESSED / "sim_ratings"

CUTOFF = "2025-07-07"          # last 1 year (today is 2026-07-07)
LEAGUES = ["mlc", "sat", "ilt", "ipl", "t20s", "cpl"]


def phase_of(over: int) -> str:
    if over < 6:
        return "powerplay"
    if over < 15:
        return "middle"
    return "death"


def parse_deliveries(start=CUTOFF, end=None):
    """Deliveries for T20 matches with start <= match_date < end (end=None -> today)."""
    rows = []
    files = [f for lg in LEAGUES for f in glob.glob(str(CRIC / lg / "*.json"))]
    kept = 0
    for i, f in enumerate(files, 1):
        try:
            d = json.load(open(f, encoding="utf-8"))
        except Exception:
            continue
        info = d.get("info", {})
        dates = info.get("dates") or []
        md = min(dates) if dates else None
        if not md or md < start or (end is not None and md >= end):
            continue
        if info.get("match_type") != "T20":
            continue
        kept += 1
        for inn in d.get("innings", []):
            for ov in inn.get("overs", []):
                ph = phase_of(ov.get("over", 0))
                for dl in ov.get("deliveries", []):
                    bat = dl.get("batter", ""); bowl = dl.get("bowler", "")
                    if not bat or not bowl:
                        continue
                    extras = dl.get("extras", {})
                    illegal = 1 if ("wides" in extras or "noballs" in extras) else 0
                    wicket = 1 if any(w.get("player_out") == bat
                                      for w in dl.get("wickets", [])) else 0
                    rows.append((bat, bowl, dl.get("runs", {}).get("batter", 0),
                                 wicket, illegal, ph))
        if i % 1500 == 0:
            print(f"  scanned {i}/{len(files)} files, kept {kept} matches, {len(rows)} balls", flush=True)
    df = pd.DataFrame(rows, columns=["batter", "bowler", "runs_bat", "wicket", "illegal", "phase"])
    print(f"kept {kept} T20 matches since {CUTOFF}: {len(df):,} deliveries", flush=True)
    return df


def build(start=CUTOFF, end=None, outdir=OUT):
    """Rebuild ratings from T20 deliveries in [start, end). For as-of validation pass
    end = test-window start so no future data leaks into the ratings."""
    df = parse_deliveries(start, end)
    outdir.mkdir(parents=True, exist_ok=True)
    dpath = outdir / "deliveries_1y.csv"
    df.to_csv(dpath, index=False)
    baseline, batters, bowlers = R.build_ratings(dpath)
    baseline.to_csv(outdir / "baseline.csv")
    batters.to_csv(outdir / "batter_ratings.csv")
    bowlers.to_csv(outdir / "bowler_ratings.csv")
    return baseline, batters, bowlers


def main():
    baseline, batters, bowlers = build(CUTOFF, None, OUT)

    print("\nphase baseline (per-ball outcome probs):")
    print(baseline.round(3).to_string())
    print(f"\nbatters rated: {batters.index.get_level_values(0).nunique()} | "
          f"bowlers rated: {bowlers.index.get_level_values(0).nunique()}")
    # sanity: recent top death hitters should be current stars, not 2010-era names
    d = batters.xs("death", level="phase").copy()
    d = d[d["balls"] >= 100]
    d["exp_rpb"] = d["1"] + 2*d["2"] + 3*d["3"] + 4*d["4"] + 6*d["6"]
    print("\nSANITY - top 10 death-overs batters by exp runs/ball (min 100 balls, last 1y):")
    print(d.sort_values("exp_rpb", ascending=False).head(10)[["exp_rpb", "6", "W", "balls"]].round(3).to_string())
    print(f"\nwrote ratings to {OUT}")


if __name__ == "__main__":
    main()
