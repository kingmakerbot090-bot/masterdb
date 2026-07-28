"""Step 4: Closing Line Value -- the ONLY quality metric that counts.

Per the no-leakage discipline (rule 4), an agent/strategy is judged by CLV on
out-of-sample matches, never by raw P&L. CLV asks a single question: did the bet
get a BETTER price than the market's closing line? A bettor who consistently beats
the close has genuine predictive edge, even before any bet settles -- it is the
lowest-variance, hardest-to-overfit signal we have.

Definition, de-vigged on both ends (rule 5):

  For a back-bet on a side at entry decimal ``e``, with that side's de-vigged
  CLOSING probability ``p_close``:

      fair_close_odds = 1 / p_close
      clv = e / fair_close_odds - 1      # fractional edge vs the fair closing line

  clv > 0  => we backed at bigger odds than the fair closing price implied
              (we "beat the close"). Averaged over many bets, mean CLV > 0 with a
              CI clear of zero is the real evidence of edge.

We report mean CLV, the share of bets that beat the close, and a Wilson CI on that
share. Entry and close are read from the SAME pre-off series (see
backtest.paper_trade.entry_close_by_team), so CLV never mixes in an in-play price.
"""
from __future__ import annotations

import math
from pathlib import Path

import numpy as np
import pandas as pd

from ingest.cricsheet import DATA_DIR, LEAGUE, _table_suffix
from ingest.odds import devig_two_way


def _wilson(k: int, n: int, z: float = 1.96) -> tuple[float, float]:
    if n == 0:
        return (float("nan"), float("nan"))
    p = k / n
    d = 1 + z * z / n
    c = p + z * z / (2 * n)
    h = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n))
    return ((c - h) / d, (c + h) / d)


def clv_for_betlog(betlog: pd.DataFrame) -> pd.DataFrame:
    """Attach per-bet CLV to placed bets. Needs entry_odds + both closing odds.

    Uses the chosen side's entry price against that side's de-vigged closing
    probability. Rows without a valid two-way close are dropped from CLV (can't
    de-vig a one-sided close) and reported separately by :func:`summarize`.
    """
    placed = betlog[betlog["placed"]].copy()
    if placed.empty:
        placed["clv"] = pd.Series(dtype=float)
        placed["beat_close"] = pd.Series(dtype=bool)
        return placed

    clv_vals, beat = [], []
    for r in placed.itertuples(index=False):
        ca, cb = r.close_odds_a, r.close_odds_b
        if not (ca and cb and ca > 1 and cb > 1):
            clv_vals.append(np.nan); beat.append(False); continue
        p_close_a, p_close_b = devig_two_way(ca, cb)
        p_close = p_close_a if r.side == "a" else p_close_b
        if p_close <= 0:
            clv_vals.append(np.nan); beat.append(False); continue
        fair_close_odds = 1.0 / p_close
        c = r.entry_odds / fair_close_odds - 1.0
        clv_vals.append(c)
        beat.append(c > 0)
    placed = placed.copy()
    placed["clv"] = clv_vals
    placed["beat_close"] = beat
    return placed


def summarize(betlog: pd.DataFrame) -> dict:
    placed = clv_for_betlog(betlog)
    scored = placed[placed["clv"].notna()]
    n = len(scored)
    if n == 0:
        return {
            "bets_placed": int(betlog["placed"].sum()),
            "bets_with_clv": 0,
            "note": "no bets had a valid two-way closing line to score CLV against",
        }
    k = int(scored["beat_close"].sum())
    lo, hi = _wilson(k, n)
    return {
        "bets_placed": int(betlog["placed"].sum()),
        "bets_with_clv": n,
        "mean_clv": round(float(scored["clv"].mean()), 4),
        "median_clv": round(float(scored["clv"].median()), 4),
        "beat_close_rate": round(k / n, 3),
        "beat_close_wilson95": (round(lo, 3), round(hi, 3)),
        "clv_positive_ci_clears_zero": lo > 0.5,   # share-beat-close CI above 50%
    }


def main(league: str = LEAGUE) -> None:
    suf = _table_suffix(league)
    betlog_path = DATA_DIR / f"betlog{suf}.parquet"
    if not betlog_path.exists():
        raise SystemExit(
            f"{betlog_path} not found -- run `python -m backtest.paper_trade` "
            f"(league={league}) first to produce the bet log."
        )
    betlog = pd.read_parquet(betlog_path)
    s = summarize(betlog)
    print(f"CLV (league={league}) from {betlog_path}")
    for k, v in s.items():
        print(f"  {k:26}: {v}")
    if s.get("bets_with_clv", 0) == 0:
        print("\n  Once pre-off odds exist for scored matches, this is the number that")
        print("  decides whether the agent has real edge -- not the P&L.")


if __name__ == "__main__":
    main()
