"""
The merged dashboard — Live Odds and Edge as two tabs of ONE Streamlit app.

Run:  python -m streamlit run apps/dashboard/app.py --server.port 8501
      (from anywhere — this file fixes its own working directory, see below)

Replaces running apps/odds_dashboard on :8501 and apps/edge_dashboard on :8530 as two
separate servers on two different Pythons. Both still work standalone; this is an
additional entry point, not a rewrite of either.

How it fits together
--------------------
Neither app is copied here. This file imports both and calls their render functions
inside `st.tabs`:

    odds : live_dashboard._run(configure_page=False)   [apps/odds_dashboard]
    edge : app.render(configure_page=False)            [apps/edge_dashboard]

`ODDS_EMBED` / `EDGE_EMBED` tell each app not to draw itself at import — both otherwise
render on import, which is what makes `streamlit run <their file>` work standalone.

The tabs are NOT independent pages: Streamlit executes the body of EVERY tab on every
rerun and just hides the inactive one. That is affordable here only because both apps
render their live views from background HTTP servers (odds :8765, edge's live_panel)
polled by JS — the Python side of each tab is a selector and a calculator.

What the merge does NOT change: the two apps still talk through files, not memory.
Edge reads the odds feed via live_bridge (data/live/live_odds.json) and asks for a match
with match_request.json, exactly as it did across process boundaries. Sharing a process
does not make that coupling tighter — it just costs one process instead of two.

The cost of one process
-----------------------
The scrapers now share a process with the Edge UI, so an unhandled crash in Edge takes
scraping down with it. If you want them isolated again, run apps/odds_dashboard/engine.py
head-less (it owns the scraper stack via the cross-process lock in state/scraper_owner.json)
and this page becomes a viewer — the lock makes that safe, not a race.
"""
from __future__ import annotations

import importlib.util
import os
import sys
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[2]
_ODDS = _ROOT / "apps" / "odds_dashboard"
_EDGE = _ROOT / "apps" / "edge_dashboard"

# Tell both apps they are embedded — MUST precede their import, since each decides at
# import time whether to render itself.
os.environ["ODDS_EMBED"] = "1"
os.environ["EDGE_EMBED"] = "1"

# live_dashboard writes venue_cache.json, wickets_cache.json, scraper_state/ and debug
# screenshots RELATIVE TO THE WORKING DIRECTORY, and Streamlit does not chdir to the
# script's folder — it runs wherever you launched it. Without this, those files would
# scatter into whatever directory you happened to be in, and the caches it expects to find
# on the next start would not be there. Edge's modules are all Path(__file__)-relative, so
# this is safe for them.
os.chdir(_ODDS)

# Both apps import their own modules by bare name (`config`, `live_bridge`, …). They have
# no module names in common, so one sys.path serves both.
for _p in (str(_ODDS), str(_EDGE)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import streamlit as st

st.set_page_config(page_title="Cricket Dashboard", page_icon="🏏", layout="wide",
                   initial_sidebar_state="collapsed")

# Page width, settled once. Both apps style .block-container: odds via
# `.main .block-container` (max-width 1300px), edge via a bare `.block-container` (1560px),
# so on a shared page odds silently won and the Edge tab rendered narrower than designed.
# Pick the wider of the two explicitly, and outrank both.
st.markdown(
    """
    <style>
    .stApp .main .block-container, .stApp .block-container {
        max-width: 1560px;
        padding-top: .6rem;
    }
    </style>
    """,
    unsafe_allow_html=True,
)

import live_dashboard  # noqa: E402  (must follow the sys.path/env setup above)
import meter_tab       # noqa: E402  (edge_dashboard module; on sys.path above)

# Edge's entry file is ALSO named app.py — a bare `import app` would find this file first
# (or shadow it). Load it from its path under a name of our choosing instead.
_spec = importlib.util.spec_from_file_location("edge_app", _EDGE / "app.py")
edge_app = importlib.util.module_from_spec(_spec)
sys.modules["edge_app"] = edge_app
_spec.loader.exec_module(edge_app)

_tab_odds, _tab_edge, _tab_meter = st.tabs(["🏏  Live Odds", "⚡  Edge", "📏  Meter"])

with _tab_odds:
    live_dashboard._run(configure_page=False)

with _tab_edge:
    edge_app.render(configure_page=False)

with _tab_meter:
    meter_tab.render()
