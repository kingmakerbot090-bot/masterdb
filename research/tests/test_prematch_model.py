"""Step 2 quality gate: the pre-match model must clear its "done-when" bar.

Done-when (from the MVP spec): beats a coin-flip Brier on held-out seasons with
a non-embarrassing calibration. We assert the walk-forward Brier beats 0.25, the
model is calibrated where the data is dense, and the fair-odds plumbing is sound.
These are deliberately loose -- IPL pre-match is near coin-flip, so the point is
an honest, calibrated number, not a high one.
"""
from __future__ import annotations

import pytest

from ingest import cricsheet
from fair_odds import prematch_model as pm


@pytest.fixture(scope="module")
def preds():
    if not cricsheet.MATCHES_PARQUET.exists():
        pytest.skip("Run `python -m ingest.cricsheet` first.")
    feat = pm.build_feature_table(pm.load_decided_matches())
    return pm.walk_forward(feat)


def test_beats_coin_flip(preds):
    ev = pm.evaluate(preds)
    assert ev.beats_coinflip(), f"Brier {ev.brier:.4f} does not beat 0.25"


def test_reasonable_sample_size(preds):
    # ~16 held-out seasons * ~60 matches
    assert len(preds) > 800


def test_calibration_is_sane_in_dense_bins(preds):
    """In probability bins with a meaningful sample, predicted and observed win
    rates should be within 0.10 -- the curve hugs the diagonal where it matters.
    """
    cal = pm.calibration_table(preds, bins=10)
    dense = cal[cal["n"] >= 50]
    assert len(dense) >= 2
    assert (abs(dense["pred_mean"] - dense["obs_rate"]) <= 0.10).all()


def test_probabilities_and_fair_odds_consistent(preds):
    import numpy as np

    p = preds["p_team_a"].to_numpy()
    assert ((p > 0) & (p < 1)).all()
    assert np.allclose(preds["fair_odds_a"].to_numpy(), 1.0 / p)
    # implied probs of the two fair prices sum to 1 (no vig in a fair line)
    implied = 1.0 / preds["fair_odds_a"].to_numpy() + 1.0 / preds["fair_odds_b"].to_numpy()
    assert np.allclose(implied, 1.0)
