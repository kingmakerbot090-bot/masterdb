"""Step 1 (odds side, monorepo bridge): live-capture feed -> research odds schema.

The research pipeline was built for Betfair historical files. But the live project
in this monorepo already CAPTURES match-winner prices over time
(`data/processed/price_history.jsonl`, written by the dashboard's price_logger),
across ODIs / T20Is / franchise leagues that Betfair's archive does not even sell.
This adapter turns that capture into the SAME tidy odds schema
(`ingest.odds.ODDS_COLUMNS` + `match_id`) so everything downstream — the
date+team-set join, `build_closing_lines`, and Step 4 CLV — runs unchanged.

What the capture gives us, and the honest limits:

* Only rows tagged ``kind == "match_odds"`` are head-to-head prices. price_logger
  emits those with the market name equal to a team and NO fabricated session
  rate (see apps/edge_dashboard/price_logger.py). Everything else in the log is a
  session/fancy line and is ignored here.
* Each row has ``yes`` (back) and ``no`` (lay) decimals for one team. We take
  the BACK price as the tradeable decimal — that is what a bettor gets on.
* ``ts`` is an epoch float -> ISO8601 UTC ``snapshot_time``.
* **In-play flag is inferred, not given.** The dashboard captures LIVE, so almost
  every quote is in-play. Cricsheet has no per-ball clock to align against, and
  the feed carries no market-off time, so we cannot mark a true pre-off closing
  line from this source alone. We therefore set ``inplay`` from whether the match
  had started when the quote was taken, using the Cricsheet innings data as the
  clock: a quote before the first delivery's calendar date is pre-off; on/after
  match day we conservatively mark it in-play. This is a DELIBERATE
  under-claim — better to call a borderline quote in-play (excluded from the CLV
  closing benchmark) than to fabricate a closing line that was really taken mid-match.
  When true pre-off Betfair files exist for a match, prefer those for CLV; this
  source is for the markets Betfair never covered.

Usage (inside the monorepo, odds venv):
    python -m ingest.livefeed --league odis
    python -m ingest.livefeed --league t20s --price-history <path>
"""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path

import pandas as pd

from ingest.cricsheet import DATA_DIR, LEAGUE, _table_suffix
from ingest.odds import ODDS_COLUMNS, normalize_team

# Where the live project writes its captured prices. Overridable for tests.
_DEFAULT_PRICE_HISTORY = (
    Path(os.environ.get("CRICKET_PRICE_HISTORY", ""))
    if os.environ.get("CRICKET_PRICE_HISTORY")
    else DATA_DIR.parent.parent / "data" / "processed" / "price_history.jsonl"
)


def _iso(ts: float) -> str:
    return pd.to_datetime(float(ts), unit="s", utc=True).isoformat()


