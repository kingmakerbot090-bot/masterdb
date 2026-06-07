"""Step 1 (part 1, odds side): ingest match-winner odds and join to Cricsheet.

The MVP needs, per IPL match, a pre-match head-to-head (match-winner) price at
two points on the timeline:

* an **entry** price (when the agent would place its bet), and
* a **closing** price (the last price before the match starts) -- the CLV
  benchmark in Step 4.

Source: The Odds API v4 (https://the-odds-api.com). Two things to know:

* It needs an API key. Set ``ODDS_API_KEY`` in the environment. The live
  fetchers below raise a clear error if it is missing -- nothing is fabricated.
* Its **historical** endpoint (snapshots in the past, needed for closing
  prices on matches already played) requires a paid plan and only covers
  ~mid-2020 onward. So CLV can only be measured on matches with real odds
  coverage; earlier matches are model-only.

Everything that does NOT need the network -- normalising a snapshot to tidy
rows, de-vigging, mapping bookmaker team names to Cricsheet, picking the
entry/closing snapshot -- is pure and unit-tested against a fixture so the join
logic is trustworthy before a single API credit is spent.
"""
from __future__ import annotations

import json
import os
from pathlib import Path

import pandas as pd

from ingest.cricsheet import DATA_DIR

ODDS_RAW_DIR = DATA_DIR / "odds_raw"
ODDS_TIDY_PARQUET = DATA_DIR / "odds.parquet"

API_BASE = "https://api.the-odds-api.com/v4"
IPL_SPORT_KEY = "cricket_ipl"

# Bookmaker team names (The Odds API) -> Cricsheet canonical names. IPL
# franchises have been renamed/relocated; normalise both sides to one spelling
# so the date+teams join is exact. Extend as new spellings show up.
TEAM_NAME_MAP = {
    "Royal Challengers Bangalore": "Royal Challengers Bangalore",
    "Royal Challengers Bengaluru": "Royal Challengers Bangalore",
    "Kings XI Punjab": "Punjab Kings",
    "Punjab Kings": "Punjab Kings",
    "Delhi Daredevils": "Delhi Capitals",
    "Delhi Capitals": "Delhi Capitals",
    "Rising Pune Supergiant": "Rising Pune Supergiants",
    "Rising Pune Supergiants": "Rising Pune Supergiants",
    "Gujarat Lions": "Gujarat Lions",
    "Gujarat Titans": "Gujarat Titans",
    "Lucknow Super Giants": "Lucknow Super Giants",
    "Mumbai Indians": "Mumbai Indians",
    "Chennai Super Kings": "Chennai Super Kings",
    "Kolkata Knight Riders": "Kolkata Knight Riders",
    "Sunrisers Hyderabad": "Sunrisers Hyderabad",
    "Deccan Chargers": "Deccan Chargers",
    "Rajasthan Royals": "Rajasthan Royals",
    "Pune Warriors": "Pune Warriors",
    "Pune Warriors India": "Pune Warriors",
    "Kochi Tuskers Kerala": "Kochi Tuskers Kerala",
}

ODDS_COLUMNS = [
    "snapshot_time",
    "event_id",
    "commence_time",
    "home_team",
    "away_team",
    "bookmaker",
    "last_update",
    "team",
    "decimal_odds",
]


def normalize_team(name: str | None) -> str | None:
    """Map a bookmaker team name to its Cricsheet canonical spelling.

    Non-strings (None, NaN) pass through as None so the function is safe to
    ``.map`` over columns that contain missing values.
    """
    if not isinstance(name, str):
        return None
    return TEAM_NAME_MAP.get(name.strip(), name.strip())


# --------------------------------------------------------------------------- #
# De-vig (rule 5 of no-leakage-discipline: strip margin before comparing)
# --------------------------------------------------------------------------- #

def implied_prob(decimal_odds: float) -> float:
    """Raw implied probability of a decimal price (includes bookmaker margin)."""
    return 1.0 / decimal_odds


