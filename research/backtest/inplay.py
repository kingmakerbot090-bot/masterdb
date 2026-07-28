"""In-play strategy backtesting on Betfair MATCH_ODDS price paths.

The data reality (see the conversation that produced this): Cricsheet has no
per-ball timestamps, so we cannot align "ball N <-> odds at time T". What we DO
have is the fully-timestamped Betfair stream (LTP per ~minute, plus an in-play
flag) and the final result. So strategies here are expressed purely on the
*price path* and settled on the *match result*.

Two pieces:

1. ``build_inplay_ticks`` -> one tidy, off-anchored, de-vigged tick table for
   every covered match. The "off" is the first in-play quote; ``minutes`` is
   measured from it (a quantity knowable live, unlike a fraction-of-total-match
   which needs the end time and would be look-ahead).

2. A declarative :class:`Strategy` + :func:`backtest`. Each strategy is
   selection (which runner, from pre-off info) -> a pre-off filter -> an entry
   trigger on the in-play price -> a side (back/lay) -> a time window. The
   engine evaluates ticks causally and enters at the FIRST qualifying tick, so
   the decision can only use information available at that instant. Settlement
   uses the final result (legitimate). This makes the backtest leakage-safe by
   construction; ``tests/test_inplay.py`` proves entries don't move when the
   future is corrupted.

Caveats baked into the reporting, not hidden: fills are assumed at the traded
price (optional ``slippage`` to stress this), commission is charged on net
winnings, and sample sizes are small -- Wilson confidence intervals are shown.
"""
from __future__ import annotations

from dataclasses import dataclass, replace
from pathlib import Path

import numpy as np
import pandas as pd

from ingest.cricsheet import BALL_BY_BALL_PARQUET, DATA_DIR, MATCHES_PARQUET
from ingest.odds import normalize_team

ODDS_PARQUET = DATA_DIR / "odds.parquet"
TICKS_PARQUET = DATA_DIR / "inplay_ticks.parquet"

TICK_COLUMNS = [
    "match_id", "season", "date", "minutes", "inplay", "team", "odds", "prob",
    "preoff_odds", "drift_mult", "is_pre_fav", "is_bats_first", "won",
]


# --------------------------------------------------------------------------- #
# Tick table: off-anchored, de-vigged price path per match
# --------------------------------------------------------------------------- #

def build_inplay_ticks(
    odds_path: Path = ODDS_PARQUET,
    matches_path: Path = MATCHES_PARQUET,
    ball_by_ball_path: Path = BALL_BY_BALL_PARQUET,
) -> pd.DataFrame:
    """One row per (match, runner, quote-time) with everything a strategy needs.

    Columns: match_id, season, minutes (since off), inplay, team, odds (LTP),
    prob (de-vigged win prob at that tick), preoff_odds (last pre-off LTP for the
    runner), drift_mult (odds / preoff_odds), is_pre_fav, is_bats_first, won.
    """
    od = pd.read_parquet(odds_path)
    od = od[od["match_id"].notna()].copy()
    od["_t"] = pd.to_datetime(od["snapshot_time"], format="ISO8601", utc=True)

    matches = pd.read_parquet(matches_path)
    winner = {r.match_id: normalize_team(r.winner) for r in matches.itertuples()}
    season = dict(zip(matches["match_id"], matches["season"]))
    date = dict(zip(matches["match_id"], pd.to_datetime(matches["date"])))

    bbb = pd.read_parquet(ball_by_ball_path)
    bats_first = (
        bbb[bbb["innings"] == 1].groupby("match_id")["innings_team"].first()
        .map(normalize_team).to_dict()
    )

    frames = []
    for mid, g in od.groupby("match_id"):
        teams = sorted(t for t in g["team"].dropna().unique())
        if len(teams) != 2:
            continue
        # wide LTP matrix, last value per (time, team), carried forward
        w = (
            g.pivot_table(index="_t", columns="team", values="decimal_odds", aggfunc="last")
            .sort_index()
            .ffill()
        )
        inplay = (
            g.groupby("_t")["inplay"].max().astype(bool)
            .reindex(w.index).ffill().fillna(False)
        )
        off_idx = inplay[inplay].index
        if len(off_idx) == 0:
            continue  # no in-play data
        off = off_idx[0]
        pre = w[w.index < off]
        if pre.empty:
            continue  # no pre-off reference price
        preoff = pre.iloc[-1].to_dict()  # last pre-off LTP per team
        if any(pd.isna(preoff.get(t)) for t in teams):
            continue
        fav_team = min(teams, key=lambda t: preoff[t])

        inv = 1.0 / w
        prob = inv.div(inv.sum(axis=1), axis=0)  # de-vigged win prob per team
        minutes = (w.index - off).total_seconds() / 60.0

        odds_long = w.reset_index().melt(id_vars="_t", var_name="team", value_name="odds")
        prob_long = prob.reset_index().melt(id_vars="_t", var_name="team", value_name="prob")
        m = odds_long.merge(prob_long, on=["_t", "team"]).dropna(subset=["odds"])
        m["minutes"] = m["_t"].map(dict(zip(w.index, minutes)))
        m["inplay"] = m["_t"].map(inplay.to_dict())
        m["match_id"] = mid
        m["season"] = season.get(mid)
        m["date"] = date.get(mid)
        m["preoff_odds"] = m["team"].map(preoff)
        m["drift_mult"] = m["odds"] / m["preoff_odds"]
        m["is_pre_fav"] = m["team"] == fav_team
        m["is_bats_first"] = m["team"] == bats_first.get(mid)
        m["won"] = m["team"] == winner.get(mid)
        frames.append(m[TICK_COLUMNS])

    if not frames:
        return pd.DataFrame(columns=TICK_COLUMNS)
    out = pd.concat(frames, ignore_index=True)
    # Drop matches with an unknown result -- can't settle a bet on them.
    return out[out["won"].notna()].reset_index(drop=True)


