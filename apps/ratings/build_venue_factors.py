"""
build_venue_factors.py — a per-venue SCORING multiplier for the sim (the pitch layer).

Pitch is the biggest non-player factor in cricket. We measure each ground's scoring
environment as its median 1st-innings total over the last 1 year, relative to the global
median, and expose it as a factor the sim uses to scale run production up (roads) or down
(bowling decks). Shrunk toward 1.0 by match count so a 2-game ground doesn't swing wildly.

Output: data/processed/sim_ratings/venue_factors.csv   (venue, factor, n_matches)
Run:    python build_venue_factors.py
"""
from __future__ import annotations

from pathlib import Path

import pandas as pd

HERE = Path(__file__).resolve().parent
try:
    from cricketlib.paths import PROCESSED
except Exception:
    PROCESSED = HERE.parent.parent / "data" / "processed"
INN = PROCESSED / "cricsheet_innings.parquet"
OUT = PROCESSED / "sim_ratings" / "venue_factors.csv"

CUTOFF = "2025-07-07"
PRIOR_MATCHES = 6          # shrink strength (match-equivalents) toward global median


def main():
    inn = pd.read_parquet(INN)
    inn["date"] = pd.to_datetime(inn["date"])
    inn = inn[(inn["date"] >= CUTOFF) & (inn["innings_no"] == 1)]
    # 1st-innings total per match
    tot = inn.groupby(["match_id", "venue"])["runs"].sum().reset_index()
    tot = tot[tot["runs"] >= 60]                       # drop rain-wrecked innings
    glob = tot["runs"].median()
    g = tot.groupby("venue")["runs"].agg(["median", "size"])
    # empirical-Bayes shrink each venue's median toward the global median by match count
    g["factor_raw"] = g["median"] / glob
    w = g["size"] / (g["size"] + PRIOR_MATCHES)
    g["factor"] = (w * g["factor_raw"] + (1 - w) * 1.0).round(3)
    g = g.rename(columns={"size": "n_matches"}).reset_index()
    g = g[g["n_matches"] >= 2].sort_values("factor", ascending=False)

    OUT.parent.mkdir(parents=True, exist_ok=True)
    g[["venue", "factor", "n_matches"]].to_csv(OUT, index=False)
    print(f"global median 1st-inns total (last 1y): {glob:.0f}")
    print(f"venues rated: {len(g)}  -> {OUT}")
    print("\nhighest-scoring (roads, factor>1 -> lift run production):")
    print(g.head(6)[["venue", "factor", "n_matches"]].to_string(index=False))
    print("\nlowest-scoring (bowling decks, factor<1 -> suppress):")
    print(g.tail(6)[["venue", "factor", "n_matches"]].to_string(index=False))


if __name__ == "__main__":
    main()
