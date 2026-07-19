"""
engine.py — standalone head-less odds engine.

Runs the scraper stack + live-data server (8765) + 8530 export writer in a PLAIN process,
with NO Streamlit and NO browser needed to bootstrap. Start this for 24/7 operation: if it
is killed and restarted it self-heals — no manual tab-opening, no keep-alive browser.

The Streamlit dashboard (live_dashboard.py) becomes an OPTIONAL viewer. A cross-process
owner lock (state/scraper_owner.json) guarantees only ONE scraper stack runs at a time, so
it is safe to open the UI while the engine runs — the UI then just views the engine's 8765
live table and the engine's feed.

Match selection is driven from the 8530 edge tool's dropdown (it writes match_request.json,
which the export writer honours) — no UI is needed here to pick a match.

Run from the app directory (same place you run the dashboard):
    cd apps/odds_dashboard
    python engine.py
"""
import os

# MUST be set before importing live_dashboard: it flips the module into standalone mode
# (plain-global shared state, no Streamlit UI launched at import).
os.environ.setdefault("ODDS_STANDALONE", "1")

import time

import live_dashboard as ld


def main() -> None:
    ld.logger.info(f"[engine] starting standalone odds engine (pid {os.getpid()})")
    # Re-attempt on a slow cadence: _ensure_bg / _start_live_services are idempotent, and
    # _ensure_bg will TAKE OVER a stale owner lock if a previous owner (engine or Streamlit)
    # died — so a plain process-manager restart, or a crashed UI, self-heals here.
    while True:
        try:
            ld._ensure_bg()                       # scrapers + export-writer (claims owner)
            if ld._owner_status() != "other":
                ld._start_live_services()         # 8765 html server + builder (owner only)
        except Exception as e:
            ld.logger.warning(f"[engine] bootstrap cycle error: {e!r}")
        time.sleep(10)


if __name__ == "__main__":
    main()