def load_inplay_ticks(rebuild: bool = False, **kwargs) -> pd.DataFrame:
    """Cached tick table (build once, reuse). Pass rebuild=True to refresh."""
    if TICKS_PARQUET.exists() and not rebuild:
        return pd.read_parquet(TICKS_PARQUET)
    ticks = build_inplay_ticks(**kwargs)
    TICKS_PARQUET.parent.mkdir(parents=True, exist_ok=True)
    ticks.to_parquet(TICKS_PARQUET, index=False)
    return ticks


# --------------------------------------------------------------------------- #
# Strategy specification + causal backtest
# --------------------------------------------------------------------------- #

SELECTORS = {"pre_fav", "pre_dog", "bats_first", "bowls_first"}
METRICS = {"odds", "drift_mult", "prob"}


@dataclass(frozen=True)
class Strategy:
    """A declarative in-play strategy.

    select       : which runner (from pre-off info) -- 'pre_fav' (shortest pre-off
                   price), 'pre_dog', 'bats_first', 'bowls_first'.
    side         : 'back' or 'lay' the selected runner.
    metric/op/value : entry trigger on the selected runner's in-play state, e.g.
                   metric='odds', op='ge', value=2.30  -> enter when its odds
                   first reach >= 2.30. metric 'drift_mult' = odds/preoff_odds.
    preoff_min/max : require the runner's pre-off price within [min, max]
                   (e.g. fav must open <= 1.8).
    min/max_minutes : entry window in minutes since the off (innings 1 ~ 0..90).
    """
    name: str
    select: str
    side: str
    metric: str
    op: str
    value: float
    preoff_min: float = 0.0
    preoff_max: float = float("inf")
    min_minutes: float = 0.0
    max_minutes: float = 90.0
    # Optional early exit (cash-out / green-up): close the position at the first
    # post-entry tick of the same runner meeting this trigger, instead of holding
    # to settlement. Leave as None to always settle on the result.
    exit_metric: str | None = None
    exit_op: str | None = None
    exit_value: float | None = None

    def __post_init__(self):
        assert self.select in SELECTORS, self.select
        assert self.side in ("back", "lay"), self.side
        assert self.metric in METRICS, self.metric
        assert self.op in ("ge", "le"), self.op
        if self.exit_metric is not None:
            assert self.exit_metric in METRICS, self.exit_metric
            assert self.exit_op in ("ge", "le"), self.exit_op
            assert self.exit_value is not None

    @property
    def has_exit(self) -> bool:
        return self.exit_metric is not None


def _selection_mask(ticks: pd.DataFrame, select: str) -> pd.Series:
    if select == "pre_fav":
        return ticks["is_pre_fav"]
    if select == "pre_dog":
        return ~ticks["is_pre_fav"]
    if select == "bats_first":
        return ticks["is_bats_first"]
    return ~ticks["is_bats_first"]  # bowls_first


_BETLOG_COLUMNS = ["match_id", "season", "date", "team", "side", "entry_odds",
                   "entry_minutes", "exited", "exit_odds", "won", "bet_won", "pnl"]


