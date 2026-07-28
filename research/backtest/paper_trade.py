"""Step 3: paper-trade the fixed agent over walk-forward predictions + market odds.

Ties the three leakage-safe pieces together into a bet log:

  * fair prob      <- fair_odds.prematch_model.walk_forward  (out-of-sample by
                      construction: season n predicted from seasons < n only).
  * entry price    <- market odds AT bet time (the earliest available quote).
  * close price    <- last pre-off quote, kept for CLV (Step 4), NOT used to decide.

For each out-of-sample match that has BOTH a prediction and a two-way market price,
the agent (agents.fixed_agent) decides a flat back-bet on a >=5% de-vigged edge. We
log every decision -- placed or not -- so the bet rate and P&L are auditable. P&L is
recorded but, per the no-leakage discipline (rule 4), it is NOT the quality metric:
fitness is out-of-sample CLV, computed in backtest.clv from this same log.

Leakage stance, stated explicitly:
  * The prediction was trained only on earlier seasons (walk_forward).
  * The entry price is the earliest market quote we have; the agent sees only it
    and the fair prob.
  * The result (`y`) enters ONLY at settlement, after the decision is fixed.
  * The closing price is carried for CLV but never shown to the agent.

Odds source is pluggable: pass a tidy odds frame (livefeed OR betfair OR the odds.py
fixture) with columns [match_id, team, decimal_odds, snapshot_time, inplay]. Entry =
earliest PRE-OFF quote per team; close = latest pre-off quote per team. When a source
has only in-play quotes (the live-capture case today), there is no pre-off price and
that match is skipped -- surfaced in the summary, never silently bet on bad data.
"""
from __future__ import annotations

from dataclasses import asdict
from pathlib import Path

import numpy as np
import pandas as pd

from agents.fixed_agent import DEFAULT_EDGE, DEFAULT_STAKE, decide, settle
from ingest.cricsheet import DATA_DIR, LEAGUE, _table_suffix

BETLOG_COLUMNS = [
    "match_id", "date", "season", "team_a", "team_b", "y",
    "fair_prob_a", "entry_odds_a", "entry_odds_b",
    "close_odds_a", "close_odds_b",
    "side", "team", "stake", "edge", "entry_odds", "placed", "pnl",
]


def _preoff(odds: pd.DataFrame) -> pd.DataFrame:
    """Pre-off quotes only -- in-play prices are not valid entry/closing lines."""
    if "inplay" in odds.columns:
        return odds[~odds["inplay"].astype(bool)].copy()
    return odds.copy()


def entry_close_by_team(odds: pd.DataFrame) -> pd.DataFrame:
    """Per (match_id, team): earliest pre-off price (entry) + latest (close).

    Both read from the SAME pre-off series so neither is contaminated by in-play
    movement. Returns a tidy long frame [match_id, team, entry_odds, close_odds].
    """
    pre = _preoff(odds)
    if pre.empty:
        return pd.DataFrame(columns=["match_id", "team", "entry_odds", "close_odds"])
    pre = pre[pre["match_id"].notna()].copy()
    pre["_t"] = pd.to_datetime(pre["snapshot_time"], format="ISO8601", utc=True)
    pre = pre.sort_values("_t")
    g = pre.groupby(["match_id", "team"])
    return pd.DataFrame({
        "entry_odds": g["decimal_odds"].first(),
        "close_odds": g["decimal_odds"].last(),
    }).reset_index()


def _wide_prices(ec: pd.DataFrame, team_a: str, team_b: str, match_id) -> dict:
    """Pull entry/close for the two named sides of one match (aligned by team name,
    NOT by an a/b label -- the odds source may order teams differently)."""
    sub = ec[ec["match_id"] == match_id]
    ra = sub[sub["team"] == team_a]
    rb = sub[sub["team"] == team_b]
    if ra.empty or rb.empty:
        return {}
    return {
        "entry_odds_a": float(ra["entry_odds"].iloc[0]),
        "entry_odds_b": float(rb["entry_odds"].iloc[0]),
        "close_odds_a": float(ra["close_odds"].iloc[0]),
        "close_odds_b": float(rb["close_odds"].iloc[0]),
    }


