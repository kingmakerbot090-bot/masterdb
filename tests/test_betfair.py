"""Unit tests for the Betfair Exchange Stream parser (no real data needed).

Drives a SYNTHETIC stream fixture (pre-off price moves, then the off going
in-play) through betfair.py to verify: market-definition + last-traded-price
carry-forward, the closing line being the last *pre-off* price (in-play prices
excluded), entry-price selection at a cutoff, the in-play flag, bz2 handling,
and the reuse of the shared de-vig / match-join logic.
"""
from __future__ import annotations

import bz2
from pathlib import Path

import pandas as pd
import pytest

from ingest import betfair, odds

FIXTURE = Path(__file__).parent / "fixtures" / "betfair_match_odds_sample.ndjson"
SRH = "Sunrisers Hyderabad"
RCB = "Royal Challengers Bangalore"
EVENT = "1.130000001"


@pytest.fixture(scope="module")
def tidy() -> pd.DataFrame:
    return betfair.parse_market_stream(FIXTURE)


def test_schema_and_carry_forward(tidy):
    assert list(tidy.columns) == betfair.BETFAIR_COLUMNS
    # 4 publish times * 2 runners = 8 price rows
    assert len(tidy) == 8
    assert set(tidy["team"]) == {SRH, RCB}
    assert (tidy["bookmaker"] == "betfair_exchange").all()
    assert tidy["commence_time"].iloc[0] == "2017-04-05T14:00:00.000Z"


def test_inplay_flag_set_only_after_the_off(tidy):
    off = tidy[tidy["snapshot_time"] == "2017-04-05T14:00:00+00:00"]
    pre = tidy[tidy["snapshot_time"] != "2017-04-05T14:00:00+00:00"]
    assert off["inplay"].all()
    assert not pre["inplay"].any()


def test_closing_line_is_last_preoff_price(tidy):
    # Last pre-off prices are the 13:55 snapshot (1.70 / 2.30); the 14:00
    # in-play prices (1.50 / 2.80) must be ignored.
    assert betfair.closing_price(tidy, EVENT, SRH) == pytest.approx(1.70)
    assert betfair.closing_price(tidy, EVENT, RCB) == pytest.approx(2.30)


def test_entry_price_at_cutoff(tidy):
    # At 12:30 the latest price is the 12:00 snapshot.
    assert betfair.entry_price(tidy, EVENT, SRH, "2017-04-05T12:30:00Z") == pytest.approx(1.80)
    # At 11:30 only the opening 11:00 snapshot exists.
    assert betfair.entry_price(tidy, EVENT, SRH, "2017-04-05T11:30:00Z") == pytest.approx(1.85)


def test_join_to_cricsheet(tidy):
    matches = pd.DataFrame(
        [{"match_id": "1082591", "date": "2017-04-05", "team1": SRH, "team2": RCB}]
    )
    mapped = betfair.map_events_to_matches(tidy, matches)
    assert (mapped["match_id"] == "1082591").all()


def test_closing_devig_uses_shared_logic(tidy):
    pa, pb = odds.devig_two_way(
        betfair.closing_price(tidy, EVENT, SRH),
        betfair.closing_price(tidy, EVENT, RCB),
    )
    assert pa + pb == pytest.approx(1.0)
    assert pa > pb  # SRH shorter price -> higher fair probability


def test_bz2_files_are_read(tmp_path, tidy):
    raw = FIXTURE.read_bytes()
    bz = tmp_path / "1.130000001.bz2"
    bz.write_bytes(bz2.compress(raw))
    from_bz2 = betfair.parse_market_stream(bz)
    pd.testing.assert_frame_equal(from_bz2, tidy)


def test_parse_stream_lines_matches_file(tidy):
    # The line-level core and the file wrapper must agree.
    lines = FIXTURE.read_text(encoding="utf-8").splitlines()
    pd.testing.assert_frame_equal(betfair.parse_stream_lines(lines), tidy)


def test_date_from_tar_path():
    assert betfair._date_from_tar_path("BASIC/2021/Oct/5/30465948/30465948.bz2") == "2021-10-05"
    assert betfair._date_from_tar_path("BASIC/2024/Mar/22/123/1.99.bz2") == "2024-03-22"
    assert betfair._date_from_tar_path("garbage.bz2") is None


def test_non_match_odds_market_is_skipped():
    """A COMPLETED_MATCH market (other type in the same archive) yields no rows."""
    completed = (
        '{"op":"mcm","pt":1620000000000,"mc":[{"id":"1.999",'
        '"marketDefinition":{"marketType":"COMPLETED_MATCH","inPlay":false,'
        '"marketTime":"2021-05-09T10:00:00.000Z","status":"OPEN",'
        '"runners":[{"id":1,"name":"Yes","sortPriority":1},'
        '{"id":2,"name":"No","sortPriority":2}]},'
        '"rc":[{"ltp":1.5,"id":1}]}]}'
    )
    assert betfair.parse_stream_lines([completed]).empty
