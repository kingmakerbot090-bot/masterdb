"""
cricketlib.paths — single source of truth for where data lives.

Every app imports from here instead of hardcoding relative paths like
``../../dash/scraper_state``. Change a location once, here, and every app follows.

Resolution order for the repo root:
  1. $CRICKET_ROOT environment variable, if set (useful for tests / alt checkouts)
  2. walk up from this file until a directory containing a ``data`` folder is found
  3. fall back to three levels up (libs/cricketlib/paths.py -> repo root)

Usage:
    from cricketlib.paths import LIVE, REFERENCE, PEACH_PROFILE
    odds = json.loads((LIVE / "live_odds.json").read_text())
"""
from __future__ import annotations

import os
from pathlib import Path


def _find_root() -> Path:
    env = os.environ.get("CRICKET_ROOT")
    if env:
        return Path(env).expanduser().resolve()
    here = Path(__file__).resolve()
    for parent in here.parents:
        if (parent / "data").is_dir() and (parent / "apps").is_dir():
            return parent
    return here.parents[2]  # libs/cricketlib/paths.py -> cricket/


ROOT = _find_root()

# ── Data layer (single source of truth; no copies in app folders) ──────────
DATA = ROOT / "data"
RAW = DATA / "raw"              # cricsheet ipl_json, raw downloaded feeds
REFERENCE = DATA / "reference"  # player_aliases, venues, team-name maps (curated)
PROCESSED = DATA / "processed"  # cricsheet_stats, ratings, deliveries, enrich outputs
LIVE = DATA / "live"            # scraped odds snapshots, live scores
DB = DATA / "db"               # odds.db, ipl_odds.db

# ── Runtime state (shared, not duplicated per-app) ─────────────────────────
STATE = ROOT / "state"
PEACH_PROFILE = STATE / "peach_profile"  # the ONE Chrome profile for Peach/CF
SESSIONS = STATE / "sessions"            # exchange login sessions

APPS = ROOT / "apps"


def ensure_dirs() -> None:
    """Create the data/state tree if missing (safe to call on startup)."""
    for p in (RAW, REFERENCE, PROCESSED, LIVE, DB, PEACH_PROFILE, SESSIONS):
        p.mkdir(parents=True, exist_ok=True)


if __name__ == "__main__":
    for name in ("ROOT", "DATA", "RAW", "REFERENCE", "PROCESSED", "LIVE", "DB",
                 "STATE", "PEACH_PROFILE", "SESSIONS", "APPS"):
        print(f"{name:14} {globals()[name]}")