def _settle_pnl(side, fill, won, commission):
    """P&L of a bet held to the result (stake = 1 unit of backer's stake)."""
    if side == "back":
        return (fill - 1.0) * (1.0 - commission) if won else -1.0
    return 1.0 * (1.0 - commission) if not won else -(fill - 1.0)  # lay


def _greenup_pnl(side, entry_fill, exit_fill, commission):
    """Locked P&L from closing a position early (hedged across both outcomes)."""
    if side == "back":  # opened back at entry, close by laying at exit
        raw = (entry_fill - exit_fill) / exit_fill
    else:               # opened lay at entry, close by backing at exit
        raw = (exit_fill - entry_fill) / exit_fill
    return raw * (1.0 - commission) if raw > 0 else raw


def backtest(
    strategy: Strategy,
    ticks: pd.DataFrame,
    commission: float = 0.05,
    slippage: float = 0.0,
) -> pd.DataFrame:
    """Run one strategy -> a bet log (one row per match that triggered).

    Entry is the FIRST tick (lowest ``minutes``) for the selected runner that
    satisfies the pre-off filter, the time window and the trigger. Only data at
    or before that tick is used to decide. If the strategy defines an exit, the
    position is closed (hedged) at the first later tick of the same runner that
    meets the exit trigger; otherwise it settles on the result.
    """
    sel = ticks[_selection_mask(ticks, strategy.select) & ticks["inplay"]]
    cand = sel[
        (sel["preoff_odds"] >= strategy.preoff_min)
        & (sel["preoff_odds"] <= strategy.preoff_max)
        & (sel["minutes"] >= strategy.min_minutes)
        & (sel["minutes"] <= strategy.max_minutes)
    ]
    metric = cand[strategy.metric]
    trig = metric >= strategy.value if strategy.op == "ge" else metric <= strategy.value
    cand = cand[trig]
    if cand.empty:
        return pd.DataFrame(columns=_BETLOG_COLUMNS)

    entry = cand.sort_values("minutes").groupby("match_id", as_index=False).first()

    # Pre-group the selected runner's full in-play path for exit lookups.
    sel_by_match = {mid: g.sort_values("minutes") for mid, g in sel.groupby("match_id")} \
        if strategy.has_exit else {}

    out = []
    for r in entry.itertuples(index=False):
        entry_fill = r.odds * (1.0 + slippage) if strategy.side == "lay" else r.odds * (1.0 - slippage)
        exited, exit_odds, pnl = False, np.nan, None

        if strategy.has_exit:
            post = sel_by_match[r.match_id]
            post = post[post["minutes"] > r.minutes]
            em = post[strategy.exit_metric]
            etrig = em >= strategy.exit_value if strategy.exit_op == "ge" else em <= strategy.exit_value
            hit = post[etrig]
            if not hit.empty:
                x = hit.iloc[0]
                # exit takes the opposite side: worse fill is lower for a back
                # close (we lay) ... we close opposite, so slippage flips.
                exit_fill = x["odds"] * (1.0 - slippage) if strategy.side == "lay" else x["odds"] * (1.0 + slippage)
                pnl = _greenup_pnl(strategy.side, entry_fill, exit_fill, commission)
                exited, exit_odds = True, round(float(x["odds"]), 3)

        won = bool(r.won)
        if pnl is None:  # held to settlement
            pnl = _settle_pnl(strategy.side, entry_fill, won, commission)
        bet_won = pnl > 0
        out.append({
            "match_id": r.match_id, "season": r.season, "date": r.date,
            "team": r.team, "side": strategy.side,
            "entry_odds": round(float(entry_fill), 3), "entry_minutes": round(float(r.minutes), 1),
            "exited": exited, "exit_odds": exit_odds,
            "won": won, "bet_won": bool(bet_won), "pnl": round(float(pnl), 4),
        })
    return pd.DataFrame(out, columns=_BETLOG_COLUMNS)


# --------------------------------------------------------------------------- #
# Evaluation
# --------------------------------------------------------------------------- #

def _wilson(k: int, n: int, z: float = 1.96) -> tuple[float, float]:
    if n == 0:
        return (float("nan"), float("nan"))
    p = k / n
    d = 1 + z * z / n
    c = (p + z * z / (2 * n)) / d
    h = z * np.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / d
    return (100 * (c - h), 100 * (c + h))


