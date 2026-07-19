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

import numpy as np
import pandas as pd

from ingest.cricsheet import DATA_DIR, REPO_ROOT
from ingest.odds import (  # source-agnostic, already unit-tested
    ODDS_COLUMNS,
    devig_two_way,
    map_events_to_matches,
    normalize_team,
    pick_snapshot_price,
)

CLOSING_LINES_PARQUET = DATA_DIR / "closing_lines.parquet"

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


def parse_stream_lines(lines) -> pd.DataFrame:
    """Parse an iterable of Exchange Stream JSON lines into tidy price rows.

    Emits one row per (publish_time, runner) whenever a runner's traded price
    updates, carrying the running market definition and last price forward. Only
    MATCH_ODDS markets are kept (match-winner is what a pre-match CLV needs).
    """
    runner_names: dict[int, str | None] = {}
    market_def: dict = {}
    last_ltp: dict[int, float] = {}
    rows: list[dict] = []

    for line in lines:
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

            # Only MATCH_ODDS markets are relevant to a match-winner CLV. A
            # single file can carry other market types (COMPLETED_MATCH, ...).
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


def parse_market_stream(path: Path) -> pd.DataFrame:
    """Parse one Betfair stream file (.bz2 or plain) into tidy price rows."""
    with _open(path) as fh:
        return parse_stream_lines(fh)


# --------------------------------------------------------------------------- #
# Bulk ingest straight from a Betfair historical .tar (no full extraction)
# --------------------------------------------------------------------------- #

_MONTHS = {m: i for i, m in enumerate(
    ["Jan", "Feb", "Mar", "Apr", "May", "Jun",
     "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"], start=1)}


def _date_from_tar_path(name: str) -> str | None:
    """`BASIC/2021/Oct/5/30465948/<file>.bz2` -> '2021-10-05'."""
    parts = name.split("/")
    if len(parts) < 5:
        return None
    _, year, mon, day = parts[0], parts[1], parts[2], parts[3]
    if mon not in _MONTHS or not year.isdigit() or not day.isdigit():
        return None
    return f"{int(year):04d}-{_MONTHS[mon]:02d}-{int(day):02d}"


def iter_tar_match_odds(tar_path: Path, keep_dates: set[str] | None = None):
    """Stream MATCH_ODDS price tables out of a Betfair historical tar.

    The archive holds every market for every event (often many sports/leagues),
    so we (a) optionally skip members whose path-date isn't an IPL match date
    and (b) keep only MATCH_ODDS rows. Members are read straight from the tar
    and bz2-decompressed in memory -- no 150k-file extraction to disk.
    """
    import tarfile

    with tarfile.open(tar_path, "r") as tf:
        for member in tf:
            if not member.isfile() or not member.name.endswith(".bz2"):
                continue
            if keep_dates is not None and _date_from_tar_path(member.name) not in keep_dates:
                continue
            fh = tf.extractfile(member)
            if fh is None:
                continue
            try:
                text = bz2.decompress(fh.read()).decode("utf-8")
            except (OSError, EOFError):
                continue  # skip a truncated/corrupt member rather than abort
            df = parse_stream_lines(text.splitlines())
            if not df.empty:
                yield df


def build_odds_from_tar(
    tar_path: Path, matches_df: pd.DataFrame, keep_dates: set[str] | None = None
) -> pd.DataFrame:
    """Parse all IPL MATCH_ODDS markets in the tar and join to Cricsheet."""
    frames = list(iter_tar_match_odds(tar_path, keep_dates=keep_dates))
    if not frames:
        return pd.DataFrame(columns=BETFAIR_COLUMNS + ["match_id"])
    tidy = pd.concat(frames, ignore_index=True)
    return map_events_to_matches(tidy, matches_df)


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


def build_closing_lines(
    odds_path: Path = ODDS_TIDY_PARQUET, out_path: Path = CLOSING_LINES_PARQUET
) -> pd.DataFrame:
    """One compact row per match: opening + closing pre-off odds, de-vigged.

    The closing line (last traded price before the off) is the CLV benchmark;
    the opening line is the earliest pre-off price. Both sides are kept plus the
    de-vigged closing probabilities. Join `winner` from matches.parquet for CLV.
    """
    od = pd.read_parquet(odds_path)
    od = od[od["match_id"].notna()].copy()
    od["_t"] = pd.to_datetime(od["snapshot_time"], format="ISO8601", utc=True)

    rows = []
    for mid, g in od.groupby("match_id"):
        teams = sorted(t for t in g["team"].dropna().unique())
        if len(teams) != 2:
            continue
        pre = g[~g["inplay"].astype(bool)]
        if pre.empty:
            continue
        rec = {
            "match_id": mid,
            "commence_time": g["commence_time"].iloc[0],
            "team_a": teams[0],
            "team_b": teams[1],
            "n_preoff": int(len(pre)),
            "n_inplay": int(g["inplay"].astype(bool).sum()),
        }
        for lbl, t in (("a", teams[0]), ("b", teams[1])):
            pt = pre[pre["team"] == t].sort_values("_t")
            rec[f"open_odds_{lbl}"] = float(pt["decimal_odds"].iloc[0]) if len(pt) else np.nan
            rec[f"close_odds_{lbl}"] = float(pt["decimal_odds"].iloc[-1]) if len(pt) else np.nan
        ca, cb = rec["close_odds_a"], rec["close_odds_b"]
        if pd.notna(ca) and pd.notna(cb):
            rec["close_prob_a"], rec["close_prob_b"] = devig_two_way(ca, cb)
        rows.append(rec)

    df = pd.DataFrame(rows)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    df.to_parquet(out_path, index=False)
    return df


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


DEFAULT_TAR = REPO_ROOT / "data5yearbasic.tar"


def main(tar_path: Path = DEFAULT_TAR, raw_dir: Path = BETFAIR_RAW_DIR) -> None:
    matches = pd.read_parquet(DATA_DIR / "matches.parquet")

    if tar_path.exists():
        # IPL match dates are the only ones worth decompressing in a multi-sport
        # archive; the team-join then drops any non-IPL cricket on those dates.
        ipl_dates = set(pd.to_datetime(matches["date"]).dt.strftime("%Y-%m-%d"))
        print(f"Streaming MATCH_ODDS from {tar_path.name} (filtering to {len(ipl_dates)} IPL dates) ...")
        tidy = build_odds_from_tar(tar_path, matches, keep_dates=ipl_dates)
    else:
        paths = iter_stream_files(raw_dir)
        if not paths:
            raise SystemExit(
                f"No Betfair data: neither {tar_path} nor stream files in "
                f"{raw_dir}. Provide the historical tar or .bz2 files."
            )
        print(f"Parsing {len(paths)} Betfair market files from {raw_dir} ...")
        tidy = map_events_to_matches(build_odds(paths), matches)

    ODDS_TIDY_PARQUET.parent.mkdir(parents=True, exist_ok=True)
    tidy.to_parquet(ODDS_TIDY_PARQUET, index=False)
    matched = tidy["match_id"].notna()
    print(
        f"  {len(tidy):,} MATCH_ODDS price rows; "
        f"{matched.sum():,} joined to a Cricsheet match "
        f"across {tidy.loc[matched, 'match_id'].nunique()} matches "
        f"-> {ODDS_TIDY_PARQUET}"
    )


if __name__ == "__main__":
    main()