def run(
    preds: pd.DataFrame,
    odds: pd.DataFrame,
    edge_threshold: float = DEFAULT_EDGE,
    stake: float = DEFAULT_STAKE,
) -> pd.DataFrame:
    """Bet log over every out-of-sample match that has a two-way pre-off market.

    ``preds`` is walk_forward output (must contain match_id, team_a, team_b, y,
    p_team_a). ``odds`` is a tidy odds frame from any source. Team names are joined
    on the normalized spelling both sides already use (Cricsheet canonical).
    """
    ec = entry_close_by_team(odds)
    rows = []
    for r in preds.itertuples(index=False):
        prices = _wide_prices(ec, r.team_a, r.team_b, r.match_id)
        if not prices:
            continue                        # no two-way pre-off market -> can't bet
        d = decide(
            fair_prob_a=float(r.p_team_a),
            entry_odds_a=prices["entry_odds_a"],
            entry_odds_b=prices["entry_odds_b"],
            team_a=r.team_a, team_b=r.team_b,
            edge_threshold=edge_threshold, stake=stake,
        )
        pnl = settle(d, team_a_won=bool(r.y))
        rows.append({
            "match_id": r.match_id,
            "date": getattr(r, "date", None),
            "season": getattr(r, "season", None),
            "team_a": r.team_a, "team_b": r.team_b, "y": int(r.y),
            "fair_prob_a": float(r.p_team_a),
            "entry_odds_a": prices["entry_odds_a"],
            "entry_odds_b": prices["entry_odds_b"],
            "close_odds_a": prices["close_odds_a"],
            "close_odds_b": prices["close_odds_b"],
            "side": d.side, "team": d.team, "stake": d.stake,
            "edge": round(d.edge, 4), "entry_odds": d.entry_odds,
            "placed": d.placed, "pnl": round(pnl, 4),
        })
    return pd.DataFrame(rows, columns=BETLOG_COLUMNS)


def summarize(betlog: pd.DataFrame) -> dict:
    """Headline numbers. P&L is reported for audit, NOT as the fitness metric."""
    placed = betlog[betlog["placed"]]
    n_bets = len(placed)
    wins = int((placed["pnl"] > 0).sum()) if n_bets else 0
    return {
        "matches_considered": len(betlog),
        "bets_placed": n_bets,
        "bet_rate": round(n_bets / len(betlog), 3) if len(betlog) else 0.0,
        "wins": wins,
        "win_rate": round(wins / n_bets, 3) if n_bets else None,
        "total_pnl_units": round(float(placed["pnl"].sum()), 3) if n_bets else 0.0,
        "pnl_per_bet": round(float(placed["pnl"].mean()), 4) if n_bets else None,
        "avg_edge": round(float(placed["edge"].mean()), 4) if n_bets else None,
    }


def load_default_odds(league: str = LEAGUE) -> pd.DataFrame:
    """Best-available tidy odds for a league: prefer real Betfair, else livefeed."""
    suf = _table_suffix(league)
    for name in (f"odds{suf}.parquet", f"odds_livefeed{suf}.parquet",
                 "odds.parquet", "odds_livefeed.parquet"):
        p = DATA_DIR / name
        if p.exists():
            return pd.read_parquet(p)
    return pd.DataFrame(columns=["match_id", "team", "decimal_odds", "snapshot_time", "inplay"])


def main(league: str = LEAGUE) -> None:
    from fair_odds import prematch_model as pm

    suf = _table_suffix(league)
    matches_path = DATA_DIR / f"matches{suf}.parquet"
    bbb_path = DATA_DIR / f"ball_by_ball{suf}.parquet"
    if not matches_path.exists():
        raise SystemExit(f"Run `python -m ingest.cricsheet --league {league}` first.")

    m = pm.load_decided_matches(matches_path=matches_path, ball_by_ball_path=bbb_path)
    feat = pm.build_feature_table(m)
    preds = pm.walk_forward(feat)                 # OUT-OF-SAMPLE by construction
    odds = load_default_odds(league)

    betlog = run(preds, odds)
    out = DATA_DIR / f"betlog{suf}.parquet"
    betlog.to_parquet(out, index=False)
    s = summarize(betlog)

    print(f"Paper-trade (league={league}) -> {out}")
    print(f"  out-of-sample predictions : {len(preds)}")
    print(f"  matches with a market      : {s['matches_considered']}")
    if s["matches_considered"] == 0:
        print("  NO matches had a two-way PRE-OFF market price.")
        print("  This is expected until real pre-match odds are joined: the live")
        print("  capture is in-play only, and Betfair historical files are not loaded.")
        print("  The agent + harness are proven on the fixture (tests/); they run the")
        print("  moment pre-off odds exist for these matches.")
        return
    for k, v in s.items():
        print(f"  {k:22}: {v}")
    print("\n  NOTE: P&L is audit-only. Fitness is out-of-sample CLV -> backtest.clv.")


if __name__ == "__main__":
    main()