@dataclass
class StrategyResult:
    name: str
    n_bets: int
    win_rate: float            # fraction of bets that won (for this side)
    win_ci: tuple[float, float]
    pnl_total: float
    pnl_per_bet: float         # = ROI per unit staked
    avg_entry_odds: float
    breakeven_win_rate: float  # win rate needed to break even at avg odds

    def as_row(self) -> dict:
        lo, hi = self.win_ci
        return {
            "strategy": self.name,
            "bets": self.n_bets,
            "win%": round(self.win_rate * 100, 1),
            "ci_lo": round(lo, 1),
            "ci_hi": round(hi, 1),
            "pnl_u": round(self.pnl_total, 2),
            "pnl/bet": round(self.pnl_per_bet, 3),
            "avg_odds": round(self.avg_entry_odds, 2),
            "breakeven%": round(self.breakeven_win_rate * 100, 1),
        }


def evaluate(name: str, betlog: pd.DataFrame) -> StrategyResult:
    n = len(betlog)
    if n == 0:
        return StrategyResult(name, 0, float("nan"), (float("nan"), float("nan")),
                              0.0, float("nan"), float("nan"), float("nan"))
    wins = int(betlog["bet_won"].sum())
    avg_odds = float(betlog["entry_odds"].mean())
    return StrategyResult(
        name=name,
        n_bets=n,
        win_rate=wins / n,
        win_ci=_wilson(wins, n),
        pnl_total=float(betlog["pnl"].sum()),
        pnl_per_bet=float(betlog["pnl"].mean()),
        avg_entry_odds=avg_odds,
        breakeven_win_rate=1.0 - 1.0 / avg_odds,
    )


def run_strategies(
    strategies, ticks: pd.DataFrame, commission: float = 0.05, slippage: float = 0.0
) -> pd.DataFrame:
    """Backtest a list of strategies and return a ranked summary table."""
    rows = []
    for s in strategies:
        log = backtest(s, ticks, commission=commission, slippage=slippage)
        row = evaluate(s.name, log).as_row()
        row["max_dd"] = round(max_drawdown(log), 2)
        rows.append(row)
    return pd.DataFrame(rows).sort_values("pnl/bet", ascending=False, na_position="last").reset_index(drop=True)


# --------------------------------------------------------------------------- #
# Risk, stability, robustness, persistence
# --------------------------------------------------------------------------- #

def equity_curve(betlog: pd.DataFrame) -> pd.DataFrame:
    """Cumulative P&L in chronological order (one row per bet)."""
    if betlog.empty:
        return pd.DataFrame(columns=["date", "match_id", "pnl", "cum_pnl"])
    s = betlog.sort_values(["date", "match_id"]).reset_index(drop=True)
    s["cum_pnl"] = s["pnl"].cumsum()
    return s[["date", "match_id", "pnl", "cum_pnl"]]


def max_drawdown(betlog: pd.DataFrame) -> float:
    """Largest peak-to-trough drop of the (chronological) equity curve, in units."""
    curve = equity_curve(betlog)["cum_pnl"]
    if curve.empty:
        return 0.0
    running_peak = curve.cummax()
    return float((curve - running_peak).min())  # <= 0


def by_segment(betlog: pd.DataFrame, key: str = "season") -> pd.DataFrame:
    """Per-segment (default per-season) performance -- stability over time."""
    if betlog.empty:
        return pd.DataFrame()
    rows = []
    for seg, g in betlog.groupby(key):
        row = evaluate(str(seg), g).as_row()
        row[key] = seg
        rows.append(row)
    cols = [key] + [c for c in rows[0] if c != key]
    return pd.DataFrame(rows)[cols].sort_values(key).reset_index(drop=True)


def sweep(
    base: Strategy, grid: dict, ticks: pd.DataFrame,
    commission: float = 0.05, slippage: float = 0.0,
) -> pd.DataFrame:
    """Backtest ``base`` over a grid of field overrides -> ranked table.

    e.g. sweep(base, {"value": [2.1, 2.3, 2.5], "max_minutes": [60, 90]}, ticks)
    runs the cartesian product and reports each, so you can see how robust a
    result is to its thresholds rather than trusting one lucky cut.
    """
    import itertools

    keys = list(grid)
    rows = []
    for combo in itertools.product(*(grid[k] for k in keys)):
        params = dict(zip(keys, combo))
        strat = replace(base, **params)
        res = evaluate(strat.name, backtest(strat, ticks, commission=commission, slippage=slippage))
        row = {**params, **res.as_row()}
        row.pop("strategy", None)
        rows.append(row)
    return pd.DataFrame(rows).sort_values("pnl/bet", ascending=False, na_position="last").reset_index(drop=True)