def devig(decimal_odds: list[float]) -> list[float]:
    """Remove the overround from an n-way market by normalising implied probs.

    Returns fair probabilities that sum to 1. This is the simple multiplicative
    method -- adequate for the 2-way IPL match-winner market.
    """
    raw = [implied_prob(o) for o in decimal_odds]
    total = sum(raw)
    if total <= 0:
        raise ValueError("non-positive overround")
    return [p / total for p in raw]


def devig_two_way(odds_a: float, odds_b: float) -> tuple[float, float]:
    """Fair probabilities for a two-outcome market, margin removed."""
    pa, pb = devig([odds_a, odds_b])
    return pa, pb


def fair_odds_from_prob(prob: float) -> float:
    """Fair decimal odds = 1 / probability."""
    return 1.0 / prob


# --------------------------------------------------------------------------- #
# Normalisation: raw API payload -> tidy rows
# --------------------------------------------------------------------------- #

def _events_and_snapshot_time(payload) -> tuple[list, str | None]:
    """Accept either a current-odds list or a historical snapshot dict.

    Historical responses are ``{"timestamp": ..., "data": [events]}``; current
    responses are just ``[events]``.
    """
    if isinstance(payload, dict) and "data" in payload:
        return payload["data"], payload.get("timestamp")
    return payload, None


def normalize_h2h(payload, market_key: str = "h2h") -> pd.DataFrame:
    """Flatten an API payload into one row per (event, bookmaker, team) price."""
    events, snapshot_time = _events_and_snapshot_time(payload)
    rows: list[dict] = []
    for ev in events:
        for bm in ev.get("bookmakers", []):
            for mkt in bm.get("markets", []):
                if mkt.get("key") != market_key:
                    continue
                for outcome in mkt.get("outcomes", []):
                    rows.append(
                        {
                            "snapshot_time": snapshot_time,
                            "event_id": ev.get("id"),
                            "commence_time": ev.get("commence_time"),
                            "home_team": normalize_team(ev.get("home_team")),
                            "away_team": normalize_team(ev.get("away_team")),
                            "bookmaker": bm.get("key"),
                            "last_update": bm.get("last_update") or mkt.get("last_update"),
                            "team": normalize_team(outcome.get("name")),
                            "decimal_odds": outcome.get("price"),
                        }
                    )
    return pd.DataFrame(rows, columns=ODDS_COLUMNS)


# --------------------------------------------------------------------------- #
# Joining odds to Cricsheet matches (date + normalised team set)
# --------------------------------------------------------------------------- #

def map_events_to_matches(odds_df: pd.DataFrame, matches_df: pd.DataFrame) -> pd.DataFrame:
    """Attach Cricsheet ``match_id`` to each odds row.

    Matched on (UTC date of commence_time) + the unordered pair of normalised
    team names. Rows with no Cricsheet match (e.g. abandoned, or a name not yet
    in TEAM_NAME_MAP) get ``match_id = NaN`` so they can be audited, never
    silently dropped.
    """
    m = matches_df.copy()
    m["team_set"] = m.apply(
        lambda r: frozenset({normalize_team(r["team1"]), normalize_team(r["team2"])}),
        axis=1,
    )
    lookup = {(str(r["date"]), r["team_set"]): r["match_id"] for _, r in m.iterrows()}

    out = odds_df.copy()
    commence_date = pd.to_datetime(out["commence_time"], utc=True, errors="coerce").dt.strftime("%Y-%m-%d")
    team_set = out.apply(lambda r: frozenset({r["home_team"], r["away_team"]}), axis=1)
    out["match_id"] = [
        lookup.get((d, ts)) for d, ts in zip(commence_date, team_set)
    ]
    return out


# --------------------------------------------------------------------------- #
# Entry / closing snapshot selection
# --------------------------------------------------------------------------- #

