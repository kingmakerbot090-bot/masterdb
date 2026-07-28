"""Step 1 (part 1): ingest Cricsheet IPL JSON into tidy ball-by-ball Parquet.

Cricsheet stores one JSON file per match. Each file has three top-level keys:
``meta``, ``info`` (match metadata) and ``innings`` (the deliveries).

This module turns the per-match JSON into two flat tables:

* ``ball_by_ball`` -- one row per delivery (the atomic unit everything else
  is built on). Deliveries are emitted in the exact order they were bowled and
  tagged with a monotonic ``delivery_no`` per innings so downstream code can
  reason about "what was knowable before ball N" without any ambiguity.
* ``matches`` -- one row per match with the metadata needed later for joining
  odds and building pre-match features (teams, toss, venue, winner, ...).

Run as a script to (re)build both Parquet files under ``data/``::

    python -m ingest.cricsheet

Nothing else is built here on purpose -- this is the foundation the rest of
the pipeline (state/, fair_odds/, agents/, backtest/) sits on top of.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Iterable

import pandas as pd

# Repo layout: <repo>/ingest/cricsheet.py -> <repo>/data
REPO_ROOT = Path(__file__).resolve().parents[1]
DATA_DIR = REPO_ROOT / "data"

# ── League selection ─────────────────────────────────────────────────────────
# The MVP was IPL-only. The parser is format-identical across every Cricsheet
# league (ODIs, T20Is, CPL, ...), so the ONLY thing that changes per league is
# where the JSON lives and where the tables land. CRICKET_LEAGUE picks one:
#
#   - "ipl" (default)     -> data/ipl_json/          -> ball_by_ball.parquet
#   - "odis" / "t20s"/... -> the monorepo's shared cricsheet store, and
#                            league-suffixed tables so leagues never clobber
#                            each other (ball_by_ball_odis.parquet, ...).
#
# The monorepo already holds ~10.7k matches under apps/edge_dashboard/cricsheet/
# (odis, t20s, ipl, cpl, ilt, mlc, sat). Point at it via CRICKET_CRICSHEET_ROOT
# rather than re-downloading. This keeps the research repo self-contained when
# run alone (its own data/ipl_json) but lets it feed off the live project's data
# when run inside the monorepo.
LEAGUE = os.environ.get("CRICKET_LEAGUE", "ipl").strip().lower()

_MONOREPO_CRICSHEET = os.environ.get("CRICKET_CRICSHEET_ROOT")
if _MONOREPO_CRICSHEET:
    _SHARED_ROOT = Path(_MONOREPO_CRICSHEET)
else:
    # Best-effort: research/ sits at <monorepo>/research, cricsheet under
    # <monorepo>/apps/edge_dashboard/cricsheet. Falls back to research's own
    # data/ dir when run standalone (dir simply won't exist -> ipl default).
    _SHARED_ROOT = REPO_ROOT.parent / "apps" / "edge_dashboard" / "cricsheet"


def _json_dir_for(league: str) -> Path:
    if league == "ipl" and not (_SHARED_ROOT / "ipl").is_dir():
        return DATA_DIR / "ipl_json"          # research standalone layout
    return _SHARED_ROOT / league               # monorepo shared store


def _table_suffix(league: str) -> str:
    """League-suffixed table names so odis/t20s/ipl don't overwrite each other.
    IPL keeps the original unsuffixed names for backward compatibility."""
    return "" if league == "ipl" else f"_{league}"


DEFAULT_JSON_DIR = _json_dir_for(LEAGUE)
BALL_BY_BALL_PARQUET = DATA_DIR / f"ball_by_ball{_table_suffix(LEAGUE)}.parquet"
MATCHES_PARQUET = DATA_DIR / f"matches{_table_suffix(LEAGUE)}.parquet"

# Column order for the tidy ball-by-ball table. The MVP spec asks for
# match_id, innings, over, ball, batter, bowler, runs, extras, wicket; we keep
# the runs/extras breakdown plus a monotonic delivery_no because point-in-time
# state reconstruction needs them and they are free to compute here.
BALL_COLUMNS = [
    "match_id",
    "innings",
    "innings_team",
    "over",          # 0-indexed, exactly as Cricsheet stores it
    "ball",          # 1-indexed position within the over (includes extras)
    "delivery_no",   # 1-indexed monotonic sequence within the innings
    "batter",
    "bowler",
    "non_striker",
    "runs_batter",
    "runs_extras",
    "runs_total",
    # Extras broken out by kind. Wides and no-balls are *illegal* deliveries
    # (they don't count toward the 6 legal balls in an over); byes/legbyes/
    # penalty are scored off legal deliveries. state_at() needs this split to
    # count overs/balls-bowled correctly.
    "wides",
    "noballs",
    "byes",
    "legbyes",
    "penalty",
    "legal_ball",    # True if this delivery counts toward the over (no wide/no-ball)
    "wicket",        # True if any wicket fell on this delivery
    "wicket_kind",
    "player_dismissed",
]


def _match_id(path: Path) -> str:
    """Cricsheet uses the numeric file stem (e.g. 1082591) as the match id."""
    return path.stem


def parse_match_deliveries(path: Path) -> list[dict]:
    """Return one row dict per delivery for a single match JSON file.

    Deliveries are yielded strictly in bowling order. ``ball`` is the 1-based
    position of the delivery within its over (extras included, so a 6-ball over
    with two wides yields ball 1..8); ``delivery_no`` is the 1-based position
    within the whole innings.
    """
    with path.open(encoding="utf-8") as fh:
        data = json.load(fh)

    match_id = _match_id(path)
    rows: list[dict] = []

    for innings_idx, innings in enumerate(data.get("innings", []), start=1):
        team = innings.get("team")
        delivery_no = 0
        for over in innings.get("overs", []):
            over_num = over["over"]
            for ball_pos, delivery in enumerate(over["deliveries"], start=1):
                delivery_no += 1
                runs = delivery.get("runs", {})
                extras = delivery.get("extras", {}) or {}
                legal = not (extras.get("wides") or extras.get("noballs"))
                wickets = delivery.get("wickets", [])
                # A delivery can technically dismiss more than one player
                # (e.g. run out + obstruction); the first is the headline one.
                first_wicket = wickets[0] if wickets else None
                rows.append(
                    {
                        "match_id": match_id,
                        "innings": innings_idx,
                        "innings_team": team,
                        "over": over_num,
                        "ball": ball_pos,
                        "delivery_no": delivery_no,
                        "batter": delivery.get("batter"),
                        "bowler": delivery.get("bowler"),
                        "non_striker": delivery.get("non_striker"),
                        "runs_batter": runs.get("batter", 0),
                        "runs_extras": runs.get("extras", 0),
                        "runs_total": runs.get("total", 0),
                        "wides": extras.get("wides", 0),
                        "noballs": extras.get("noballs", 0),
                        "byes": extras.get("byes", 0),
                        "legbyes": extras.get("legbyes", 0),
                        "penalty": extras.get("penalty", 0),
                        "legal_ball": legal,
                        "wicket": bool(wickets),
                        "wicket_kind": first_wicket["kind"] if first_wicket else None,
                        "player_dismissed": (
                            first_wicket.get("player_out") if first_wicket else None
                        ),
                    }
                )
    return rows


def parse_match_info(path: Path) -> dict:
    """Return one row dict of match-level metadata for a single match JSON."""
    with path.open(encoding="utf-8") as fh:
        data = json.load(fh)

    info = data.get("info", {})
    teams = info.get("teams", [None, None])
    toss = info.get("toss", {})
    outcome = info.get("outcome", {})
    event = info.get("event", {}) or {}
    dates = info.get("dates", [])

    # Outcome can be a normal win (by runs/wickets), a tie, or "no result".
    by = outcome.get("by", {}) or {}
    result = "normal"
    if "result" in outcome:  # e.g. "tie", "no result"
        result = outcome["result"]

    return {
        "match_id": _match_id(path),
        "date": dates[0] if dates else None,
        "season": str(info.get("season")) if info.get("season") is not None else None,
        "venue": info.get("venue"),
        "city": info.get("city"),
        "team1": teams[0] if len(teams) > 0 else None,
        "team2": teams[1] if len(teams) > 1 else None,
        "toss_winner": toss.get("winner"),
        "toss_decision": toss.get("decision"),
        "winner": outcome.get("winner"),
        "win_by_runs": by.get("runs"),
        "win_by_wickets": by.get("wickets"),
        "result": result,
        # "D/L" for rain-affected matches; None for normal. These have revised
        # targets so their win margin != raw run difference -- flag them when
        # training fair-odds and measuring CLV so the numbers stay honest.
        "method": outcome.get("method"),
        "player_of_match": (info.get("player_of_match") or [None])[0],
        "event_name": event.get("name"),
        "match_number": event.get("match_number"),
        "balls_per_over": info.get("balls_per_over"),
        "overs": info.get("overs"),
        "gender": info.get("gender"),
        "match_type": info.get("match_type"),
    }


def iter_match_files(json_dir: Path = DEFAULT_JSON_DIR) -> list[Path]:
    """All match JSON files in ``json_dir`` (the Cricsheet README.txt is skipped)."""
    return sorted(json_dir.glob("*.json"))


def build_ball_by_ball(paths: Iterable[Path]) -> pd.DataFrame:
    """Parse every match into a single tidy ball-by-ball DataFrame."""
    rows: list[dict] = []
    for path in paths:
        rows.extend(parse_match_deliveries(path))
    df = pd.DataFrame(rows, columns=BALL_COLUMNS)
    # Canonical ordering: matches stay grouped, and within each innings rows are
    # in bowling order. Sorting here means the on-disk Parquet is already
    # point-in-time ordered, which the leakage test relies on.
    df = df.sort_values(["match_id", "innings", "delivery_no"]).reset_index(drop=True)
    return df


def build_matches(paths: Iterable[Path]) -> pd.DataFrame:
    """Parse every match into a single match-level metadata DataFrame."""
    rows = [parse_match_info(path) for path in paths]
    df = pd.DataFrame(rows)
    df = df.sort_values(["date", "match_id"]).reset_index(drop=True)
    return df


def main(
    json_dir: Path = DEFAULT_JSON_DIR,
    bbb_out: Path = BALL_BY_BALL_PARQUET,
    matches_out: Path = MATCHES_PARQUET,
) -> None:
    paths = iter_match_files(json_dir)
    if not paths:
        raise SystemExit(
            f"No match JSON found in {json_dir}.\n"
            f"For IPL: download https://cricsheet.org/downloads/ipl_json.zip and unzip "
            f"into data/ipl_json/.\n"
            f"For another league inside the monorepo: set CRICKET_LEAGUE (odis, t20s, "
            f"cpl, ...) so it reads apps/edge_dashboard/cricsheet/<league>/, or point "
            f"CRICKET_CRICSHEET_ROOT at a directory of <league>/ folders."
        )

    print(f"Parsing {len(paths)} matches from {json_dir} (league={LEAGUE}) ...")
    bbb = build_ball_by_ball(paths)
    matches = build_matches(paths)

    DATA_DIR.mkdir(parents=True, exist_ok=True)
    bbb.to_parquet(bbb_out, index=False)
    matches.to_parquet(matches_out, index=False)

    print(f"  ball_by_ball: {len(bbb):,} deliveries -> {bbb_out}")
    print(f"  matches:      {len(matches):,} matches    -> {matches_out}")


if __name__ == "__main__":
    import argparse

    ap = argparse.ArgumentParser(description="Ingest Cricsheet JSON -> tidy parquet.")
    ap.add_argument("--league", default=None,
                    help="cricsheet league dir (ipl, odis, t20s, cpl, ilt, mlc, sat). "
                         "Overrides CRICKET_LEAGUE for this run.")
    args = ap.parse_args()

    if args.league:
        # Re-resolve paths for the requested league without needing an env var.
        _lg = args.league.strip().lower()
        _jd = _json_dir_for(_lg)
        _suf = _table_suffix(_lg)
        LEAGUE = _lg
        main(_jd, DATA_DIR / f"ball_by_ball{_suf}.parquet",
             DATA_DIR / f"matches{_suf}.parquet")
    else:
        main()