def save_betlog(betlog: pd.DataFrame, path) -> None:
    """Persist a bet log for audit (.parquet or .csv by extension)."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.suffix == ".csv":
        betlog.to_csv(path, index=False)
    else:
        betlog.to_parquet(path, index=False)


# --------------------------------------------------------------------------- #
# A starter library of strategies (the "such strategies" family)
# --------------------------------------------------------------------------- #

STRATEGIES = [
    # The originating idea: fade an opening favourite that drifts in innings 1.
    Strategy("lay_drifting_fav_2.30", "pre_fav", "lay", "odds", "ge", 2.30,
             preoff_max=1.8, max_minutes=90),
    Strategy("lay_drifting_fav_2.50", "pre_fav", "lay", "odds", "ge", 2.50,
             preoff_max=1.8, max_minutes=90),
    Strategy("lay_fav_drift_1.4x", "pre_fav", "lay", "drift_mult", "ge", 1.4,
             preoff_max=1.9, max_minutes=90),
    # Contrarian control: backing the drifting favourite (expected to be bad).
    Strategy("back_drifting_fav_2.30", "pre_fav", "back", "odds", "ge", 2.30,
             preoff_max=1.8, max_minutes=90),
    # Back the favourite when it shortens further (momentum with the price).
    Strategy("back_fav_shorten_1.5", "pre_fav", "back", "odds", "le", 1.5,
             preoff_max=1.8, max_minutes=90),
    # Lay the team batting first if it drifts (first-innings collapse).
    Strategy("lay_batsfirst_drift_2.5", "bats_first", "lay", "odds", "ge", 2.5,
             max_minutes=90),
    # Back the chasing (bowls-first) team if it shortens hard early in the chase.
    Strategy("back_chaser_shorten_1.6", "bowls_first", "back", "odds", "le", 1.6,
             min_minutes=90, max_minutes=200),
    # Lay any short favourite that drifts to a coin-flip (1.95).
    Strategy("lay_fav_to_evens", "pre_fav", "lay", "odds", "ge", 1.95,
             preoff_max=1.7, max_minutes=90),
    # Same lay-drift entry but GREEN UP at 4.0 instead of holding (exit demo).
    Strategy("lay_drift_greenup_4.0", "pre_fav", "lay", "odds", "ge", 2.30,
             preoff_max=1.8, max_minutes=90,
             exit_metric="odds", exit_op="ge", exit_value=4.0),
]


def main(rebuild: bool = False, commission: float = 0.05, slippage: float = 0.0) -> None:
    ticks = load_inplay_ticks(rebuild=rebuild)
    n_matches = ticks["match_id"].nunique()
    print(f"In-play ticks: {len(ticks):,} rows across {n_matches} matches "
          f"(commission={commission:.0%}, slippage={slippage:.1%})\n")
    summary = run_strategies(STRATEGIES, ticks, commission=commission, slippage=slippage)
    print(summary.to_string(index=False))

    # Drill into the best strategy: per-season stability + drawdown + saved log.
    best_name = summary.iloc[0]["strategy"]
    best = next(s for s in STRATEGIES if s.name == best_name)
    log = backtest(best, ticks, commission=commission, slippage=slippage)
    print(f"\nBest by pnl/bet: {best_name}  (max drawdown {max_drawdown(log):.2f}u)")
    print("Per-season:")
    print(by_segment(log, "season")[["season", "bets", "win%", "pnl_u", "pnl/bet"]].to_string(index=False))
    out = DATA_DIR / f"betlog_{best_name}.parquet"
    save_betlog(log, out)
    print(f"Bet log saved -> {out}")

    print("\nNotes: win% is per-side (lay wins when the team loses). pnl/bet is ROI")
    print("per unit staked, after commission. Fills assumed at the traded price")
    print("(raise --slippage to stress); small samples -> wide CIs. Not advice.")


if __name__ == "__main__":
    import argparse

    ap = argparse.ArgumentParser()
    ap.add_argument("--rebuild", action="store_true", help="rebuild the tick cache")
    ap.add_argument("--commission", type=float, default=0.05)
    ap.add_argument("--slippage", type=float, default=0.0)
    args = ap.parse_args()
    main(rebuild=args.rebuild, commission=args.commission, slippage=args.slippage)
