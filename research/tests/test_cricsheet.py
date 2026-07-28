"""Tests for the Cricsheet ingest (Step 1, part 1).

Two things matter here:

1. **Row counts** -- the tidy table must contain exactly as many rows as there
   are deliveries in the raw JSON (no dropped or duplicated balls).
2. **No delivery references a future ball** -- within each innings the rows must
   be in strict bowling order. ``delivery_no`` must be a gapless 1..N sequence
   and the (over, ball) coordinates must never go backwards as ``delivery_no``
   increases. This is the seed of the point-in-time discipline that the later
   ``state_at()`` work depends on, so we guard it from day one.
"""
from __future__ import annotations

import json

import pandas as pd
import pytest

from ingest import cricsheet


def _raw_delivery_count(path) -> int:
    with open(path, encoding="utf-8") as fh:
        data = json.load(fh)
    return sum(
        len(over["deliveries"])
        for innings in data.get("innings", [])
        for over in innings.get("overs", [])
    )


@pytest.fixture(scope="module")
def match_paths():
    paths = cricsheet.iter_match_files()
    if not paths:
        pytest.skip(
            "No Cricsheet IPL JSON in data/ipl_json -- download the zip first."
        )
    return paths


@pytest.fixture(scope="module")
def sample_paths(match_paths):
    """A deterministic spread of matches: fast enough to parse, broad enough
    to exercise multiple seasons/teams. Uses the first 50 by sorted id."""
    return match_paths[:50]


@pytest.fixture(scope="module")
def bbb(sample_paths) -> pd.DataFrame:
    return cricsheet.build_ball_by_ball(sample_paths)


# --------------------------------------------------------------------------- #
# Row-count integrity
# --------------------------------------------------------------------------- #

def test_total_rows_match_raw_json(sample_paths, bbb):
    expected = sum(_raw_delivery_count(p) for p in sample_paths)
    assert len(bbb) == expected, "tidy row count != raw delivery count"


def test_per_match_rows_match_raw_json(sample_paths, bbb):
    for path in sample_paths:
        mid = cricsheet._match_id(path)
        expected = _raw_delivery_count(path)
        got = int((bbb["match_id"] == mid).sum())
        assert got == expected, f"{mid}: {got} rows != {expected} raw deliveries"


def test_expected_columns_present(bbb):
    assert list(bbb.columns) == cricsheet.BALL_COLUMNS


def test_no_nulls_in_ordering_keys(bbb):
    for col in ("match_id", "innings", "over", "ball", "delivery_no"):
        assert not bbb[col].isnull().any(), f"null in ordering key {col}"


# --------------------------------------------------------------------------- #
# No delivery references a future ball (point-in-time ordering)
# --------------------------------------------------------------------------- #

def test_delivery_no_is_gapless_per_innings(bbb):
    for (mid, inn), g in bbb.groupby(["match_id", "innings"]):
        seq = g["delivery_no"].tolist()
        assert seq == list(range(1, len(seq) + 1)), (
            f"{mid} innings {inn}: delivery_no is not a gapless 1..N sequence"
        )


def test_over_ball_never_goes_backwards(bbb):
    """As delivery_no increases, (over, ball) must be strictly increasing.

    If a later delivery had an earlier (over, ball) it would mean a row points
    to a ball that, by clock order, is in the future relative to where it sits
    -- exactly the leakage we forbid.
    """
    for (mid, inn), g in bbb.groupby(["match_id", "innings"]):
        g = g.sort_values("delivery_no")
        coords = list(zip(g["over"], g["ball"]))
        assert coords == sorted(coords), (
            f"{mid} innings {inn}: (over, ball) goes backwards vs delivery_no"
        )
        assert len(set(coords)) == len(coords), (
            f"{mid} innings {inn}: duplicate (over, ball) coordinates"
        )


def test_ball_resets_and_runs_are_consistent(bbb):
    """Sanity: ball starts at 1 each over and runs_total >= runs_batter."""
    for (mid, inn), g in bbb.groupby(["match_id", "innings"]):
        for over_num, og in g.groupby("over"):
            balls = og.sort_values("delivery_no")["ball"].tolist()
            assert balls == list(range(1, len(balls) + 1)), (
                f"{mid} innings {inn} over {over_num}: ball not 1..N"
            )
    assert (bbb["runs_total"] >= bbb["runs_batter"]).all()
    assert (bbb["runs_total"] == bbb["runs_batter"] + bbb["runs_extras"]).all()


def test_extras_breakdown_consistent(bbb):
    """Extras kinds sum to runs_extras, and legal_ball <=> no wide/no-ball."""
    parts = bbb[["wides", "noballs", "byes", "legbyes", "penalty"]].sum(axis=1)
    assert (parts == bbb["runs_extras"]).all(), "extra kinds don't sum to runs_extras"
    expected_legal = (bbb["wides"] == 0) & (bbb["noballs"] == 0)
    assert (bbb["legal_ball"] == expected_legal).all()


def test_legal_balls_per_over_never_exceed_six(bbb):
    """A standard over has 6 legal balls; wides/no-balls add deliveries but not
    legal balls. So legal-ball count per over must be <= balls_per_over (6)."""
    legal = bbb[bbb["legal_ball"]]
    counts = legal.groupby(["match_id", "innings", "over"]).size()
    assert counts.max() <= 6, "more than 6 legal balls in an over"
