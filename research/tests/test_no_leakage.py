"""The leakage gate (see .claude/skills/no-leakage-discipline).

This test protects every later finding. It must pass before any metric is
trusted. As features/models are added, extend it to cover them.

Strategy, strongest first:

1. **Future-corruption invariance** -- garble every delivery at or after ball_n
   and assert state_at(match_id, ball_n) is byte-for-byte unchanged. If the
   state function peeked even one ball into the future, the answer would move.
   This is the definitive point-in-time proof.
2. **Independent reference recomputation** -- recompute the accumulations from
   the raw prefix with a separate implementation and assert equality (guards
   off-by-one / wrong-innings bugs).
3. Monotonicity, empty-start, no-outcome-fields, and final reconciliation.
"""
from __future__ import annotations

import pandas as pd
import pytest

from ingest import cricsheet
from state.point_in_time import KNOWABLE_FIELDS, StateProvider
from fair_odds import prematch_model as pm


@pytest.fixture(scope="module")
def matches_df():
    if not cricsheet.MATCHES_PARQUET.exists():
        pytest.skip("Run `python -m ingest.cricsheet` first.")
    return pd.read_parquet(cricsheet.MATCHES_PARQUET)


@pytest.fixture(scope="module")
def bbb_df():
    if not cricsheet.BALL_BY_BALL_PARQUET.exists():
        pytest.skip("Run `python -m ingest.cricsheet` first.")
    return pd.read_parquet(cricsheet.BALL_BY_BALL_PARQUET)


@pytest.fixture(scope="module")
def provider(bbb_df, matches_df):
    return StateProvider(bbb_df, matches_df)


