"""Step 1 (odds side, chosen source): Betfair historical -> tidy match odds.

Betfair historical data ships as Exchange Stream API files: one file per market,
newline-delimited JSON of market-change messages (``op == "mcm"``), usually
bz2-compressed. We only care about ``MATCH_ODDS`` markets. Each message has:

* ``pt``  -- publish time, epoch ms (UTC).
* ``mc``  -- list of market changes, each with an optional ``marketDefinition``
  (runners, marketType, marketTime, status, ``inPlay``) and ``rc`` runner
  changes carrying ``ltp`` (last traded price) when a trade moves the price.

We track the running market definition + last-traded price per runner and emit
a tidy price-over-time table. The **closing line** (the CLV benchmark) is the
last traded price for a runner while the market was still *pre-off*
(``inPlay == False``); the entry price is the price at the bet time.

Source-agnostic logic (de-vig, team canonicalisation, the date+teams join) is
reused from :mod:`ingest.odds` so Betfair and any other book conform to one
schema and one CLV computation.

Honest limitation: this needs the actual Betfair historical files, which come
from a (paid) Betfair historical-data account. No prices are fabricated -- point
``main()`` at a directory of downloaded files to build ``data/odds.parquet``.
"""
from __future__ import annotations

import bz2
import json
from pathlib import Path

import pandas as pd

from ingest.cricsheet import DATA_DIR
from ingest.odds import (  # source-agnostic, already unit-tested
    ODDS_COLUMNS,
    map_events_to_matches,
    normalize_team,
    pick_snapshot_price,
)

BETFAIR_RAW_DIR = DATA_DIR / "betfair"
ODDS_TIDY_PARQUET = DATA_DIR / "odds.parquet"
BOOKMAKER = "betfair_exchange"

# Tidy schema = shared odds columns + the few Betfair-specific fields the
# closing-line definition needs.
BETFAIR_COLUMNS = ODDS_COLUMNS + ["inplay", "market_status", "selection_id"]


def _epoch_ms_to_iso(pt: int | None) -> str | None:
    if pt is None:
        return None
    return pd.Timestamp(pt, unit="ms", tz="UTC").isoformat()


def _open(path: Path):
    """Open a stream file, transparently decompressing .bz2."""
    if path.suffix == ".bz2":
        return bz2.open(path, "rt", encoding="utf-8")
    return open(path, "rt", encoding="utf-8")


def _two_runner_names(market_def: dict) -> tuple[str | None, str | None]:
    runners = sorted(
        market_def.get("runners", []), key=lambda r: r.get("sortPriority", 0)
    )
    names = [normalize_team(r.get("name")) for r in runners]
    return (names[0] if names else None, names[1] if len(names) > 1 else None)


def parse_market_stream(path: Path) -> pd.DataFrame:
    """Parse one Betfair stream file into a tidy price-over-time DataFrame.

    Emits one row per (publish_time, runner) whenever a runner's traded price
    updates, carrying forward the running market definition and last price.
    """
    runner_names: dict[int, str | None] = {}
    market_def: dict = {}
    last_ltp: dict[int, float] = {}
    rows: list[dict] = []

    with _open(path) as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            msg = json.loads(line)
            if msg.get("op") != "mcm":
                continue  # skip connection/status/_note lines
            pt = msg.get("pt")
            for mc in msg.get("mc", []):
                market_id = mc.get("id")
                if "marketDefinition" in mc:
                    market_def = mc["marketDefinition"]
                    for r in market_def.get("runners", []):
                        runner_names[r["id"]] = r.get("name")

                # Only MATCH_ODDS markets are relevant to a match-winner CLV.
                if market_def.get("marketType") not in (None, "MATCH_ODDS"):
                    continue

                inplay = bool(market_def.get("inPlay", False))
                status = market_def.get("status")
                market_time = market_def.get("marketTime")
                home_team, away_team = _two_runner_names(market_def)
                snap = _epoch_ms_to_iso(pt)

                for rc in mc.get("rc", []):
                    sid = rc.get("id")
                    if "ltp" in rc:
                        last_ltp[sid] = rc["ltp"]
                    ltp = last_ltp.get(sid)
                    if ltp is None:
                        continue
                    rows.append(
                        {
                            "snapshot_time": snap,
                            "event_id": market_id,
                            "commence_time": market_time,
                            "home_team": home_team,
                            "away_team": away_team,
                            "bookmaker": BOOKMAKER,
                            "last_update": snap,
                            "team": normalize_team(runner_names.get(sid)),
                            "decimal_odds": ltp,
                            "inplay": inplay,
                            "market_status": status,
                            "selection_id": sid,
                        }
                    )
    return pd.DataFrame(rows, columns=BETFAIR_COLUMNS)


# --------------------------------------------------------------------------- #
# Entry / closing line extraction
# --------------------------------------------------------------------------- #

def closing_price(tidy: pd.DataFrame, event_id, team: str) -> float | None:
    """Closing line = last traded price for ``team`` while still pre-off.

    Uses only rows with ``inplay == False`` so the "off" and any in-play prices
    never contaminate the closing benchmark.
    """
    df = tidy[
        (tidy["event_id"] == event_id)
        & (tidy["team"] == team)
        & (~tidy["inplay"].astype(bool))
    ].copy()
    if df.empty:
        return None
    df["_t"] = pd.to_datetime(df["snapshot_time"], utc=True, errors="coerce")
    return float(df.loc[df["_t"].idxmax(), "decimal_odds"])


def entry_price(tidy: pd.DataFrame, event_id, team: str, at_time: str) -> float | None:
    """Price for ``team`` at or before ``at_time`` (the bet timestamp)."""
    sub = tidy[tidy["event_id"] == event_id]
    return pick_snapshot_price(sub, team, at_time, bookmaker=BOOKMAKER)


# --------------------------------------------------------------------------- #
# Bulk build
# --------------------------------------------------------------------------- #

def iter_stream_files(raw_dir: Path = BETFAIR_RAW_DIR) -> list[Path]:
    """All Betfair stream files under ``raw_dir`` (.bz2 or plain newline-JSON)."""
    files = sorted(raw_dir.rglob("*.bz2")) + sorted(raw_dir.rglob("*.ndjson"))
    return files


def build_odds(paths) -> pd.DataFrame:
    frames = [parse_market_stream(Path(p)) for p in paths]
    frames = [f for f in frames if not f.empty]
    if not frames:
        return pd.DataFrame(columns=BETFAIR_COLUMNS)
    return pd.concat(frames, ignore_index=True)


def main(raw_dir: Path = BETFAIR_RAW_DIR) -> None:
    paths = iter_stream_files(raw_dir)
    if not paths:
        raise SystemExit(
            f"No Betfair stream files in {raw_dir}. Download IPL MATCH_ODDS "
            f"historical data from your Betfair historical-data account and put "
            f"the .bz2 files there."
        )
    print(f"Parsing {len(paths)} Betfair market files from {raw_dir} ...")
    tidy = build_odds(paths)
    matches = pd.read_parquet(DATA_DIR / "matches.parquet")
    tidy = map_events_to_matches(tidy, matches)
    ODDS_TIDY_PARQUET.parent.mkdir(parents=True, exist_ok=True)
    tidy.to_parquet(ODDS_TIDY_PARQUET, index=False)
    matched = tidy["match_id"].notna().sum()
    print(
        f"  {len(tidy):,} price rows, {matched:,} joined to a Cricsheet match "
        f"-> {ODDS_TIDY_PARQUET}"
    )


if __name__ == "__main__":
    main()
