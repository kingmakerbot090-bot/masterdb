"""
sim_smoke.py — CHEAP validation: does the sim's player-runs P(under) beat the market line?

Lightly leakage-guarded: rebuild ratings from data STRICTLY BEFORE the test window, then
on each covered bet in the window simulate the player (at his typical position, among
average teammates, vs an average attack, venue-adjusted) -> P(runs < line). Compare to the
log outcome and a constant baseline. This isolates whether the RATING+PITCH carry signal
the market hasn't already priced -- the same question the regression failed.

Simplifications (it's a smoke test): average teammates/attack (no real XI), current venue
factors, sims cached per (player, position, pitch bucket). If a pulse shows -> build the
full leakage-clean, real-XI harness. If flat -> player-runs is efficient (as the regression
found) and the sim's value, if any, is in deeper markets.

Run:  python sim_smoke.py
"""
from __future__ import annotations

import sys
from pathlib import Path

import numpy as np
import pandas as pd

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "edge_dashboard" / "backtest"))   # resolve_names
import build_ratings_1y as BR
import resolve_names as RN
from sim_markets import MarketEngine, p_under

try:
    from cricketlib.paths import PROCESSED
except Exception:
    PROCESSED = HERE.parent.parent / "data" / "processed"

TEST_START = "2026-04-01"          # test window: bets on/after this
ASOF_START = "2025-04-01"          # ratings use [ASOF_START, TEST_START) only -> no leak
ASOF_DIR = PROCESSED / "sim_ratings_asof"
N_SIM = 300          # smoke-test precision (~+-3% MC noise on P(under)); raise for the full harness
BREAK_EVEN = 0.525
_RNG = np.random.default_rng(0)


def cluster_ci(y, cid):
    d = pd.DataFrame({"y": y, "cid": cid})
    g = d.groupby("cid")["y"].agg(["sum", "count"])
    w, n = g["sum"].to_numpy(float), g["count"].to_numpy(float)
    if len(w) < 2:
        return float(np.mean(y)), np.nan, np.nan
    idx = _RNG.integers(0, len(w), size=(2000, len(w)))
    r = w[idx].sum(1) / n[idx].sum(1)
    return float(np.mean(y)), float(np.percentile(r, 2.5)), float(np.percentile(r, 97.5))


def brier(p, y):
    return float(np.mean((np.asarray(p) - np.asarray(y)) ** 2))


def main():
    if (ASOF_DIR / "batter_ratings.csv").exists():
        print(f"reusing as-of ratings in {ASOF_DIR}")
    else:
        print(f"building as-of ratings [{ASOF_START}, {TEST_START}) (no test-window data)...")
        BR.build(ASOF_START, TEST_START, ASOF_DIR)
    eng = MarketEngine(ratings_dir=ASOF_DIR)           # venue factors: current (smoke)
    rated = set(eng.bat.index.get_level_values(0))

    tt = pd.read_parquet(PROCESSED / "training_table.parquet")
    tt["date"] = pd.to_datetime(tt["date"])
    df = tt[tt["covered"] & (tt["date"] >= TEST_START) & tt["pos_med"].notna()].copy()
    df = df[df["cric_name"].isin(rated)]               # player must be rated as-of
    print(f"test bets (covered, rated as-of, >= {TEST_START}): {len(df)} "
          f"across {df['match'].nunique()} matches")
    if len(df) < 60:
        print("too few test bets for a signal read -- widen TEST_START.")
        return

    # simulate player-runs distribution, cached by (player, position, pitch bucket)
    cache = {}
    def dist_for(cric, pos, vfac):
        key = (cric, pos, round(vfac / 0.05) * 0.05)
        if key not in cache:
            xi = ["__AVG__"] * 11
            p = min(max(int(round(pos)), 1), 8)
            xi[p - 1] = cric
            m = eng.innings_markets(xi, ["__AVG__"] * 5, n=N_SIM, venue_factor=key[2])
            cache[key] = m["player_runs"][:, p - 1]
        return cache[key]

    rows = []
    for r in df.itertuples(index=False):
        vfac = eng.venue_factor(r.venue)
        d = dist_for(r.cric_name, r.pos_med, vfac)
        rows.append((p_under(d, r.line), int(r.lay_won),
                     f"{r.date.date()}|{r.match}", float(np.median(d)), r.line))
    R = pd.DataFrame(rows, columns=["sim_p", "y", "cid", "sim_med", "line"])
    print(f"distinct sims cached: {len(cache)}")

    base = R["y"].mean()                               # constant baseline P(under)
    print("\n===== SMOKE RESULT =====")
    print(f"test lay-win base rate: {base*100:.1f}%  (n={len(R)})")
    print(f"Brier  constant {brier(base, R['y']):.4f}  vs  sim {brier(R['sim_p'], R['y']):.4f}  "
          f"-> {'sim BETTER' if brier(R['sim_p'],R['y']) < brier(base,R['y']) else 'sim NOT better'}")
    print(f"corr(sim_p_under, lay_won): {np.corrcoef(R['sim_p'], R['y'])[0,1]:+.3f}")
    print(f"corr(sim_median - line, lay_won): "
          f"{np.corrcoef(R['sim_med'] - R['line'], R['y'])[0,1]:+.3f}")

    print(f"\nLAY RULE (sim_p_under >= tau), break-even {BREAK_EVEN*100:.1f}%, match-clustered CI:")
    for tau in (0.50, 0.55, 0.60, 0.65):
        sel = R[R["sim_p"] >= tau]
        if len(sel) < 25:
            print(f"  tau>={tau:.2f}: n={len(sel)} (too few)"); continue
        m, lo, hi = cluster_ci(sel["y"].to_numpy(), sel["cid"].to_numpy())
        v = "EDGE" if lo > BREAK_EVEN else ("no-edge" if hi < BREAK_EVEN else "unclear")
        print(f"  tau>={tau:.2f}: lay {len(sel):>4} @ win {m*100:5.1f}%  CI[{lo*100:4.1f},{hi*100:4.1f}]  {v}")
    print("\nread: sim BETTER Brier + a tau whose CI clears break-even = pulse -> build full harness.")
    print("      flat/worse = player-runs efficient (like the regression); redirect to deep markets.")


if __name__ == "__main__":
    main()
