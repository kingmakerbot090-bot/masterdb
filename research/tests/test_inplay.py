"""Tests for the in-play strategy backtester.

Covers the tick-table builder (off anchoring, de-vig, pre-off reference), the
P&L math for back/lay, selection rules, and -- most importantly -- that an entry
decision is *causal*: corrupting ticks after the entry never changes which bet
is placed or at what price (leakage guard, per .claude/skills/no-leakage-
discipline).
"""
from __future__ import annotations

import numpy as np
import pandas as pd
import pytest

from backtest import inplay
from backtest.inplay import Strategy, backtest, build_inplay_ticks, evaluate


# --------------------------------------------------------------------------- #
# A tiny, hand-built tick table with known outcomes
# --------------------------------------------------------------------------- #

def _ticks_row(mid, team, minutes, odds, preoff, is_fav, won, bats_first=False, date="2023-04-01"):
    return {
        "match_id": mid, "season": "2023", "date": pd.Timestamp(date), "minutes": minutes,
        "inplay": True, "team": team, "odds": odds, "prob": 1.0 / odds, "preoff_odds": preoff,
        "drift_mult": odds / preoff, "is_pre_fav": is_fav,
        "is_bats_first": bats_first, "won": won,
    }


@pytest.fixture
def ticks():
    rows = []
    # M1: favourite A (preoff 1.6) drifts 1.7 -> 2.4 -> 3.0, and LOSES.
    for mn, od in [(10, 1.7), (20, 2.4), (30, 3.0)]:
        rows.append(_ticks_row("M1", "A", mn, od, 1.6, True, False, bats_first=True, date="2023-04-01"))
        rows.append(_ticks_row("M1", "B", mn, 1 / (1 - 1 / od), 2.6, False, True, date="2023-04-01"))
    # M2: favourite C (preoff 1.7) drifts to 2.4 at min 15, and WINS.
    for mn, od in [(8, 1.8), (15, 2.4), (40, 2.0)]:
        rows.append(_ticks_row("M2", "C", mn, od, 1.7, True, True, date="2023-04-02"))
        rows.append(_ticks_row("M2", "D", mn, 1 / (1 - 1 / od), 2.5, False, False, bats_first=True, date="2023-04-02"))
    return pd.DataFrame(rows)


# --------------------------------------------------------------------------- #
# Entry selection + P&L math
# --------------------------------------------------------------------------- #

def test_lay_enters_at_first_crossing_and_settles(ticks):
    s = Strategy("lay_fav", "pre_fav", "lay", "odds", "ge", 2.30, preoff_max=1.8, max_minutes=90)
    log = backtest(s, ticks, commission=0.05, slippage=0.0).set_index("match_id")
    # M1: first odds>=2.30 is at minute 20 (2.4); fav lost -> lay wins +0.95
    assert log.loc["M1", "entry_minutes"] == 20
    assert log.loc["M1", "entry_odds"] == pytest.approx(2.4)
    assert bool(log.loc["M1", "bet_won"]) is True
    assert log.loc["M1", "pnl"] == pytest.approx(0.95)
    # M2: enters at minute 15 (2.4); fav WON -> lay loses -(2.4-1) = -1.4
    assert log.loc["M2", "entry_minutes"] == 15
    assert bool(log.loc["M2", "bet_won"]) is False
    assert log.loc["M2", "pnl"] == pytest.approx(-1.4)


def test_back_pnl_math(ticks):
    s = Strategy("back_fav", "pre_fav", "back", "odds", "ge", 2.30, preoff_max=1.8, max_minutes=90)
    log = backtest(s, ticks, commission=0.05).set_index("match_id")
    # back the drifting fav: M1 fav lost -> back loses -1 ; M2 fav won at 2.4 -> +1.4*0.95
    assert log.loc["M1", "pnl"] == pytest.approx(-1.0)
    assert log.loc["M2", "pnl"] == pytest.approx((2.4 - 1) * 0.95)


def test_selection_pre_dog_picks_other_runner(ticks):
    s = Strategy("dog", "pre_dog", "lay", "odds", "le", 99, max_minutes=90)  # always triggers
    log = backtest(s, ticks)
    assert set(log["team"]) == {"B", "D"}


def test_preoff_and_window_filters(ticks):
    # preoff_max excludes everything when set below the favourites' pre-off odds
    s = Strategy("none", "pre_fav", "lay", "odds", "ge", 1.0, preoff_max=1.0)
    assert backtest(s, ticks).empty
    # narrow time window can exclude the crossing
    s2 = Strategy("early", "pre_fav", "lay", "odds", "ge", 2.30, preoff_max=1.8, max_minutes=12)
    assert backtest(s2, ticks).empty  # crossings are at minutes 15/20