@pytest.fixture(scope="module")
def sample_match_ids(bbb_df):
    """A deterministic spread of matches across the timeline."""
    ids = sorted(bbb_df["match_id"].unique())
    return ids[:: max(1, len(ids) // 25)][:25]


def _with_match_ball(bbb_df: pd.DataFrame) -> pd.DataFrame:
    df = bbb_df.sort_values(["match_id", "innings", "delivery_no"]).reset_index(drop=True)
    df["match_ball"] = df.groupby("match_id").cumcount() + 1
    return df


def _query_points(n_balls: int) -> list[int]:
    """Boundary-heavy set of ball_n values to probe for a match."""
    pts = {1, 2, n_balls, n_balls + 1, n_balls // 4, n_balls // 2, (3 * n_balls) // 4}
    return sorted(p for p in pts if 1 <= p <= n_balls + 1)


# --------------------------------------------------------------------------- #
# 1. Future-corruption invariance -- the definitive leakage proof
# --------------------------------------------------------------------------- #

def test_future_corruption_does_not_change_state(provider, bbb_df, matches_df, sample_match_ids):
    for mid in sample_match_ids:
        # Scope to the single match so rebuilding a provider per query is cheap
        # (state_at is per-match, so this is equivalent to the full table).
        one = _with_match_ball(bbb_df[bbb_df["match_id"] == mid].copy())
        n_balls = len(one)
        for n in _query_points(n_balls):
            clean = provider.state_at(mid, n).as_dict()

            # Garble EVERY delivery at or after ball_n for this match.
            corrupt = one.copy()
            mask = (corrupt["match_ball"] >= n).to_numpy()
            corrupt.loc[mask, "runs_total"] = 9999
            corrupt.loc[mask, "runs_batter"] = 9999
            corrupt.loc[mask, "runs_extras"] = 9999
            corrupt.loc[mask, "legal_ball"] = True
            corrupt.loc[mask, "wicket"] = True
            corrupt.loc[mask, "wicket_kind"] = "bowled"

            dirty = StateProvider(corrupt, matches_df).state_at(mid, n).as_dict()
            assert clean == dirty, (
                f"{mid} ball_n={n}: state changed when the future was corrupted "
                f"-> lookahead leakage.\nclean={clean}\ndirty={dirty}"
            )


# --------------------------------------------------------------------------- #
# 2. Independent reference recomputation from the raw prefix
# --------------------------------------------------------------------------- #

def test_matches_independent_reference(provider, bbb_df, sample_match_ids):
    indexed = _with_match_ball(bbb_df)
    non_dismissal = {"retired hurt", "retired not out"}
    for mid in sample_match_ids:
        g = indexed[indexed["match_id"] == mid]
        n_balls = len(g)
        for n in _query_points(n_balls):
            innings = int(g.iloc[min(n, n_balls) - 1]["innings"]) if n <= n_balls \
                else int(g.iloc[-1]["innings"])
            prior = g[g["match_ball"] < n]
            cur = prior[prior["innings"] == innings]

            exp_score = int(cur["runs_total"].sum())
            exp_balls = int(cur["legal_ball"].sum())
            exp_wkts = int((cur["wicket"] & ~cur["wicket_kind"].isin(non_dismissal)).sum())

            s = provider.state_at(mid, n)
            assert (s.score, s.balls_bowled, s.wickets) == (exp_score, exp_balls, exp_wkts), (
                f"{mid} ball_n={n}: state_at disagrees with reference prefix sum"
            )

            if innings >= 2:
                prev = prior[prior["innings"] == innings - 1]
                exp_target = int(prev["runs_total"].sum()) + 1 if not prev.empty else None
                assert s.target == exp_target


# --------------------------------------------------------------------------- #
# 3. Structural guarantees
# --------------------------------------------------------------------------- #

def test_empty_at_first_ball(provider, sample_match_ids):
    for mid in sample_match_ids:
        s = provider.state_at(mid, 1)
        assert (s.score, s.wickets, s.balls_bowled, s.innings) == (0, 0, 0, 1)
        assert s.target is None


def test_accumulations_are_monotonic_within_innings(provider, sample_match_ids):
    for mid in sample_match_ids:
        n_balls = provider.match_ball_count(mid)
        prev = None
        for n in range(1, n_balls + 2):
            s = provider.state_at(mid, n)
            if prev is not None and s.innings == prev.innings:
                assert s.score >= prev.score, f"{mid}: score went down"
                assert s.wickets >= prev.wickets, f"{mid}: wickets went down"
                assert s.balls_bowled >= prev.balls_bowled, f"{mid}: balls went down"
            prev = s


def test_no_outcome_fields_leak(provider, sample_match_ids):
    """The state dict must never expose a post-match field (winner, margin,
    method, player_of_match, ...)."""
    for mid in sample_match_ids:
        keys = set(provider.state_at(mid, 5).as_dict().keys())
        assert keys <= KNOWABLE_FIELDS, f"unexpected (possibly leaking) field: {keys - KNOWABLE_FIELDS}"


def test_final_state_reconciles_with_innings_totals(provider, bbb_df, sample_match_ids):
    """state_at(N+1) restricted to the last innings must equal that innings'
    raw totals -- proves nothing is under-counted by the point-in-time logic."""
    for mid in sample_match_ids:
        n_balls = provider.match_ball_count(mid)
        s = provider.state_at(mid, n_balls + 1)
        g = bbb_df[(bbb_df["match_id"] == mid) & (bbb_df["innings"] == s.innings)]
        assert s.score == int(g["runs_total"].sum())
        assert s.balls_bowled == int(g["legal_ball"].sum())


# --------------------------------------------------------------------------- #
# Step 2 model: pre-match features and walk-forward split (extend the gate)
# --------------------------------------------------------------------------- #

@pytest.fixture(scope="module")
def decided():
    if not cricsheet.MATCHES_PARQUET.exists():
        pytest.skip("Run `python -m ingest.cricsheet` first.")
    return pm.load_decided_matches()


@pytest.fixture(scope="module")
def feat(decided):
    return pm.build_feature_table(decided)


def test_features_contain_no_outcome_fields():
    # The model may only train on pre-match features; the outcome label and any
    # margin/winner field must never appear among them.
    forbidden = {"y", "winner", "win_by_runs", "win_by_wickets", "method", "result"}
    assert not (set(pm.FEATURE_COLS) & forbidden)


def test_elo_is_point_in_time_under_future_corruption(decided):
    """Corrupt the RESULT of every match from index i onward and assert match
    i's pre-match Elo is unchanged -- its rating can only reflect earlier games.
    """
    base = pm.add_elo_features(decided)
    order = base.sort_values(["date", "match_id"]).reset_index(drop=True)
    n = len(order)
    for i in [50, 200, 600, n - 1]:
        corrupt = order.copy()
        # flip all outcomes from i onward (the "future" relative to match i)
        corrupt.loc[i:, "y"] = 1 - corrupt.loc[i:, "y"]
        recomputed = pm.add_elo_features(corrupt).sort_values(
            ["date", "match_id"]
        ).reset_index(drop=True)
        assert order.loc[i, "elo_a_pre"] == pytest.approx(recomputed.loc[i, "elo_a_pre"])
        assert order.loc[i, "elo_b_pre"] == pytest.approx(recomputed.loc[i, "elo_b_pre"])


def test_walk_forward_train_is_strictly_earlier_than_test(feat):
    """Every test season is predicted by a model fit only on strictly earlier
    matches -- no shuffled split, no overlap (rule 3)."""
    test_seasons = sorted(s for s in feat["season_idx"].unique() if s >= 3)
    for sidx in test_seasons:
        train = feat[feat["season_idx"] < sidx]
        test = feat[feat["season_idx"] == sidx]
        assert train["date"].max() < test["date"].min(), f"season_idx {sidx}: train overlaps test in time"
        assert not (set(train["match_id"]) & set(test["match_id"]))


def test_predictions_are_out_of_sample_and_valid(feat):
    preds = pm.walk_forward(feat)
    # every predicted match is from a test season (>= start), never season 0..2
    assert preds["season_idx"].min() >= 3
    import numpy as np

    p = preds["p_team_a"].to_numpy()
    assert ((p > 0) & (p < 1)).all()
    # fair odds are the exact inverse of the probabilities (rule 5 inputs)
    assert np.allclose(preds["fair_odds_a"].to_numpy(), 1.0 / p)
    assert np.allclose(preds["fair_odds_b"].to_numpy(), 1.0 / (1.0 - p))
