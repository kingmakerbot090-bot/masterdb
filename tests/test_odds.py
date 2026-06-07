"""Unit tests for the odds pure logic (no network, no API key needed).

Exercises normalisation, team-name canonicalisation, de-vig, the date+teams
join to Cricsheet, and entry/closing snapshot selection against a clearly
SYNTHETIC fixture. The live :class:`OddsAPIClient` is not tested here (it needs
ODDS_API_KEY + paid historical access); these are the functions every CLV
number will flow through, so they are guarded before any credit is spent.
"""
from __future__ import annotations

import json
from pathlib import Path

import pandas as pd
import pytest

from ingest import odds

FIXTURE = Path(__file__).parent / "fixtures" / "odds_snapshot_sample.json"


@pytest.fixture(scope="module")
def snapshots():
    return json.loads(FIXTURE.read_text(encoding="utf-8"))["snapshots"]


@pytest.fixture(scope="module")
def tidy(snapshots) -> pd.DataFrame:
    """Both snapshots normalised and concatenated into one tidy price table."""
    return pd.concat([odds.normalize_h2h(s) for s in snapshots], ignore_index=True)


@pytest.fixture(scope="module")
def matches_fixture() -> pd.DataFrame:
    return pd.DataFrame(
        [{"match_id": "1082591", "date": "2017-04-05",
          "team1": "Sunrisers Hyderabad", "team2": "Royal Challengers Bangalore"}]
    )


# --------------------------------------------------------------------------- #
# Normalisation + team canonicalisation
# --------------------------------------------------------------------------- #

def test_normalize_shapes_and_columns(tidy):
    assert list(tidy.columns) == odds.ODDS_COLUMNS
    # 2 snapshots * 2 bookmakers * 2 teams = 8 price rows
    assert len(tidy) == 8


def test_team_names_canonicalised(tidy):
    # "Royal Challengers Bengaluru" (bookmaker spelling) -> Cricsheet spelling.
    assert set(tidy["team"].unique()) == {
        "Sunrisers Hyderabad",
        "Royal Challengers Bangalore",
    }
    assert odds.normalize_team("Kings XI Punjab") == "Punjab Kings"
    assert odds.normalize_team("Delhi Daredevils") == "Delhi Capitals"
    assert odds.normalize_team(None) is None


def test_snapshot_time_is_carried(tidy):
    assert set(tidy["snapshot_time"].unique()) == {
        "2017-04-05T11:00:00Z",
        "2017-04-05T13:55:00Z",
    }


# --------------------------------------------------------------------------- #
# De-vig (rule 5)
# --------------------------------------------------------------------------- #

def test_devig_sums_to_one_and_removes_margin():
    pa, pb = odds.devig_two_way(1.80, 2.10)
    assert pa + pb == pytest.approx(1.0)
    # raw implied probs sum to > 1 (the overround); fair probs are smaller
    assert pa < odds.implied_prob(1.80)
    assert pb < odds.implied_prob(2.10)
    # favourite keeps the higher probability
    assert pa > pb


def test_fair_odds_inverse_of_prob():
    assert odds.fair_odds_from_prob(0.5) == pytest.approx(2.0)


# --------------------------------------------------------------------------- #
# Join to Cricsheet
# --------------------------------------------------------------------------- #

def test_map_events_to_matches(tidy, matches_fixture):
    mapped = odds.map_events_to_matches(tidy, matches_fixture)
    assert (mapped["match_id"] == "1082591").all()


def test_unmatched_event_gets_null_not_dropped(matches_fixture):
    # An event whose teams aren't in the matches table must survive with NaN id.
    orphan = pd.DataFrame(
        [{**dict.fromkeys(odds.ODDS_COLUMNS), "event_id": "x",
          "commence_time": "2099-01-01T00:00:00Z",
          "home_team": "Mumbai Indians", "away_team": "Chennai Super Kings",
          "team": "Mumbai Indians", "decimal_odds": 1.9}]
    )
    mapped = odds.map_events_to_matches(orphan, matches_fixture)
    assert len(mapped) == 1
    assert pd.isna(mapped["match_id"].iloc[0])


# --------------------------------------------------------------------------- #
# Entry / closing snapshot selection
# --------------------------------------------------------------------------- #

def test_pick_closing_consensus_price(tidy):
    # Closing = at/before commence: latest snapshot is 13:55. Consensus SRH.
    price = odds.pick_snapshot_price(tidy, "Sunrisers Hyderabad", "2017-04-05T14:00:00Z")
    assert price == pytest.approx((1.70 + 1.72) / 2)


def test_pick_entry_price_respects_cutoff(tidy):
    # At 12:00 only the 11:00 snapshot exists -> entry consensus, not closing.
    price = odds.pick_snapshot_price(tidy, "Sunrisers Hyderabad", "2017-04-05T12:00:00Z")
    assert price == pytest.approx((1.80 + 1.83) / 2)


def test_pick_single_bookmaker(tidy):
    price = odds.pick_snapshot_price(
        tidy, "Royal Challengers Bangalore", "2017-04-05T14:00:00Z", bookmaker="pinnacle"
    )
    assert price == pytest.approx(2.25)


def test_pick_returns_none_when_no_price_before_cutoff(tidy):
    assert odds.pick_snapshot_price(tidy, "Sunrisers Hyderabad", "2017-04-05T09:00:00Z") is None