def test_slippage_worsens_lay_fill(ticks):
    s = Strategy("lay", "pre_fav", "lay", "odds", "ge", 2.30, preoff_max=1.8, max_minutes=90)
    base = backtest(s, ticks).set_index("match_id")
    slip = backtest(s, ticks, slippage=0.1).set_index("match_id")
    # lay fill rises with slippage (more liability) -> bigger loss on M2
    assert slip.loc["M2", "entry_odds"] > base.loc["M2", "entry_odds"]
    assert slip.loc["M2", "pnl"] < base.loc["M2", "pnl"]


# --------------------------------------------------------------------------- #
# Leakage: the entry must not depend on anything after the entry tick
# --------------------------------------------------------------------------- #

def test_entry_is_causal_under_future_corruption(ticks):
    s = Strategy("lay", "pre_fav", "lay", "odds", "ge", 2.30, preoff_max=1.8, max_minutes=90)
    clean = backtest(s, ticks).set_index("match_id")[["entry_minutes", "entry_odds"]]

    corrupt = ticks.copy()
    # Garble every tick strictly AFTER each match's entry minute (M1=20, M2=15).
    entry_min = {"M1": 20, "M2": 15}
    mask = corrupt.apply(lambda r: r["minutes"] > entry_min[r["match_id"]], axis=1)
    corrupt.loc[mask, "odds"] = 99.0
    corrupt.loc[mask, "drift_mult"] = 99.0
    dirty = backtest(s, corrupt).set_index("match_id")[["entry_minutes", "entry_odds"]]

    pd.testing.assert_frame_equal(clean, dirty)


def test_result_flips_only_settlement_not_entry(ticks):
    """Changing the final result must change P&L sign but not the entry."""
    s = Strategy("lay", "pre_fav", "lay", "odds", "ge", 2.30, preoff_max=1.8, max_minutes=90)
    base = backtest(s, ticks).set_index("match_id")
    flipped = ticks.copy()
    flipped.loc[flipped["match_id"] == "M2", "won"] = ~flipped.loc[flipped["match_id"] == "M2", "won"]
    after = backtest(s, flipped).set_index("match_id")
    assert after.loc["M2", "entry_odds"] == base.loc["M2", "entry_odds"]      # entry unchanged
    assert bool(after.loc["M2", "bet_won"]) != bool(base.loc["M2", "bet_won"])  # settlement flipped


# --------------------------------------------------------------------------- #
# Builder + real-data integration (skip if data not built)
# --------------------------------------------------------------------------- #

def test_builder_on_synthetic_odds(tmp_path):
    """build_inplay_ticks: off anchoring, de-vig, pre-off reference price."""
    # Two pre-off quotes then two in-play quotes for a 2-runner market.
    od = pd.DataFrame([
        # snapshot_time, match_id, team, decimal_odds, inplay, commence_time, event_id
        ["2023-04-01T09:00:00+00:00", "X", "A", 1.60, False],
        ["2023-04-01T09:00:00+00:00", "X", "B", 2.50, False],
        ["2023-04-01T09:30:00+00:00", "X", "A", 1.70, False],   # last pre-off A
        ["2023-04-01T09:30:00+00:00", "X", "B", 2.30, False],   # last pre-off B
        ["2023-04-01T10:00:00+00:00", "X", "A", 2.00, True],    # OFF (t0)
        ["2023-04-01T10:00:00+00:00", "X", "B", 2.00, True],
        ["2023-04-01T10:30:00+00:00", "X", "A", 3.00, True],    # +30 min
        ["2023-04-01T10:30:00+00:00", "X", "B", 1.50, True],
    ], columns=["snapshot_time", "match_id", "team", "decimal_odds", "inplay"])
    od["event_id"] = "1.1"
    od["commence_time"] = "2023-04-01T10:00:00.000Z"
    odp = tmp_path / "odds.parquet"
    od.to_parquet(odp, index=False)

    matches = pd.DataFrame([{"match_id": "X", "season": "2023", "date": "2023-04-01", "winner": "B"}])
    mp = tmp_path / "matches.parquet"
    matches.to_parquet(mp, index=False)

    bbb = pd.DataFrame([{"match_id": "X", "innings": 1, "innings_team": "A"}])
    bp = tmp_path / "bbb.parquet"
    bbb.to_parquet(bp, index=False)

    ticks = build_inplay_ticks(odp, mp, bp)
    a_off = ticks[(ticks.team == "A") & (ticks.minutes == 0)].iloc[0]
    assert a_off["inplay"]
    assert a_off["preoff_odds"] == pytest.approx(1.70)      # last pre-off A
    assert a_off["is_pre_fav"]                               # A shorter pre-off
    assert a_off["is_bats_first"]                            # A batted first
    assert a_off["prob"] == pytest.approx(0.5)              # 2.0/2.0 -> de-vig 0.5
    assert not a_off["won"]                                  # B won
    # off anchoring: the +30 min in-play row is at minutes == 30
    assert ticks["minutes"].max() == pytest.approx(30.0)