def load_match_odds_rows(price_history: Path) -> pd.DataFrame:
    """Read price_history.jsonl and keep only match-winner (h2h) quotes.

    One row per (captured quote, team) in ODDS_COLUMNS shape, minus the join —
    that is added by :func:`join_to_matches`. Team names are canonicalised so the
    date+team-set join against Cricsheet is exact.
    """
    rows: list[dict] = []
    if not price_history.exists():
        return pd.DataFrame(columns=ODDS_COLUMNS)

    with price_history.open(encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                d = json.loads(line)
            except json.JSONDecodeError:
                continue
            if d.get("kind") != "match_odds":
                continue
            back = d.get("yes")            # back price = the tradeable decimal
            if back is None or float(back) <= 1.0:
                continue
            team = normalize_team(d.get("market"))
            rows.append(
                {
                    "snapshot_time": _iso(d["ts"]),
                    "event_id": d.get("match"),          # match name is our event key
                    "commence_time": None,               # filled from Cricsheet at join
                    "home_team": None,
                    "away_team": None,
                    "bookmaker": d.get("site"),
                    "last_update": _iso(d["ts"]),
                    "team": team,
                    "decimal_odds": float(back),
                    # The RECORDED pre-off flag when the logger stamped one (newer
                    # captures), else None -> the join falls back to its calendar-day
                    # guess. This is the field that makes a real closing line possible:
                    # it comes from the innings clock at capture time, not a guess.
                    "_inplay_logged": d.get("inplay"),
                    "_overs": d.get("overs"),
                    # capture-specific extras (kept so build_closing_lines and the
                    # in-play inference have what they need)
                    "_match_name": d.get("match"),
                    "_ts": float(d["ts"]),
                }
            )
    return pd.DataFrame(rows)


def join_to_matches(odds_df: pd.DataFrame, matches_df: pd.DataFrame) -> pd.DataFrame:
    """Attach Cricsheet match_id + commence date + an inferred inplay flag.

    Join key: (calendar date, unordered pair of canonical team names). The live
    feed's match NAME ('England v India') is split into the two sides and matched
    against the Cricsheet team set for a match played that day.
    """
    if odds_df.empty:
        return odds_df.assign(match_id=pd.Series(dtype=object),
                              inplay=pd.Series(dtype=bool))

    # Cricsheet team names are the canonical spelling everything downstream joins on
    # (prematch_model.team_a is a Cricsheet name). The live feed gives lowercase codes
    # ('zimbabwe'), and normalize_team only remaps IPL franchises, so a country name
    # passes through unchanged-case and never equals 'Zimbabwe'. Match case-INsensitively
    # on the team SET, then resolve each quote's team to the match's real Cricsheet
    # spelling so the paper-trade join (team vs team_a) lands.
    def _canon(s):
        return normalize_team(s).lower() if normalize_team(s) else ""

    m = matches_df.copy()
    m["_date"] = pd.to_datetime(m["date"]).dt.strftime("%Y-%m-%d")
    m["_teamset"] = m.apply(
        lambda r: frozenset({_canon(r["team1"]), _canon(r["team2"])}), axis=1
    )
    # (date, teamset) -> match_id, plus (match_id) -> {canon_team: cricsheet_name}.
    by_key = {(r["_date"], r["_teamset"]): r["match_id"] for _, r in m.iterrows()}
    match_date = {r["match_id"]: r["_date"] for _, r in m.iterrows()}
    match_names = {
        r["match_id"]: {_canon(r["team1"]): r["team1"], _canon(r["team2"]): r["team2"]}
        for _, r in m.iterrows()
    }

    out = odds_df.copy()
    q_date = pd.to_datetime(out["_ts"], unit="s", utc=True).dt.strftime("%Y-%m-%d")
    # team set from the "A v B" match name, canonicalised the same way
    def _name_teams(name: str) -> frozenset:
        import re
        parts = re.split(r"\s+v(?:s)?\s+", (name or "").strip(), maxsplit=1, flags=re.I)
        return frozenset(_canon(p) for p in parts if p.strip())

    teamsets = out["_match_name"].map(_name_teams)
    out["match_id"] = [by_key.get((d, ts)) for d, ts in zip(q_date, teamsets)]
    # Resolve each quote's team to the matched match's Cricsheet spelling.
    out["team"] = [
        match_names.get(mid, {}).get(_canon(t), t)
        for mid, t in zip(out["match_id"], out["team"])
    ]

    out["commence_time"] = out["match_id"].map(
        lambda mid: (match_date.get(mid) + "T00:00:00+00:00") if mid in match_date else None
    )

    # In-play flag, in priority order:
    #  1. The RECORDED flag from the logger (from the innings clock at capture time)
    #     — authoritative. A quote with 0 overs bowled is a genuine pre-off line.
    #  2. Fallback for pre-flag captures: the old calendar-day guess (a quote on/
    #     after the match date is treated as in-play). This under-claims — better to
    #     drop a borderline quote from the closing benchmark than fabricate one.
    logged = out["_inplay_logged"]              # True/False/None per row
    qd = pd.to_datetime(out["_ts"], unit="s", utc=True)
    md = pd.to_datetime(out["match_id"].map(match_date), utc=True, errors="coerce")
    guess = (qd >= md).where(md.notna(), True)   # unmatched -> in-play (conservative)
    # Use the logged flag where present; else the guess. (astype(object) so we can
    # test for None cleanly before coercing to bool.)
    out["inplay"] = [
        bool(lg) if lg is not None else bool(gs)
        for lg, gs in zip(logged.astype(object), guess)
    ]
    return out.drop(columns=["_ts", "_match_name", "_inplay_logged", "_overs"])


def build(
    price_history: Path = _DEFAULT_PRICE_HISTORY,
    league: str = LEAGUE,
) -> pd.DataFrame:
    """Full adapter: captured h2h prices -> tidy odds.parquet joined to match_id."""
    suf = _table_suffix(league)
    matches_path = DATA_DIR / f"matches{suf}.parquet"
    out_path = DATA_DIR / f"odds_livefeed{suf}.parquet"
    if not matches_path.exists():
        raise SystemExit(
            f"{matches_path} not found — run `python -m ingest.cricsheet "
            f"--league {league}` first so there is a match table to join to."
        )
    matches = pd.read_parquet(matches_path)
    raw = load_match_odds_rows(price_history)
    joined = join_to_matches(raw, matches)

    DATA_DIR.mkdir(parents=True, exist_ok=True)
    joined.to_parquet(out_path, index=False)

    n_total = len(joined)
    n_matched = int(joined["match_id"].notna().sum()) if n_total else 0
    n_matches = joined.loc[joined["match_id"].notna(), "match_id"].nunique() if n_total else 0
    print(f"livefeed odds -> {out_path}")
    print(f"  {n_total} h2h quotes | {n_matched} joined to {n_matches} Cricsheet "
          f"{league} matches | {n_total - n_matched} unmatched (no {league} match "
          f"that date/teams — audit, not dropped)")
    return joined


def main() -> None:
    ap = argparse.ArgumentParser(description="Live capture -> research odds schema.")
    ap.add_argument("--league", default=LEAGUE)
    ap.add_argument("--price-history", default=str(_DEFAULT_PRICE_HISTORY))
    args = ap.parse_args()
    build(Path(args.price_history), args.league.strip().lower())


if __name__ == "__main__":
    main()