def pick_snapshot_price(
    event_rows: pd.DataFrame,
    team: str,
    at_or_before: str,
    bookmaker: str | None = None,
) -> float | None:
    """Most recent decimal price for ``team`` at or before a timestamp.

    Used to read both the entry price (at bet time) and the closing price (just
    before commence) from a time series of snapshots. With ``bookmaker=None``
    the consensus (mean across books) is returned.
    """
    cutoff = pd.to_datetime(at_or_before, utc=True)
    df = event_rows[event_rows["team"] == team].copy()
    df["_t"] = pd.to_datetime(df["snapshot_time"], utc=True, errors="coerce")
    df = df[df["_t"] <= cutoff]
    if bookmaker is not None:
        df = df[df["bookmaker"] == bookmaker]
    if df.empty:
        return None
    latest = df[df["_t"] == df["_t"].max()]
    return float(latest["decimal_odds"].mean())


# --------------------------------------------------------------------------- #
# Live client (needs ODDS_API_KEY; raises rather than fabricating)
# --------------------------------------------------------------------------- #

class OddsAPIClient:
    """Thin client over The Odds API v4 with on-disk caching of raw payloads."""

    def __init__(self, api_key: str | None = None, cache_dir: Path = ODDS_RAW_DIR):
        self.api_key = api_key or os.environ.get("ODDS_API_KEY")
        if not self.api_key:
            raise RuntimeError(
                "No API key. Set ODDS_API_KEY in the environment "
                "(get one free-tier at https://the-odds-api.com)."
            )
        self.cache_dir = cache_dir
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        self.last_requests_remaining: str | None = None

    def _get(self, path: str, params: dict, cache_name: str | None = None):
        import requests  # lazy: pure-logic functions don't need it installed

        if cache_name:
            cached = self.cache_dir / cache_name
            if cached.exists():
                return json.loads(cached.read_text(encoding="utf-8"))

        params = {**params, "apiKey": self.api_key}
        resp = requests.get(f"{API_BASE}/{path}", params=params, timeout=30)
        resp.raise_for_status()
        self.last_requests_remaining = resp.headers.get("x-requests-remaining")
        data = resp.json()

        if cache_name:
            (self.cache_dir / cache_name).write_text(
                json.dumps(data), encoding="utf-8"
            )
        return data

    def fetch_current(
        self,
        sport: str = IPL_SPORT_KEY,
        regions: str = "uk,eu",
        markets: str = "h2h",
    ):
        """Upcoming/live odds for a sport (one credit per region per market)."""
        return self._get(
            f"sports/{sport}/odds",
            {"regions": regions, "markets": markets, "oddsFormat": "decimal"},
        )

    def fetch_historical(
        self,
        date_iso: str,
        sport: str = IPL_SPORT_KEY,
        regions: str = "uk,eu",
        markets: str = "h2h",
    ):
        """Historical snapshot closest to ``date_iso`` (paid plan; ~2020+).

        Returns ``{"timestamp", "previous_timestamp", "next_timestamp",
        "data": [...]}``. Walk ``previous_timestamp`` to build a time series and
        read entry/closing prices with :func:`pick_snapshot_price`.
        """
        cache_name = f"hist_{sport}_{date_iso.replace(':', '').replace('-', '')}.json"
        return self._get(
            f"historical/sports/{sport}/odds",
            {
                "regions": regions,
                "markets": markets,
                "oddsFormat": "decimal",
                "date": date_iso,
            },
            cache_name=cache_name,
        )


def main() -> None:
    """Fetch current IPL odds (sanity check that the key works) and tidy them."""
    client = OddsAPIClient()  # raises if no key
    print("Fetching current IPL h2h odds ...")
    payload = client.fetch_current()
    tidy = normalize_h2h(payload)
    matches = pd.read_parquet(DATA_DIR / "matches.parquet")
    tidy = map_events_to_matches(tidy, matches)
    ODDS_TIDY_PARQUET.parent.mkdir(parents=True, exist_ok=True)
    tidy.to_parquet(ODDS_TIDY_PARQUET, index=False)
    print(
        f"  {len(tidy)} price rows -> {ODDS_TIDY_PARQUET} "
        f"(requests remaining: {client.last_requests_remaining})"
    )


if __name__ == "__main__":
    main()