def test_exit_greenup_pnl(ticks):
    """Lay at 2.4, green up (close by backing) when odds reach 3.0 -> locked
    profit (3.0-2.4)/3.0 * (1-comm). The other match has no exit -> settles."""
    s = Strategy("lay_exit", "pre_fav", "lay", "odds", "ge", 2.30, preoff_max=1.8,
                 max_minutes=90, exit_metric="odds", exit_op="ge", exit_value=3.0)
    log = backtest(s, ticks, commission=0.05).set_index("match_id")
    # M1: A drifts to 3.0 after entry -> greened up
    assert bool(log.loc["M1", "exited"]) is True
    assert log.loc["M1", "exit_odds"] == pytest.approx(3.0)
    assert log.loc["M1", "pnl"] == pytest.approx((3.0 - 2.4) / 3.0 * 0.95)
    # M2: never reaches 3.0 -> settles (fav won -> lay loses)
    assert bool(log.loc["M2", "exited"]) is False
    assert log.loc["M2", "pnl"] == pytest.approx(-1.4)


def test_equity_curve_and_drawdown(ticks):
    from backtest.inplay import equity_curve, max_drawdown
    s = Strategy("lay", "pre_fav", "lay", "odds", "ge", 2.30, preoff_max=1.8, max_minutes=90)
    log = backtest(s, ticks)  # M1 +0.95 (2023-04-01), M2 -1.4 (2023-04-02)
    eq = equity_curve(log)
    assert list(eq["cum_pnl"].round(2)) == [0.95, -0.45]   # chronological cumsum
    assert max_drawdown(log) == pytest.approx(-1.4)         # peak 0.95 -> -0.45


def test_by_segment(ticks):
    from backtest.inplay import by_segment
    # give the two matches different seasons
    t = ticks.copy()
    t.loc[t["match_id"] == "M2", "season"] = "2024"
    s = Strategy("lay", "pre_fav", "lay", "odds", "ge", 2.30, preoff_max=1.8, max_minutes=90)
    seg = by_segment(backtest(s, t), "season").set_index("season")
    assert set(seg.index) == {"2023", "2024"}
    assert seg.loc["2023", "bets"] == 1 and seg.loc["2024", "bets"] == 1


def test_sweep_varies_thresholds(ticks):
    from backtest.inplay import sweep
    base = Strategy("lay", "pre_fav", "lay", "odds", "ge", 2.30, preoff_max=1.8, max_minutes=90)
    table = sweep(base, {"value": [2.30, 2.50]}, ticks)
    assert set(table["value"]) == {2.30, 2.50}
    assert "pnl/bet" in table.columns and len(table) == 2


def test_save_betlog_roundtrip(ticks, tmp_path):
    from backtest.inplay import save_betlog
    s = Strategy("lay", "pre_fav", "lay", "odds", "ge", 2.30, preoff_max=1.8, max_minutes=90)
    log = backtest(s, ticks)
    p = tmp_path / "betlog.parquet"
    save_betlog(log, p)
    assert p.exists()
    pd.testing.assert_frame_equal(pd.read_parquet(p), log)


def test_real_strategies_run_and_contrarian_is_worse():
    """On real data: the lay-drift strategy fires, and backing the same drift
    (contrarian control) is strictly worse -- a sanity check on settlement."""
    if not inplay.ODDS_PARQUET.exists():
        pytest.skip("Run `python -m ingest.betfair` first.")
    ticks = inplay.load_inplay_ticks()
    lay = evaluate("lay", backtest(
        Strategy("lay", "pre_fav", "lay", "odds", "ge", 2.30, preoff_max=1.8, max_minutes=90), ticks))
    back = evaluate("back", backtest(
        Strategy("back", "pre_fav", "back", "odds", "ge", 2.30, preoff_max=1.8, max_minutes=90), ticks))
    assert lay.n_bets > 20
    assert lay.pnl_per_bet > back.pnl_per_bet  # mirror-image sides
