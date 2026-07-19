"""
live_dashboard.py  —  Live Cricket Odds Dashboard (Streamlit)

• Dropdown  : auto-discovers live/upcoming cricket from SkyExch at startup.
              Falls back to config.py MATCHES if discovery is empty.
              Select a match → all scrapers switch instantly.
• Browsers  : exactly 4 (one per site) + a short-lived discovery pass.
• Table     : Excel-style grid — YES(norm) / NO(norm) per site column.
• Score bar : live innings score + current batsmen/bowler via Sportradar API.
• Toss bar  : countdown to toss (start_time − 30 min).
• Auto-refresh every 8 s.

Run:  streamlit run live_dashboard.py
"""
from __future__ import annotations

import asyncio
import json
import re
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Optional

import os as _os
from loguru import logger
logger.remove()
_LOG_FILE = _os.path.join(_os.path.dirname(_os.path.abspath(__file__)), "live_dashboard.log")
logger.add(_LOG_FILE, level="DEBUG", rotation="10 MB", enqueue=True)
logger.info("Dashboard module loaded — log path: {}", _LOG_FILE)

import streamlit as st
from playwright.async_api import async_playwright
from playwright_stealth import Stealth

from config import MATCHES, HEADLESS, MANUAL_LOGIN, MANUAL_LOGIN_TIMEOUT_S, SKYEXCH_CREDS
from models import MarketOdds, RunnerOdds, SiteSnapshot
from scrapers.skyexch     import SkyExchScraper, SkyExchPremScraper
from scrapers.tomexch     import TomExchScraper
from scrapers.luckyexch   import LuckyExchScraper
from scrapers.peach       import PeachScraper

# Cross-app live channel (data/live/) — the edge-analysis tool (newdash) reads the
# raw-odds export and writes the match-request file here. Apps never reach into a
# sibling app's folder; they meet in data/live/ via cricketlib.paths.
from cricketlib.paths import LIVE, STATE
_LIVE_ODDS     = LIVE / "live_odds.json"
_MATCH_REQUEST = LIVE / "match_request.json"

# ── Standalone-engine mode ────────────────────────────────────────────────────
# Run head-less via engine.py (ODDS_STANDALONE=1): the scraper stack + live-data server
# + export writer run in a PLAIN process with NO Streamlit and NO browser to bootstrap, so
# a restart self-heals. In that mode _get_G() must use a plain process global — Streamlit
# re-executes this whole module on every rerun, which would reset a module global, so under
# Streamlit we still use st.cache_resource (see _get_G).
STANDALONE_MODE = _os.environ.get("ODDS_STANDALONE") == "1"
_G_SINGLETON = None                       # shared state singleton when STANDALONE_MODE

# ── Embedded mode ─────────────────────────────────────────────────────────────
# Set by the merged dashboard (apps/dashboard/app.py), which renders this app inside a
# tab: it owns st.set_page_config and calls _run(configure_page=False) itself, so the
# import-time _run() at the bottom of this file must NOT fire.
#
# Deliberately NOT reusing ODDS_STANDALONE: that flag also switches _get_G() to a plain
# module global, which is wrong here. Embedded still runs under Streamlit, so shared state
# must stay in st.cache_resource or every rerun would reset the scraper stack.
EMBEDDED_MODE = _os.environ.get("ODDS_EMBED") == "1"

# Cross-process single-owner lock: only ONE scraper stack (+ export writer + 8765 server)
# may run at a time — the engine OR a Streamlit session, whichever claims it first. A second
# starter sees the fresh heartbeat and stays a viewer; a stale lock (owner died) is taken
# over automatically, so the whole system self-heals with no manual coordination.
_OWNER_LOCK = STATE / "scraper_owner.json"
_OWNER_TTL  = 15.0                         # lock older than this => previous owner is gone
_OWN_PID    = _os.getpid()


def _owner_status() -> str:
    """'me' | 'other' | 'free' — who owns the single scraper stack now (cross-process)."""
    try:
        d = json.loads(_OWNER_LOCK.read_text(encoding="utf-8"))
    except Exception:
        return "free"
    if time.time() - float(d.get("ts", 0)) > _OWNER_TTL:
        return "free"                      # heartbeat stale -> previous owner gone
    return "me" if d.get("pid") == _OWN_PID else "other"


def _write_owner() -> None:
    _OWNER_LOCK.parent.mkdir(parents=True, exist_ok=True)
    _tmp = _OWNER_LOCK.with_name(_OWNER_LOCK.name + ".tmp")
    _tmp.write_text(json.dumps({"pid": _OWN_PID, "ts": time.time()}), encoding="utf-8")
    _tmp.replace(_OWNER_LOCK)


def _claim_owner() -> bool:
    """Become the owner unless another live process already is. True if we now own it."""
    if _owner_status() == "other":
        return False
    try:
        _write_owner()
        time.sleep(0.05)
        return _owner_status() == "me"     # re-read to settle a simultaneous claim
    except Exception:
        return False


def _heartbeat_owner() -> None:
    """Owner keeps its lock warm so peers see it alive (called every export cycle)."""
    try:
        if _owner_status() != "other":
            _write_owner()
    except Exception:
        pass

# Per-book freeze detection for the 8530 export. A book whose merged odds STOP changing
# while other books keep moving has a frozen/disconnected tab (its live socket stalled) —
# its values are stale (e.g. SkyExch stuck at 24 while Peach/Tom move to 36/37). We flag
# such books as stale_sites so the consumer (edge_dashboard) can drop them.
_PREV_SITE_CELLS: dict = {}     # site -> {base: value_signature}
_SITE_CHANGE_TS:  dict = {}     # site -> ts of last change to any of its cells
_SITE_RELOAD_TS:  dict = {}     # site -> ts we last force-reloaded it (cooldown)
_FREEZE_SECS = 25.0            # frozen if no change this long while a peer changed more recently
_RELOAD_COOLDOWN = 60.0        # don't force-reload the same frozen tab more than once per minute
_EXPORT_LAST_MATCH = None      # last active-match name the export writer saw (reset freeze on switch)
# Per-CELL freshness (finer than the per-book freeze above): a single runner that stops
# changing while OTHER runners on the same book keep moving has settled/suspended (dismissed
# player, closed market). We stamp each cell's lag-behind-its-book into the export so the
# consumer drops laggy cells from arb/value detection.
_CELL_PREV:      dict = {}     # (site, base) -> last value signature
_CELL_CHANGE_TS: dict = {}     # (site, base) -> ts of last change to that cell

# ── Constants ─────────────────────────────────────────────────────────────────
POLL_INTERVAL = 2        # heartbeat fallback (seconds); MutationObserver fires faster
SETUP_RETRY   = 30
REFRESH_SECS  = 0.5      # live HTML rebuild + browser poll interval (seconds).
                         # Drives how fast the score/odds bar reflects new data;
                         # the Sportradar feed itself fires sub-second.

# Chrome launch args. The throttling flags are essential for tab pooling: only one
# tab per browser is "foreground", and Chrome throttles JS timers / requestAnimation-
# Frame / change-detection in the others. SPA exchanges (LuckyExch is Angular) then
# stop updating their DOM, so the scraper reads frozen/stale odds. These flags keep
# every tab running full-speed so background match tabs stay live.
_CHROME_ARGS = [
    "--disable-blink-features=AutomationControlled",
    "--disable-background-timer-throttling",
    "--disable-backgrounding-occluded-windows",
    "--disable-renderer-backgrounding",
]

SITE_ORDER  = ["Peach", "SkyExch", "SkyExch(Prem)", "TomExch", "LuckyExch"]
COL_KEYS    = ["Peach", "SkyExch", "SkyExch(Prem)", "TomExch", "LuckyExch"]
COL_DISPLAY = {
    "Peach":         "Peachexch",
    "SkyExch":       "Skyexchange",
    "SkyExch(Prem)": "Sky Premium",
    "TomExch":       "Tomexch",
    "LuckyExch":     "Luckyexch",
}

SCRAPERS = {
    "Peach":         PeachScraper(),
    "SkyExch":       SkyExchScraper(),
    "SkyExch(Prem)": SkyExchPremScraper(),
    "TomExch":       TomExchScraper(),
    "LuckyExch":     LuckyExchScraper(),
}

_stealth = Stealth()

# ── MutationObserver: CSS targets per site ────────────────────────────────────
# Watch only the relevant DOM subtrees — avoids triggering on unrelated page noise.
_OBSERVER_TARGETS: dict[str, str] = {
    "SkyExch":        "#fancyBetMarketList, #fullMarketBoard, #bookMakerMarketList, #sportsBookWrap",
    "SkyExch(Prem)":  "#sportsBookWrap",
    "TomExch":        ".line-market.fancy-bookmaker-market",
    "LuckyExch":    "market.list-item",
    # Peach has no in-dashboard browser — odds arrive via HTTP from peach_agent.py
}

# Injected once per page-load; calls window.__oddsReady() with 150 ms debounce.
# Guard flag (window.__oddsObserverActive) prevents double-injection on same page.
_INJECT_OBSERVER_JS = """
(selector) => {
    if (window.__oddsObserverActive) return 'already';
    window.__oddsObserverActive = true;
    let t = null;
    const fire = () => {
        clearTimeout(t);
        t = setTimeout(() => {
            if (typeof window.__oddsReady === 'function') window.__oddsReady();
        }, 150);
    };
    const opts = {
        childList: true, subtree: true, characterData: true,
        attributes: true, attributeFilter: ['fullmarketodds', 'class', 'style'],
    };
    const obs   = new MutationObserver(fire);
    const nodes = selector ? document.querySelectorAll(selector) : [];
    if (nodes.length) {
        nodes.forEach(n => obs.observe(n, opts));
        return 'ok:' + nodes.length;
    }
    obs.observe(document.body, opts);   // fallback: watch whole body
    return 'ok:body';
}
"""

PLAYER_KW: dict[str, str] = {
    # SRH players
    "head": "Travis Head", "abhishek": "Abhishek Sharma",
    "klaasen": "Heinrich Klaasen", "markram": "Aiden Markram",
    "brook": "Harry Brook", "shaheen": "Shaheen Afridi",
    "cummins": "Pat Cummins", "nitish": "Nitish Reddy",
    # RR players
    "samson": "Sanju Samson", "jaiswal": "Yashasvi Jaiswal",
    "buttler": "Jos Buttler", "parag": "Riyan Parag",
    "sooryavanshi": "V Sooryavanshi", "suryavanshi": "V Sooryavanshi",
    "boult": "Trent Boult", "ashwin": "Ravichandran Ashwin",
    "sandeep": "Sandeep Sharma",
    # Other common players
    "kohli": "Virat Kohli", "gill": "Shubman Gill",
    "sudharsan": "Sai Sudharsan", "salt": "Phil Salt",
    "rohit": "Rohit Sharma", "dhoni": "MS Dhoni", "pandya": "Hardik Pandya",
    "pant": "Rishabh Pant", "iyer": "Shreyas Iyer",
    "jadeja": "Ravindra Jadeja", "bumrah": "Jasprit Bumrah",
    "rashid": "Rashid Khan", "rabada": "Kagiso Rabada",
    "hazlewood": "Josh Hazlewood", "nair": "Karun Nair",
    "rahul": "KL Rahul", "kl rahul": "KL Rahul",
    "warner": "David Warner", "stokes": "Ben Stokes",
    "root": "Joe Root", "bairstow": "Jonny Bairstow",
    "williamson": "Kane Williamson", "conway": "Devon Conway",
    "southee": "Tim Southee", "boult": "Trent Boult",
    # India Test squad
    "jurel": "Dhruv Jurel", "jaiswal": "Yashasvi Jaiswal",
    "sarfaraz": "Sarfaraz Khan", "shami": "Mohammed Shami",
    "siraj": "Mohammed Siraj", "sundar": "Washington Sundar",
    "akash": "Akash Deep", "kuldeep": "Kuldeep Yadav",
    "prasidh": "Prasidh Krishna",
    # Afghanistan squad
    "gurbaz": "Rahmanullah Gurbaz", "rahmat": "Rahmat Shah",
    "omarzai": "Azmatullah Omarzai", "nabi": "Mohammad Nabi",
    "ibrahim": "Ibrahim Zadran", "zadran": "Ibrahim Zadran",
    "ziaur": "Ziaur Rahman", "atal": "Sediqullah Atal",
    "hashmatullah": "Hashmatullah Shahidi",
    "shahidi": "Hashmatullah Shahidi",   # abbreviation used by Peach/Sky
    # England Women
    "hodge": "Danni Wyatt-Hodge", "wyatt": "Danni Wyatt-Hodge",
    # India Women
    "ghosh": "Richa Ghosh", "yadav": "Radha Yadav",
}

# Multi-word national team names that could look like a "Firstname Lastname" player pattern.
# Used in _base() to avoid mis-converting "New Zealand total" → player run.
_MULTI_WORD_TEAMS = frozenset({
    'new zealand', 'south africa', 'west indies', 'sri lanka',
    'new south wales', 'northern districts',
})

# Words that cannot be part of a player name — used by the 2-word normaliser (step 6h)
# to avoid treating "45 Over", "Total Run", etc. as player names.
_NAME_SPORT_WORDS = frozenset({
    'over', 'run', 'wkt', 'ball', 'inn', 'inning', 'innings', 'total', 'match',
    'team', 'score', 'wicket', 'session', 'bhav', 'adv', 'only', 'valid',
    'fall', 'pship', 'partnership', 'lambi',
})

_ALIASES_PATH  = Path(__file__).parent / "player_aliases.json"
_aliases_cache: dict = {}
_aliases_mtime: float = 0.0


def _get_aliases() -> dict:
    global _aliases_cache, _aliases_mtime
    try:
        mt = _ALIASES_PATH.stat().st_mtime
        if mt != _aliases_mtime:
            raw = json.loads(_ALIASES_PATH.read_text(encoding="utf-8"))
            _aliases_cache = {
                k.strip().lower(): v.strip().lower()
                for k, v in raw.items()
                if not k.startswith("_") and isinstance(v, str)
            }
            _aliases_mtime = mt
            logger.info(f"Loaded {len(_aliases_cache)} player aliases")
    except FileNotFoundError:
        _aliases_cache = {}
    except Exception as e:
        logger.warning(f"player_aliases.json load error: {e}")
    return _aliases_cache


def _save_alias(from_name: str, to_key: str) -> None:
    global _aliases_mtime
    try:
        existing: dict = {}
        if _ALIASES_PATH.exists():
            existing = json.loads(_ALIASES_PATH.read_text(encoding="utf-8"))
        existing[from_name.strip().lower()] = to_key.strip().lower()
        _ALIASES_PATH.write_text(
            json.dumps(existing, indent=2, ensure_ascii=False),
            encoding="utf-8",
        )
        _aliases_mtime = 0.0
        logger.info(f"Saved alias: {from_name!r} -> {to_key!r}")
    except Exception as e:
        logger.warning(f"Could not save alias: {e}")


# Sportradar live roster: first_name_lower → canonical_surname_lower
# Populated from match_timeline events; cleared on match switch.
# Used by _base() step 4g to auto-resolve first-name-only exchange runners.
_sr_roster: dict[str, str] = {}


def _register_sr_player(raw_name: str) -> None:
    """Parse a Sportradar player name and register first→surname in _sr_roster.

    Handles "Firstname Surname", "Surname, Firstname", and hyphenated surnames.
    Also registers the canonical key into PLAYER_KW in-memory so _pretty_label
    and _section work without a code change.
    """
    if not raw_name:
        return
    name = raw_name.strip()
    if "," in name:
        sur, fst = name.split(",", 1)
        sur, fst = sur.strip(), fst.strip()
    else:
        parts = name.split()
        if len(parts) < 2:
            return
        fst = parts[0]
        sur = parts[-1]
    fst_key = fst.lower()
    sur_key = sur.lower()
    # For hyphenated surnames use the last segment as the canonical key
    # (e.g. "Wyatt-Hodge" → "hodge") so it matches exchange dedup (step 6i).
    canonical = sur_key.split("-")[-1] if "-" in sur_key else sur_key
    if not fst_key or not canonical or fst_key == canonical:
        return
    if fst_key not in _sr_roster:
        _sr_roster[fst_key] = canonical
        logger.debug(f"[SR-roster] {fst_key!r} → {canonical!r}  (from {name!r})")
    # Also seed PLAYER_KW in-memory so _pretty_label shows the full name
    if canonical not in PLAYER_KW:
        full_display = fst + " " + sur
        PLAYER_KW[canonical] = full_display
        logger.debug(f"[SR-roster] PLAYER_KW[{canonical!r}] = {full_display!r}")


# ── Shared state ──────────────────────────────────────────────────────────────
@dataclass
class SiteState:
    snapshot:     object             = None
    status:       str                = "waiting..."
    last_updated: Optional[datetime] = None
    error:        str                = ""
    poll_count:   int                = 0
    setup_done:   bool               = False


class _SharedState:
    """Single object cached by st.cache_resource so it survives every Streamlit rerun."""
    def __init__(self):
        self.site_states:       dict[str, SiteState] = {n: SiteState() for n in SITE_ORDER}
        # Matches found by individual scrapers during navigation (supplements SkyExch discovery)
        self.scraper_found:     dict[str, list[str]]  = {}  # site → [match_name, ...]
        self.active_match:      dict  = MATCHES[0] if MATCHES else {}
        self.match_version:     int   = 0
        self.match_lock               = threading.Lock()
        self.bg_lock                  = threading.Lock()
        self.live_score:        Optional[dict] = None   # populated by SkyExch poll
        self.batters_seen:      dict[str, str] = {}    # surname[:10] → "Firstname Lastname" (official scorecard name)
        # Toss + playing XI, parsed from the Sportradar gismo/match_info feed
        # (the page already fetches it). {toss_winner, elected, bat_first, lineups:{home,away}}.
        self.match_info:        Optional[dict] = None
        # ── auto-discovered cricket matches ──────────────────────────────────
        self.discovered:        list[dict] = []          # [{name,eventId,marketId,openDate,urls}]
        self.discovery_ts:      Optional[datetime] = None
        self.discovery_status:  str = "pending"          # "pending" | "ok" | "error: ..."
        # ── tab pool: user-selected matches to pre-load ───────────────────────
        self.selected_matches:  list[dict] = []          # matches user checked for pre-loading
        self.pool_lock                = threading.Lock()
        # site → {match_name → "loading…"|"ready"|"err:…"}
        self.tab_pool_status:   dict[str, dict[str, str]] = {n: {} for n in SCRAPERS}
        # ── forced re-open: close active tab so it re-navigates with updated URL ──
        self.site_force_reopen: set  = set()  # site names; cleared as each site processes it


@st.cache_resource
def _get_G_cached() -> _SharedState:
    """Streamlit path: cached so the singleton survives every rerun (a module global would
    reset, because Streamlit re-executes this module top-to-bottom on each interaction)."""
    return _SharedState()


def _get_G() -> _SharedState:
    """The shared state singleton. Standalone engine uses a plain process global (no
    Streamlit runtime exists); under Streamlit we must use st.cache_resource."""
    if STANDALONE_MODE:
        global _G_SINGLETON
        if _G_SINGLETON is None:
            _G_SINGLETON = _SharedState()
        return _G_SINGLETON
    return _get_G_cached()


def _ensure_pool_attrs(g: _SharedState) -> None:
    """Add tab-pool fields to a cached _SharedState that pre-dates this feature."""
    if not hasattr(g, 'selected_matches'):
        g.selected_matches = []
    if not hasattr(g, 'pool_lock'):
        g.pool_lock = threading.Lock()
    if not hasattr(g, 'tab_pool_status'):
        g.tab_pool_status = {n: {} for n in SCRAPERS}
    if not hasattr(g, 'site_force_reopen'):
        g.site_force_reopen = set()


def _find_match_for_pool(name: str) -> Optional[dict]:
    """Return a fully-URL-populated match dict for `name`, or None."""
    g = _get_G()
    candidates = [g.active_match] + g.discovered + list(g.selected_matches)
    for m in candidates:
        if m.get("name") == name:
            m = dict(m)
            if not m.get("urls"):
                m["urls"] = _build_match_urls(m)
            return m
    return None


def set_active_match(match: dict) -> None:
    g = _get_G()
    with g.match_lock:
        g.active_match   = dict(match)
        g.match_version += 1
    for ss in g.site_states.values():
        ss.snapshot = None;  ss.status = "switching..."
        ss.poll_count = 0;   ss.setup_done = False;  ss.error = ""
    g.live_score    = None
    g.batters_seen  = {}
    g.match_info    = None
    logger.info(f"Match switched → {match.get('name','?')}")


# ── URL builder ───────────────────────────────────────────────────────────────
_SKY_BASE = SKYEXCH_CREDS["base_url"]

def _make_urls(event_id: str, market_id: str, all_event_id: str | None = None) -> dict[str, str]:
    """Construct market URLs for all 4 exchanges from a shared event ID."""
    if not event_id:
        return {}

    urls = {
        # Peach (peachexch.com) — agent discovers the match by name from home.
        # Pass base URL; the agent will navigate by name match.
        "Peach": "https://peachexch.com",
        "TomExch":     f"https://www.tomexch.com/sports/eventmarkets/{event_id}",
        "LuckyExch":   f"https://www.luckyexch.io/sport/4/e/{event_id}",
    }
    sky_url = (
        f"{_SKY_BASE}/exchange/member/fullMarket?eventType=4&eventId={event_id}&marketId={market_id}"
        if market_id else ""
    )
    urls["SkyExch"]       = sky_url
    urls["SkyExch(Prem)"] = sky_url   # same page, premium tab opened by scraper
    return urls


def _build_match_urls(match: dict) -> dict[str, str]:
    """Fill in missing URLs from eventId/marketId config fields."""
    urls = dict(match.get("urls", {}) or {})
    event_id = str(match.get("eventId", "")).strip()
    market_id = str(match.get("marketId", "")).strip()
    all_event_id = str(match.get("allEventId", "")).strip() or None

    if event_id:
        urls.setdefault("TomExch", f"https://www.tomexch.com/sports/eventmarkets/{event_id}")
        urls.setdefault("LuckyExch", f"https://www.luckyexch.io/sport/4/e/{event_id}")
        # SkyExch requires both eventId and marketId for the fullMarket URL.
        if market_id:
            _sky_url = f"{_SKY_BASE}/exchange/member/fullMarket?eventType=4&eventId={event_id}&marketId={market_id}"
            urls.setdefault("SkyExch", _sky_url)
            urls.setdefault("SkyExch(Prem)", _sky_url)  # same page, premium tab opened by scraper
    return urls


# ── Discovery JS — extracts cricket match links from the SkyExch listing page ─
_DISCOVER_JS = """
() => {
    const seen   = new Set();
    const result = [];
    document.querySelectorAll('a[href*="fullMarket"]').forEach(a => {
        const href = a.href || '';
        if (!href.includes('eventType=4')) return;
        const mEid = href.match(/eventId=(\\d+)/);
        const mMid = href.match(/marketId=([\\d.]+)/);
        if (!mEid) return;
        const eid = mEid[1];
        if (seen.has(eid) || parseInt(eid) <= 0) return;
        seen.add(eid);

        // ── Extract match name cleanly ──────────────────────────────────────
        let name = '';

        // 1. Try title / aria-label on the link itself
        name = (a.getAttribute('title') || a.getAttribute('aria-label') || '').trim();

        // 2. Try to find team name elements near the link
        if (!name || name.length < 4) {
            const row = a.closest('tr,li,[class*="event"],[class*="match"],[class*="Event"],[class*="Match"]') || a.parentElement;
            if (row) {
                const teamEls = row.querySelectorAll('[class*="team"],[class*="Team"],[class*="runner"],[class*="name"],[class*="Name"]');
                const teams = [];
                teamEls.forEach(el => {
                    const t = el.textContent.trim().replace(/\\s+/g, ' ');
                    if (t && t.length > 1 && t.length < 40 && !teams.includes(t)) teams.push(t);
                });
                if (teams.length >= 2) name = teams[0] + ' v ' + teams[teams.length - 1];
            }
        }

        // 3. Walk up DOM for textContent, then normalize spacing around v
        if (!name || name.length < 4) {
            let el = a.parentElement;
            for (let i = 0; i < 8 && el; i++, el = el.parentElement) {
                const t = el.textContent.trim().replace(/\\s+/g, ' ');
                if (t.length > 5 && t.length < 120) { name = t; break; }
            }
        }

        // 4. Fix missing spaces around "v": "TeamAvTeamB" → "TeamA v TeamB"
        name = name.replace(/([a-zA-Z])v([A-Z])/g, '$1 v $2');
        name = name.replace(/\\s+v\\s+/g, ' v ');
        name = name.replace(/\\s+/g, ' ').trim();

        if (!name) name = a.textContent.trim() || 'Unknown';

        // Time/date near the link
        const row2 = a.closest('tr,li,[class*="event"],[class*="match"]') || a.parentElement;
        const timeEl = row2 && row2.querySelector('[class*="time"],[class*="date"],[class*="Time"],[class*="Date"]');
        const time   = (timeEl ? timeEl.textContent.trim() : '').slice(0, 25);

        result.push({
            eventId:  eid,
            marketId: mMid ? mMid[1] : '',
            name:     name.slice(0, 80),
            time:     time,
        });
    });
    return result;
}
"""

# ── Score extraction JS (SkyExch DOM) ─────────────────────────────────────────
# The #cricketScoreBoard table is hidden (display:none) until SkyExch's Angular
# controller receives score data via WebSocket.  When populated, these IDs hold:
#   #teamHome      → home team name   (e.g. "Hampshire")
#   #teamAway      → away team name   (e.g. "Essex")
#   #description   → match status text (e.g. "1st Innings" or "Hampshire won by…")
#   #currentDay    → day/time string
#   inningsBox1..N → score boxes; runsHome / runsAway <span> hold  "145/4 (22.0 Ov)"
_SCORE_JS = """
() => {
    const board = document.getElementById('cricketScoreBoard');
    if (!board || board.style.display === 'none') return null;

    const teamHome = (document.getElementById('teamHome')?.innerText || '').trim();
    const teamAway = (document.getElementById('teamAway')?.innerText || '').trim();
    // Still placeholder — WebSocket hasn't delivered data yet
    if (!teamHome || teamHome === 'HOME') return null;

    const desc = (document.getElementById('description')?.innerText || '').trim();
    const day  = (document.getElementById('currentDay')?.innerText  || '').trim();

    const innings = [];
    document.querySelectorAll('td[id^="inningsBox"]').forEach(box => {
        if (box.id === 'inningsBoxTemplate') return;
        const rh  = (box.querySelector('#runsHome span')?.innerText || '').trim();
        const ra  = (box.querySelector('#runsAway span')?.innerText || '').trim();
        const idx = (box.querySelector('#inningsIndex')?.innerText || '').trim();
        if (rh || ra) innings.push({idx, runsHome: rh, runsAway: ra});
    });

    return {teamHome, teamAway, description: desc, day, innings};
}
"""


# ── Normalization helpers ─────────────────────────────────────────────────────
def _rates(name: str) -> tuple[float, float]:
    m = re.search(r'\[y:([\d.]+)/n:([\d.]+)\]', name)
    if m:
        return float(m.group(1)), float(m.group(2))
    # ALLExchange format: "Name(backRate/layRate)"  e.g. "V Kohli Runs(90/110)" or "(90.5/110.0)"
    m = re.search(r'\(([\d.]+)/([\d.]+)\)\s*$', name)
    if m:
        return float(m.group(1)), float(m.group(2))
    return 100.0, 100.0

def _prem_odds(name: str) -> tuple[Optional[float], Optional[float]]:
    mo = re.search(r'o:[\d.]+@([\d.]+)', name)
    mu = re.search(r'u:[\d.]+@([\d.]+)', name)
    return (float(mo.group(1)) if mo else None,
            float(mu.group(1)) if mu else None)

def _peach_waf_remaining() -> float:
    """Seconds left on Peach's PERSISTED WAF cooldown (0.0 when clear). Import lazily and never
    raise: a missing helper must not take the whole site loop down."""
    try:
        from scrapers.peach import waf_cooldown_remaining
        return waf_cooldown_remaining()
    except Exception:
        return 0.0


def _peach_waf_set(reason: str) -> None:
    try:
        from scrapers.peach import set_waf_cooldown
        set_waf_cooldown(reason=reason)
    except Exception:
        pass


def _peach_waf_present() -> bool:
    try:
        from scrapers.peach import waf_cooldown_present
        return waf_cooldown_present()
    except Exception:
        return False


def _peach_cached_eid(match_name: str):
    """Peach's own game-details eid for this match from the cache, or None. Read-only, never
    raises. Used to decide whether opening a Peach tab needs a WAF-prone home GET."""
    try:
        from scrapers.peach import _eid_from_cache
        return _eid_from_cache(match_name)
    except Exception:
        return None


def _peach_select_origin() -> str:
    """Point the Peach scraper at the best origin (first with a clear WAF cooldown) and return it.
    Never raises — on any error the current origin stands."""
    try:
        from scrapers.peach import select_origin
        return select_origin()
    except Exception:
        return ""


def _peach_not_on_platform(match_name: str) -> bool:
    """True if this match was recently confirmed absent from Peach's game list. Never raises."""
    try:
        from scrapers.peach import is_not_on_platform
        return is_not_on_platform(match_name)
    except Exception:
        return False


def _peach_waf_clear() -> None:
    try:
        from scrapers.peach import clear_waf_cooldown
        clear_waf_cooldown()
    except Exception:
        pass


_PREM_INNINGS_RE = re.compile(r'^\s*(\d+)\s*(?:st|nd|rd|th)\s+innings?\b', re.I)


def _prem_innings(name: str) -> Optional[int]:
    """Which innings a SkyExch Premium market belongs to, from its own market name.

    Premium names carry the innings explicitly — "1st innings - Salt, Phil total",
    "2nd innings over 9 - India total" — but every normaliser below strips that prefix
    before a key is built, so by export time a 1st-innings market and a 2nd-innings one
    are indistinguishable. Read it here, while it still exists. None = untagged (match
    odds, tied match, etc.), which must never be dropped.
    """
    m = _PREM_INNINGS_RE.match(name or "")
    return int(m.group(1)) if m else None


def _prem_innings_is_stale(name: str, live_score: Optional[dict]) -> bool:
    """True when this premium market belongs to an innings that is already OVER.

    THE SETTLED-MARKET TRAP. The premium book does not retire its markets when an innings
    ends: 30 minutes into India's chase it was still publishing "1st innings - Salt, Phil
    total: over 42.5" for a batter whose score had been final since the interval. Paired
    against any session book still showing the same stale line, the detector computes a
    fat, perfectly stable "arb" on a market whose outcome is already known and which no
    one can trade. On 2026-07-09 that produced 9 of 21 shadow arbs and +182.9 of +388.1
    net — 47% of the night's P&L, all of it phantom.

    Freshness gates cannot catch this. CELL_FRESH_S asks "did the price change recently?"
    and a settled market's price NEVER changes, so it reads as maximally fresh. BOOK_FRESH_S
    asks "is the book still scraping?" and it is — it is simply serving a dead market. The
    only signal that distinguishes the two is which innings the market belongs to, and the
    premium book states it outright.

    Fail-OPEN by design: if we cannot read the innings from the name, or Sportradar has not
    told us the current innings yet, keep the quote. A missing signal must never silently
    delete real markets — that would trade a fabrication bug for a detection outage.
    """
    mkt_inn = _prem_innings(name)
    if mkt_inn is None:
        return False                       # untagged market — not ours to judge
    cur_inn = (live_score or {}).get("inning")
    try:
        cur_inn = int(cur_inn)
    except (TypeError, ValueError):
        return False                       # innings unknown — keep the quote
    if cur_inn <= 0:
        return False
    return mkt_inn < cur_inn               # strictly past innings => settled


def norm(line: Optional[float], rate: float) -> Optional[float]:
    if line is None:
        return None
    # When rate != 100 the site displays the payout rate (e.g. 90/110) in its
    # YES/NO buttons — return that directly so the dashboard matches the site.
    # At standard rate (100) return the session line instead.
    if rate != 100.0:
        return round(rate, 1)
    return round(line, 1)

def _base(name: str) -> str:
    n = name
    # 0. Premium line disambiguation: for "[o:LINE@ODDS/u:LINE@ODDS]" suffix,
    #    extract LINE and defer appending until AFTER step 4c name-reversal.
    #    Appending before 4c caused 4c to greedily capture "rahmat total" instead
    #    of just "rahmat" from "Shah, Rahmat total 62.5".
    _pm_line = re.search(r'\[o:([\d.]+)@[\d.]+/u:[\d.]+@[\d.]+\]$', n)
    _deferred_line: Optional[str] = None
    if _pm_line:
        _line_str = _pm_line.group(1)
        _name_part = n[:_pm_line.start()].strip()
        if not re.search(r'\b' + re.escape(_line_str) + r'\b', _name_part):
            _deferred_line = _line_str   # will be appended after step 4d
    # 1. Strip rate suffix  [y:90/n:110]  or  [o:LINE@ODDS/u:LINE@ODDS]
    n = re.sub(r'\s*\[.*?\]$', '', n)
    # 1b. Strip ALLExchange rate suffix  (90/110) or (90.5/110.0)
    n = re.sub(r'\([\d.]+/[\d.]+\)\s*$', '', n)
    # 1c. Strip test-match innings marker "(1)" or "(2)" at end
    n = re.sub(r'\s*\(\d\)\s*$', '', n)
    # 1d. Strip gender/format markers: "(W)" women, "(M)" men
    n = re.sub(r'\s*\([WMwm]\)\s*$', '', n)
    # 2. Strip TomExch/ALLExch style  (SRH vs RR)adv
    n = re.sub(r'\s*\([^)]*\)\s*adv\s*$', '', n, flags=re.I)
    # 3. Strip SkyExch suffixes in order (most specific first)
    n = re.sub(r'\s+open\s+valid\s*$', '', n, flags=re.I)   # "Open Valid"
    n = re.sub(r'\s+valid\s*$',        '', n, flags=re.I)   # "Valid"
    n = re.sub(r'\s+bhav\s*$',         '', n, flags=re.I)   # "Bhav" binary market
    n = re.sub(r'\s+adv\s*$',          '', n, flags=re.I)   # "Adv"
    n = re.sub(r'\s+open\s*$',         '', n, flags=re.I)   # "Open"
    # 4. Strip team abbreviation at end — IPL teams + English county codes (e.g. "Ken" for Kent,
    #    "Wor" for Worcestershire) that Peach appends to player runner names.
    n = re.sub(
        r'\s*(GT|RCB|MI|CSK|DC|KKR|SRH|PBKS|LSG|RR'
        r'|Kent|Ken|Essex|Ess|Hampshire|Ham|Hants|Surrey|Sur|Sussex|Sus|Ssx'
        r'|Yorkshire|Yor|Lancashire|Lan|Warwickshire|War|Nott(?:inghamshire)?'
        r'|Durham|Dur|Glamorgan|Gla|Gloucestershire|Glo|Northants|Nor'
        r'|Leicestershire|Lei|Derbyshire|Der|Middlesex|Mid|Somerset|Som|Worcestershire|Wor)'
        r'\s*\.?\s*$', '', n, flags=re.I,
    )
    # Pre-4c: protect "to sco(re) N" with a sentinel so step 4c can't swallow it
    #   "Gurbaz, Rahmanullah to sco 25" → step 4c reverses name, step 5 resolves it,
    #   then sentinel is restored as "N run" after long-name mapping.
    n = re.sub(r'\bto\s+sco(?:re)?\s+(\d+)(?:\s*runs?)?\b', r'__SC__\1', n, flags=re.I)
    n = re.sub(r'\bto\s+sco(?:re)?\b', '__SC__', n, flags=re.I)
    n = re.sub(r'\s+', ' ', n).strip().lower()
    # 3a. Strip trailing punctuation — "Josh Inglis." → "Josh Inglis"
    n = re.sub(r'[.,]+$', '', n).strip()
    # 3a2. Normalise concatenated women's team code "indw" → "ind w" so it matches
    #      the spaced "Ind W" form Peach/TomExch use. This converges SPELLING
    #      variants of the same team (SkyExch writes "Indw", others "Ind W")
    #      without removing the team — so over-session / team-total rows for one
    #      team merge across sites, while genuinely different teams
    #      ("45 over afg" vs "45 over ind") stay distinct. \b anchoring leaves
    #      ordinary words ("winner", "india") untouched.
    n = re.sub(
        r'\b(aus|ind|afg|pak|eng|nz|nzl|rsa|sa|wi|sl|ban|zim|ire|uae|ned|sco|hkg|mne)w\b',
        r'\1 w', n,
    )
    # 3b. Strip trailing country/team code from player names AND wicket markets.
    #     Guard: skip when the name contains session keywords (over, ball, inn)
    #     so "45 Over AFG" stays "45 Over AFG" (team needed for row identity).
    #     Wicket markets are NOT guarded: county codes are already stripped in
    #     step 4 ("4 Wicket Kent" → "4 wkt"), so country codes must strip too —
    #     otherwise "1st Wkt AFG" → "1 wkt afg" never merges with another
    #     site's "Fall of 1st Wkt" → "1 wkt" and shows as a duplicate row.
    if not any(w in n for w in ('over', 'ball', 'inn')):
        n = re.sub(r'\s+\b(aus|ind|afg|pak|eng|nzl?|sa|wi|sl|ban|zim|ire|uae|ned|sco|hkg|mne)\b$', '', n).strip()
    # 3c. Normalise "X.Surname" / "X. Surname" initial-with-period → "X Surname"
    n = re.sub(r'\b([a-z])\.\s*([a-z])', r'\1 \2', n)
    # 4b. SkyExch Premium: "Nth innings over N - Team total" → "N over"
    #     e.g. "1st innings over 27 - India total" → "27 over"
    _pm_over = re.match(
        r'^(?:\d+(?:st|nd|rd|th)\s+)?innings?\s+over\s+(\d+(?:\.\d+)?)\s*[-–]',
        n, re.I,
    )
    if _pm_over:
        n = _pm_over.group(1) + ' over'
    else:
        # 4c. Reverse "Lastname, Firstname" format used in SkyExch Premium
        #     "rahul, kl" → "kl rahul"   then step 5 maps to canonical keyword
        #     (?!total\b) prevents greedily swallowing "total" into the first name,
        #     which would break "Shah, Rahmat total" → "rahmat total shah" instead of
        #     the correct "rahmat shah total".
        n = re.sub(
            r'\b([a-z]{2,}),\s*([a-z][a-z.]*(?:\s+(?!total\b|run\b|bhav\b)[a-z][a-z.]*)*)\b',
            r'\2 \1', n,
        )
        # 4d. Strip leading "Nth innings - " prefix (Premium market prefix with dash)
        #     "1st innings - kl rahul total" → "kl rahul total"
        #     Does NOT strip "1st innings total run" (no dash → left unchanged)
        n = re.sub(r'^(?:\d+\s*(?:st|nd|rd|th)?\s+)?innings?\s*[-–]\s*', '', n, flags=re.I)
        # Append deferred line number now (after name reversal, so 4c sees clean name)
        if _deferred_line is not None and _deferred_line not in n:
            n = n.rstrip() + ' ' + _deferred_line
    # 4e. Balls-faced market → "[Name] ball", normalised across every site/spelling.
    #     SkyExch  : "H M B Faced By S Verma INDW", "HMB Faced S Verma", "H.M.B …"
    #     Peach/Tom: "How Many Balls S Billings" / "S Billings How Many Balls"
    #     The acronym appears spaced ("h m b"), period-separated ("h.m.b") OR
    #     concatenated ("hmb"); "How Many Balls" is the long form. Collapse all of
    #     them to one sentinel, drop the "face(d)/by/balls" connective and the
    #     trailing team token (Sky appends "INDW"/"IND W"), leaving the player name
    #     so the same batter merges with Peach's Balls row instead of landing in Other.
    _hmb_marked = re.sub(r'\bh[\s.]*m[\s.]*b\b', ' \x00HMB\x00 ', n, flags=re.I)
    _hmb_marked = re.sub(r'\bhow\s+many\s+balls?\b', ' \x00HMB\x00 ', _hmb_marked, flags=re.I)
    if '\x00hmb\x00' in _hmb_marked.lower():
        _pp = re.sub(r'\x00hmb\x00', ' ', _hmb_marked, flags=re.I)
        # drop the connective words around the acronym
        _pp = re.sub(r'\b(face(?:d)?|by|balls?)\b', ' ', _pp, flags=re.I)
        # strip team/country token incl. women's "W" so same player merges cross-site
        _pp = re.sub(
            r'\b(?:aus|ind|afg|pak|eng|nz|nzl|rsa|sa|wi|sl|ban|zim|ire|uae|ned|sco|hkg|mne)'
            r'\s*w?\b', ' ', _pp, flags=re.I,
        )
        n = re.sub(r'\s+', ' ', _pp).strip() + ' ball'
    n = re.sub(r'\s+', ' ', n).strip()
    # 4f. User-defined player aliases (player_aliases.json, hot-reloaded on change)
    _al = _get_aliases()
    if _al:
        for _akey in sorted(_al, key=len, reverse=True):
            if _akey in n:
                _n2 = re.sub(r'\b' + re.escape(_akey) + r'\b', _al[_akey], n, flags=re.I)
                if _n2 != n:
                    n = re.sub(r'\s+', ' ', _n2).strip()
                    break
    # 4g. Sportradar first-name resolution: single first name → canonical surname.
    #     _sr_roster is populated live from match_timeline events; empty until
    #     Sportradar fires (typically ball 1–2 of each over).  Falls through
    #     harmlessly if the roster is empty or no match is found.
    if _sr_roster and ' ' not in n and n.isalpha() and n not in _al:
        _sr_sur = _sr_roster.get(n)
        if _sr_sur and _sr_sur != n:
            if n not in _al:
                _save_alias(n, _sr_sur)
            n = _sr_sur
    # 5. Long player name → canonical short form
    for long, short in [
        ("shubman gill",           "s gill"),
        ("sai sudharsan",          "s sudharsan"),
        ("virat kohli",            "v kohli"),
        ("travis head",            "t head"),
        ("abhishek sharma",        "abhishek"),
        ("yashasvi jaiswal",       "y jaiswal"),
        ("sanju samson",           "s samson"),
        ("riyan parag",            "r parag"),
        ("vaibhav suryavanshi",    "v sooryavanshi"),
        ("vaibhav sooryavanshi",   "v sooryavanshi"),
        ("heinrich klaasen",       "h klaasen"),
        ("aiden markram",          "a markram"),
        ("pat cummins",            "p cummins"),
        ("harry brook",            "h brook"),
        ("nitish reddy",           "nitish"),
        ("kl rahul",               "rahul"),
        ("lokesh rahul",           "rahul"),
        ("k l rahul",              "rahul"),
        ("david warner",           "warner"),
        ("ben stokes",             "stokes"),
        ("joe root",               "root"),
        ("jonny bairstow",         "bairstow"),
        ("kane williamson",        "williamson"),
        ("devon conway",           "conway"),
        # India Test squad
        ("dhruv jurel",            "jurel"),
        ("sarfaraz khan",          "sarfaraz"),
        ("mohammed shami",         "shami"),
        ("mohammed siraj",         "siraj"),
        ("washington sundar",      "sundar"),
        ("akash deep",             "akash"),
        ("kuldeep yadav",          "kuldeep"),
        ("prasidh krishna",        "prasidh"),
        # Afghanistan squad (after step 4c reverses "Lastname, Firstname")
        ("rahmanullah gurbaz",     "gurbaz"),
        ("rahmat shah",            "rahmat"),
        ("azmatullah omarzai",     "omarzai"),
        ("ibrahim zadran",         "ibrahim"),
        ("sediqullah atal",        "atal"),
        ("hashmatullah shahidi",   "hashmatullah"),
        ("ziaur rahman",           "ziaur"),
    ]:
        n = re.sub(rf'\b{long}\b', short, n, flags=re.I)
    # Restore __SC__ sentinel to "N run" or "run"
    n = re.sub(r'__sc__(\d+)', r'\1 run', n)
    n = re.sub(r'__sc__', 'run', n)
    # 6. "runs" → "run"
    n = re.sub(r'\bruns\b', 'run', n)
    # 6b. "overs" → "over"  (some exchanges say "6 Overs Run")
    n = re.sub(r'\bovers\b', 'over', n)
    # 6e. Strip ordinal suffix from over numbers: "31st over" → "31 over"
    n = re.sub(r'\b(\d+)(?:st|nd|rd|th)\s+over\b', r'\1 over', n)
    # 6d. Premium "player total" → "player run"
    #     Known player keyword → always convert.
    #     Unknown player (2+ name words before "total") → also convert, so new players
    #     that aren't yet in PLAYER_KW still land in Player Runs, not Other.
    #     "india total" / "csk total" → left unchanged (single word, not a name pattern).
    #     "new zealand total" → excluded via _MULTI_WORD_TEAMS.
    _is_known_player = any(kw in n for kw in PLAYER_KW)
    _total_line_m = re.search(r'\btotal\s+([\d.]+)\s*$', n)
    _looks_like_player_total = (
        # Allow optional trailing line number (Step 0 appends it: "ava clive total 23.5")
        bool(re.match(r'^\w+(?:\s+\w+)+\s+total(?:\s+[\d.]+)?$', n))
        and not re.match(r'^(innings|match|total)', n)
        and not any(t in n for t in _MULTI_WORD_TEAMS)
        # Line ≥ 100 is an innings/team total, never a player session (e.g. "thunder total 126.5")
        and not (_total_line_m and float(_total_line_m.group(1)) >= 100)
    )
    if _is_known_player or _looks_like_player_total:
        # "name total 23.5" → "name 23.5 run"  (premium: step-0 appended line after total)
        n = re.sub(r'\btotal\s+([\d.]+)\s*$', r'\1 run', n)
        # "name total" → "name run"  (no trailing line number)
        n = re.sub(r'\btotal\b', 'run', n)
    # 6c. Strip innings qualifier from the MIDDLE of player run names.
    #     "KL Rahul 1st Innings Run" → "rahul run"
    #     "Rohit 2nd Innings Run"    → "rohit run"
    #     Does NOT affect names starting with "1st / 2nd / innings" (requires
    #     leading whitespace), so "1st Innings Total Run" is left unchanged.
    n = re.sub(r'\s+\d*\s*(?:st|nd|rd|th)?\s*inn(?:ing(?:s)?)?\b', '', n, flags=re.I)
    # 6h. Generic two-word player-name dedup.
    #     Normalises every format to the same base key without needing PLAYER_KW entries:
    #       "Cooper Connolly Runs" → "connolly run"
    #       "C Connolly"          → "connolly"  (build_data appends run)
    #       "Rahmat Shah"         → "rahmat"    (first word is PLAYER_KW key → keep it)
    #       "Sahan Arachchige 35.5" → "arachchige 35.5"  (Premium: trailing line number)
    #     Strips a trailing " run" / " ball" OR a trailing line number before the 2-word check.
    _6h_run  = n.endswith(' run')
    _6h_ball = n.endswith(' ball')
    if _6h_run:
        _6h_core = n[:-4]    # strip " run"
    elif _6h_ball:
        _6h_core = n[:-5]    # strip " ball"
    else:
        _6h_core = n
    # Strip trailing decimal/integer (Premium runners: "sahan arachchige 35.5")
    _6h_num_m = re.search(r'\s+([\d]+\.[\d]+|\d+)$', _6h_core)
    _6h_num   = _6h_num_m.group(1) if _6h_num_m else None
    _6h_nonum = _6h_core[:_6h_num_m.start()].strip() if _6h_num_m else _6h_core
    _6h = _6h_nonum.split()
    if (len(_6h) in (2, 3)
            and all(re.sub(r"[''\-]", "", p).isalpha() for p in _6h)
            and all(p not in _NAME_SPORT_WORDS for p in _6h)
            and _6h_nonum not in _MULTI_WORD_TEAMS):
        # Suffix: preserve line number AND " run" / " ball" when present
        if _6h_run and _6h_num:
            _sfx = ' ' + _6h_num + ' run'
        elif _6h_run:
            _sfx = ' run'
        elif _6h_ball and _6h_num:
            _sfx = ' ' + _6h_num + ' ball'
        elif _6h_ball:
            _sfx = ' ball'                   # "s billings ball" → "billings ball"
        elif _6h_num:
            _sfx = ' ' + _6h_num
        else:
            _sfx = ''
        # Canonical key: any word that is a known player keyword wins
        # (e.g. "rahmat shah" → "rahmat"); otherwise the LAST word, so
        # "cooper connolly" → "connolly" and "quinton de kock" / "de kock"
        # / "q de kock" all collapse to "kock".
        _kw = next((w for w in _6h if w in PLAYER_KW), None)
        n = (_kw or _6h[-1]) + _sfx
    # 6i. Hyphenated surname → last segment: "bell-drummond" → "drummond"
    #     Applies to any single-token name that is pure alpha+hyphens.
    #     This makes "Daniel Bell-Drummond" and "Drummond" merge to the same key.
    _6i_sfx = ''
    _6i_core = n
    if n.endswith(' run'):
        _6i_sfx, _6i_core = ' run', n[:-4].strip()
    elif n.endswith(' ball'):
        _6i_sfx, _6i_core = ' ball', n[:-5].strip()
    if ' ' not in _6i_core and '-' in _6i_core and re.match(r'^[a-z][a-z\-]+$', _6i_core):
        n = _6i_core.split('-')[-1] + _6i_sfx
    # 6g. Peach-style player runner: known player keyword present but no "run" word.
    #     Covers "Rahmat Shah" (back=65) and "Rahmat 65" (threshold in name).
    #     Exclude over/wkt/ball/inning bases so only player-run runners are promoted.
    if (_is_known_player
            and 'run' not in n
            and 'over' not in n
            and 'wkt' not in n
            and 'ball' not in n
            and 'inning' not in n):
        n = n.rstrip() + ' run'
    # 7. "N over run" → "N over"  (session over total)
    n = re.sub(r'^(\d[\d.]*\s+over)\s+run$', r'\1', n)
    # 7a2. Over-total markets: drop a descriptive "run"/"runs" token sitting
    #      between the over count and the team. Sites disagree — one labels the
    #      cumulative-over total "11 Over Ind W", another "11 Over Run Ind W" —
    #      and the label renderer hides the word (both show as "11 Over Session
    #      Ind W"), so without this they split into two rows. Scoped to over
    #      bases; wicket/ball/innings bases are left untouched. The "only"
    #      single-over market keeps its "only" tag and stays distinct.
    if not any(w in n for w in ('wkt', 'ball', 'inn')):
        n = re.sub(r'(\b\d+(?:\.\d+)?\s+over)\s+runs?\b', r'\1', n)
    # 7b. "N over session [only] [ABBR...]" → "N over"
    #     Peach appends team abbreviations ("16 Over Session Wor") that SkyExch omits
    #     ("16 Over Session") and TomExch may add "Only" ("16 Over Session Only").
    #     Requires "session" to be present so "45 Over AFG" (a team total, not a
    #     session market) is NOT collapsed and keeps its team qualifier.
    n = re.sub(r'^(\d+(?:\.\d+)?)\s+over\s+session(?:\s+\S+)*$', lambda m: m.group(1) + ' over', n)
    # 8. Drop leading "only"
    n = re.sub(r'^only\s+', '', n)
    # 9a. "wicket(s)" → "wkt"  (ALLExchange uses "Wicket", SkyExch/TomExch use "Wkt")
    n = re.sub(r'\bwickets?\b', 'wkt', n)
    # 9a2. Strip team/country token (incl. women's "W") from ANYWHERE in a wicket
    #      market so cross-site team-suffix variants merge. The same team is
    #      written differently per site: Peach/TomExch "Ind W" (spaced) vs
    #      SkyExch "Indw" (concatenated). Both must collapse so a single row
    #      spans all columns instead of splitting:
    #        "1 wkt ind w" / "1 wkt indw"              → "1 wkt"
    #        "1 wkt lost to ind w balls" / "... indw …" → "1 wkt lost to balls"
    #      The "\s*w?" tail matches the optional women's marker in both spacings;
    #      \b anchoring keeps real words ("india", "winner") untouched.
    if 'wkt' in n:
        n = re.sub(
            r'\s*\b(?:aus|ind|afg|pak|eng|nz|nzl|rsa|sa|wi|sl|ban|zim|ire|uae|ned|sco|hkg|mne)'
            r'\s*w?\b',
            ' ', n,
        )
        # Strip trailing "@ N" / "@N" threshold decoration (SkyExch: "caught out indw @ 1")
        n = re.sub(r'\s*@\s*\d+\s*$', '', n)
        n = re.sub(r'\s+', ' ', n).strip()
    # 9b. Drop "fall of" prefix  (TomExch: "Fall of 1st Wkt" → "1st wkt")
    n = re.sub(r'^fall\s+of\s+', '', n)
    # 9c. Strip trailing " run" when base contains wkt
    n = re.sub(r'(\bwkt\b.*?)\s+run$', r'\1', n)
    # 9d. Strip innings ordinal prefix from wicket fall markets:
    #     "1st 4 wkt" → "4 wkt"  (leading ordinal = innings, second number = wicket)
    n = re.sub(r'^\d+(?:st|nd|rd|th)\s+(\d+\s+wkt)', r'\1', n)
    # 9e. Strip ordinal suffix from wicket numbers: "5th wkt" → "5 wkt", "1st wkt afg" → "1 wkt afg"
    n = re.sub(r'\b(\d+)(?:st|nd|rd|th)\s+(wkt)', r'\1 \2', n)
    return re.sub(r'\s+', ' ', n).strip()


def _threshold(base: str) -> Optional[int]:
    """Extract run threshold from a player-run base, e.g. 'gurbaz 25 run' → 25."""
    m = re.search(r'\b(\d+)\s+run\b', base)
    return int(m.group(1)) if m else None


# ── Build data dict ───────────────────────────────────────────────────────────
def build_data() -> dict[str, dict]:
    data: dict = {}
    # Active match name — every snapshot's match_name is set to this at extract
    # time, so it is the authoritative key for "which match this data belongs to".
    _active_name = (_get_G().active_match.get("name") or "").strip().lower()
    for sname in SITE_ORDER:
        ss = _get_G().site_states[sname]
        snap = ss.snapshot     # capture once: another thread nulls ss.snapshot on match-switch
        if not snap:
            continue
        # Guard against cross-match contamination: a site that is still navigating
        # after a match switch (or stuck on a previous match) can hold a snapshot
        # for a DIFFERENT match. Including it would mix two matches' players in one
        # table. Only aggregate snapshots whose match_name matches the active match.
        _snap_name = (snap.match_name or "").strip().lower()
        if _active_name and _snap_name and _snap_name != _active_name:
            continue
        # 3-char prefixes of words in the selected match name — used to tell current-match
        # Peach "vs" markets apart from cross-match contamination (e.g. "KRW VS AR").
        _match_toks = {
            w[:3]
            for w in re.split(r'[\W_]+', (snap.match_name or "").lower())
            if len(w) >= 3
        }
        for mkt in snap.markets:
            mname_lower = mkt.market_name.lower()
            if sname.endswith("(Prem)"):
                # Dedicated premium scraper — its market is always "Premium"; col = sname as-is
                col = sname
            elif mname_lower == "premium":
                col = sname + "(Prem)"
            elif (
                mname_lower in ("normal", "fancy", "fancy1", "over by over")
                or "session" in mname_lower
                or (sname == "Peach" and ("inn" in mname_lower or re.search(r'\bover\b', mname_lower))
                    and (not re.search(r'\bvs?\b', mname_lower)
                         or bool({w[:3] for w in re.split(r'[\W_]+', mname_lower) if len(w) >= 3}
                                 & _match_toks)))
            ):
                col = sname
            else:
                continue
            if col not in COL_KEYS:
                continue
            for runner in mkt.runners:
                # Skip binary bhav markets (ALLExchange names them "X run bhav" / "X bhav")
                if "bhav" in runner.name.lower():
                    continue
                # Skip "N Number" exotic markets (Peach odd/even-style: "0 Number", "1 Number", ...)
                if re.match(r'^\d+\s+number\b', runner.name, re.I):
                    continue
                b = _base(runner.name)
                # For session markets: a single alphabetic word ≥5 chars with no sport/team
                # keywords is almost certainly a player surname (e.g. "Connolly", "Inglis").
                # Append " run" so it lands in Player Runs without needing a PLAYER_KW entry.
                if (not col.endswith("(Prem)")
                        and 'run' not in b and 'over' not in b
                        and 'wkt' not in b and 'ball' not in b and 'inning' not in b):
                    _bp = b.split()
                    # ≥4 chars: short surnames like "kock", "shaw", "khan" must
                    # still merge with their multi-word forms ("de kock" → "kock")
                    if (len(_bp) == 1 and _bp[0].isalpha() and len(_bp[0]) >= 4
                            and _bp[0] not in _DETECT_NOISE
                            and _bp[0] not in {'india', 'england', 'australia', 'pakistan',
                                               'afghanistan', 'bangladesh', 'zimbabwe',
                                               'ireland', 'scotland', 'netherlands'}):
                        b = b + ' run'
                if col.endswith("(Prem)"):
                    # Drop markets from an innings that has already finished. Their prices
                    # are frozen, not fresh, and pairing them against a session book
                    # fabricates a stable high-edge arb on a settled outcome. Must run
                    # BEFORE _prem_core strips the "Nth innings" prefix off the name.
                    if _prem_innings_is_stale(runner.name, _get_G().live_score):
                        continue
                    # Only process Premium runners that represent over/under totals.
                    # Exotic markets (run range, top batter, top bowler, odd/even,
                    # dismissal, fours, sixes, 1x2, delivery-level, etc.) don't belong
                    # on the dashboard — skip anything that lacks "total" in its name.
                    _prem_core = re.sub(
                        r'^(?:\d+\s*(?:st|nd|rd|th)?\s+)?innings?\s*(?:over\s+[\d.]+\s*)?[-–]?\s*',
                        '', runner.name, flags=re.I,
                    ).lower()
                    if 'total' not in _prem_core:
                        continue
                    oo, uo = _prem_odds(runner.name)
                    data.setdefault(b, {})
                    if col not in data[b]:
                        data[b][col] = (runner.back, runner.lay, None, None, oo, uo,
                                        runner.back_size, runner.lay_size)
                    # Extract canonical player name from Premium "Lastname, Firstname total"
                    # format so batters_seen is populated immediately from market data,
                    # not just from Sportradar delivery events.
                    _pm_nm = re.search(
                        r'innings?\s*[-–]\s*([A-Za-z][A-Za-z\'\-]*),\s*([A-Za-z][A-Za-z\'\- ]*?)'
                        r'(?:\s+total\b|\s+to\s)',
                        runner.name, re.I,
                    )
                    if _pm_nm:
                        _sur = _pm_nm.group(1).strip()
                        _fst = _pm_nm.group(2).strip().split()[0]
                        _official = (_fst + " " + _sur).strip()
                        _sk = re.sub(r"^[^a-z]+", "", _sur.lower())[:10]
                        if _sk and _official:
                            _get_G().batters_seen.setdefault(_sk, _official)
                else:
                    ry, rn = _rates(runner.name)
                    if ry > 500 or rn > 500:
                        continue
                    nb = norm(runner.back, ry)
                    # When the runner name has an explicit rate suffix (e.g. [y:80/n:100]),
                    # the NO/lay rate should always display the stated rate — not the session
                    # line. norm() returns the line when rate==100, which is correct for
                    # runners with no suffix (Peach: back/lay ARE the lines), but wrong for
                    # SkyExch where rn=100 means "standard rate" and the line is incidental.
                    _has_rate_sfx = bool(re.search(
                        r'\[y:[\d.]+/n:[\d.]+\]|\([\d.]+/[\d.]+\)\s*$', runner.name
                    ))
                    nl = (round(rn, 1) if rn == 100.0 else norm(runner.lay, rn)) \
                         if _has_rate_sfx else norm(runner.lay, rn)
                    data.setdefault(b, {})
                    if col not in data[b] or (data[b][col][0] is None and runner.back is not None):
                        data[b][col] = (runner.back, runner.lay, nb, nl, None, None,
                                        runner.back_size, runner.lay_size)
    return data


# ── Detect batsmen ────────────────────────────────────────────────────────────
_DETECT_NOISE = frozenset({
    # 4+ char noise
    "run", "over", "total", "inning", "ball", "wkt", "fall", "only",
    "bhav", "lambi", "session", "match", "pship", "partnership",
    "boundary", "boundaries", "caught", "odds", "prem", "normal",
    "fancy", "first", "second", "third", "fourth", "fifth", "sixth",
    "runs", "overs", "wicket", "wickets", "only", "valid", "open",
    # 3-char team / country / misc noise
    "eng", "nz", "aus", "ind", "pak", "ban", "afg", "ire", "zim",
    "sa", "wi", "sl", "uae", "odi", "t20", "odd", "out", "not",
    "adv", "inn", "leg", "off", "bye", "no", "nb", "lb", "the",
    # 4-char market words that must not be mistaken for short surnames
    "draw", "tied", "even", "runx", "wide",
})


def detect_batsmen(data: dict) -> tuple[Optional[str], Optional[str]]:
    counts: dict[str, int] = {}
    for base, row in data.items():
        if "run" not in base: continue
        if re.search(r'\b\d+\s*(?:\.0)?\s+over\b', base): continue
        if "wkt" in base: continue
        if "ball" in base or "inning" in base or "total" in base: continue
        c = sum(1 for ck, v in row.items()
                if not ck.endswith("(Prem)") and v[0] is not None)
        if c == 0:
            continue
        # Known player keywords (IPL roster)
        for kw in PLAYER_KW:
            if kw in base:
                counts[kw] = counts.get(kw, 0) + c
        # Dynamic: any word ≥3 chars not in the noise list and not already a known keyword
        for word in re.findall(r'[a-z]{3,}', base):
            if word in _DETECT_NOISE or word in PLAYER_KW:
                continue
            counts[word] = counts.get(word, 0) + c
    top = sorted(counts, key=counts.__getitem__, reverse=True)
    return (top[0] if top else None), (top[1] if len(top) > 1 else None)


# ── Pattern matching ──────────────────────────────────────────────────────────
def _hit(base: str, pattern: str,
         pkw: Optional[str] = None, n: Optional[int] = None) -> bool:
    b = base.lower()
    if pattern == "player_runs":
        if not pkw or pkw not in b or "run" not in b: return False
        if "ball" in b or "wkt" in b: return False         # "wicket" already normalized to "wkt"
        if "bhav" in b: return False                       # skip binary bhav markets
        if re.search(r'\b\d+\s*(?:\.0)?\s+over\b', b): return False
        if "inning" in b or "total" in b: return False
        return True
    if pattern == "player_balls":
        return bool(pkw and pkw in b and "ball" in b)
    if pattern == "wicket":
        if "wkt" not in b: return False
        if "ball" in b: return False
        if "bhav" in b: return False
        if "boundary" in b or "boundaries" in b: return False
        if "caught" in b: return False      # method-of-dismissal market, not runs
        if "bowled" in b: return False
        if "lbw" in b: return False
        if n == 1:
            # All sites now base to "1st wkt" after "fall of" prefix drop in _base()
            has_first = bool(re.search(r'\b1st\b', b))
            no_higher = not bool(re.search(r'\b[2-9]\b', b))
            return has_first and no_higher
        else:
            # n=2,3,4: standalone digit required
            # No "run" requirement — _base() strips trailing "run" from wkt bases
            return bool(re.search(rf'\b{n}\b', b))
    if pattern == "partnership_balls":
        return "partnership" in b and "ball" in b
    if pattern == "over_total":
        if "bhav" in b: return False
        # Match both "12 over" and "12th over" (test-match ordinal suffix)
        return bool(re.search(rf'(?<!\d){n}(?:st|nd|rd|th)?(?:\.0)?\s+over', b)) and "ball" not in b
    if pattern == "innings":
        if "bhav" in b: return False
        return (bool(re.match(r'^total\s+run', b)) or
                bool(re.search(r'\b20\s*(?:\.0)?\s+over\b', b)) or
                bool(re.search(r'\binning', b)))
    return False




# ── Dynamic table helpers ─────────────────────────────────────────────────────
_SECTION_ORDER = ["Player Runs", "Wicket Runs", "Balls", "Over Sessions", "Innings", "Other"]


def _categorize_base(base: str) -> str:
    b = base
    if "wkt" in b:
        return "Wicket Runs"
    # Handle both "31 over" and residual ordinal forms "31st over" (belt-and-suspenders)
    if re.search(r'\b\d+(?:\.0)?(?:st|nd|rd|th)?\s+over\b', b) and "ball" not in b:
        return "Over Sessions"
    if "ball" in b:
        return "Balls"
    # Check player keywords BEFORE "inning" — premium player names may contain "inning"
    if "run" in b and any(kw in b for kw in PLAYER_KW):
        return "Player Runs"
    if re.match(r'^total\s+run', b) or "inning" in b:
        return "Innings"
    if "run" in b:
        return "Player Runs"
    # Premium player runners: step 6h normalises "Sahan Arachchige 34.5" → "arachchige 34.5".
    # The base has no "run" keyword but IS a player run market — detect by "WORD DECIMAL" shape.
    _cb = b.split()
    if (len(_cb) == 2
            and _cb[0].isalpha() and len(_cb[0]) >= 4
            and _cb[0] not in _DETECT_NOISE
            and re.match(r'^\d+(?:\.\d+)?$', _cb[1])
            and float(_cb[1]) >= 5):
        return "Player Runs"
    return "Other"


def _pretty_label(base: str) -> str:
    b = base
    # Substitute known player keywords with full names (longest first)
    for kw in sorted(PLAYER_KW, key=len, reverse=True):
        if kw in b:
            b = b.replace(kw, PLAYER_KW[kw])
            break
    b = b.replace("wkt", "wicket")
    # "N over run" or "N over" → "N Over Session"
    b = re.sub(r'\b(\d+(?:\.\d+)?)\s+over(?:\s+run(?:s)?)?\b', r'\1 over session', b)
    if b.endswith(" run"):
        b += "s"
    b = b.replace(" run ", " runs ")
    # "surname ball" → "surname balls" (plural) and expand surname via batters_seen
    if b.endswith(" ball"):
        _sur = b[:-5].strip().lower()
        _g = _get_G()
        _full = (_g.batters_seen or {}).get(_sur[:10])
        b = (_full if _full else b[:-5].strip()) + " balls"
    return b.title()


def _sort_section(bases: list[str], sect: str, active: dict) -> list[str]:
    if sect == "Over Sessions":
        def _over_key(b):
            m = re.search(r'\b(\d+(?:\.\d+)?)\s+over\b', b)
            return float(m.group(1)) if m else 999.0
        return sorted(bases, key=_over_key)
    if sect == "Wicket Runs":
        def _wkt_key(b):
            m = re.search(r'\b(\d+)\b', b)
            return int(m.group(1)) if m else 99
        return sorted(bases, key=_wkt_key)
    if sect in ("Player Runs", "Balls"):
        # Most exchanges with data first — active batsmen rise to top
        def _data_key(b):
            row = active[b]
            c = sum(1 for ck in COL_KEYS if row.get(ck, (None,))[0] is not None)
            return -c
        return sorted(bases, key=_data_key)
    return sorted(bases)


# ── Background scrapers ───────────────────────────────────────────────────────
async def _run_site(site_name: str, scraper, pw) -> None:
    """
    Tab-pooling polling loop (one browser, N tabs — one per selected match).

    - Active match tab is polled at POLL_INTERVAL; odds appear instantly on switch.
    - Other tabs receive a keepalive heartbeat every 45 s to hold the session.
    - Opening a tab = _setup_page once; switching = zero navigation.
    - Browser restarts only on crash or unrecoverable extract errors.
    """
    g        = _get_G()
    _ensure_pool_attrs(g)
    ss       = g.site_states[site_name]
    _obs_sel = _OBSERVER_TARGETS.get(site_name, "")
    HEARTBEAT_SECS = 45.0

    # ── SkyExch Sportradar score interceptor (reused across all tabs) ─────────
    # Wickets and AT CREASE data come from delivery events — events only appear in
    # match_timeline on a full page load, not on poll updates.
    # _cached_wickets is populated on page load and reused for subsequent polls.
    # _events_ts tracks when we last got events so we can trigger a reload when stale.
    _score_reload_ts  = [0.0]   # time of last forced reload (mutable for nested fn access)
    _score_match_id   = [None]  # Sportradar _id we've locked onto for the active match
    _lineup_fetch_done = [False]  # one-shot guard: proactively pull the XI lineup endpoint
    _sess_live_ts     = [0.0]   # monotonic time when Normal market was last seen live
    # Recent deliveries accumulator for the "last 6 balls" strip. The Sportradar
    # match_timelinedelta feed is incremental (sometimes 1 event, sometimes 12),
    # so we accumulate by unique event _id and keep a trailing window ordered by
    # uts. Cleared on match switch alongside the wickets cache.
    _recent_balls: dict = {}

    # Wicket + venue caches: persisted to disk so restarts during tea/lunch keep correct state
    _VENUE_CACHE_FILE   = Path("venue_cache.json")
    _WICKETS_CACHE_FILE = Path("wickets_cache.json")
    def _load_venue_file():
        try:
            if _VENUE_CACHE_FILE.exists():
                return json.loads(_VENUE_CACHE_FILE.read_text(encoding="utf-8-sig"))
        except Exception:
            pass
        return None
    def _save_venue_file(v: dict):
        try:
            _VENUE_CACHE_FILE.write_text(json.dumps(v), encoding="utf-8")
        except Exception:
            pass
    _cached_venue = [_load_venue_file()]  # pre-populate from disk if available

    def _load_wickets_file() -> dict:
        try:
            if _WICKETS_CACHE_FILE.exists():
                raw = json.loads(_WICKETS_CACHE_FILE.read_text(encoding="utf-8-sig"))
                return {int(k): int(v) for k, v in raw.items()}
        except Exception:
            pass
        return {}
    def _save_wickets_file(w: dict):
        try:
            _WICKETS_CACHE_FILE.write_text(json.dumps({str(k): v for k, v in w.items()}),
                                           encoding="utf-8")
        except Exception:
            pass
    _cached_wickets: dict[int, int] = _load_wickets_file()

    def _extract_venue(obj, depth=0):
        """Recursively search a Sportradar response dict for a venue/stadium object."""
        if depth > 6 or not isinstance(obj, dict):
            return None
        # Direct venue/stadium keys with a name
        for key in ('venue', 'stadium'):
            v = obj.get(key)
            if isinstance(v, dict) and v.get('name'):
                return v
        # Some responses put city+name at the same level
        if obj.get('name') and (obj.get('city') or obj.get('country')):
            return obj
        for val in obj.values():
            if isinstance(val, dict):
                found = _extract_venue(val, depth + 1)
                if found:
                    return found
            elif isinstance(val, list):
                for item in val:
                    found = _extract_venue(item, depth + 1)
                    if found:
                        return found
        return None

    async def _on_venue_response(response):
        """Intercept any Sportradar gismo endpoint for venue/stadium data."""
        url = response.url
        if 'gismo/' not in url:
            return
        try:
            body = await response.json()
            docs = body.get('doc', [])
            if not docs:
                return
            data = docs[0].get('data', {})
            venue = _extract_venue(data)
            if venue and venue.get('name') and _cached_venue[0] is None:
                _cached_venue[0] = {
                    'name':    venue.get('name', ''),
                    'city':    venue.get('city', ''),
                    'country': venue.get('country', ''),
                }
                _save_venue_file(_cached_venue[0])
                logger.info(f"[Score] Venue: {_cached_venue[0]}")
        except Exception:
            pass

    def _mi_team_names(match_data: dict) -> tuple[str, str]:
        teams = match_data.get('teams', {}) or {}
        return (teams.get('home', {}).get('name') or '',
                teams.get('away', {}).get('name') or '')

    def _mi_player_name(p) -> Optional[str]:
        """Normalize a Sportradar player object/string → 'Firstname Lastname'."""
        if isinstance(p, str):
            nm = p.strip()
        elif isinstance(p, dict):
            nm = (p.get('name') or p.get('fullname') or p.get('full_name')
                  or p.get('shortname') or '').strip()
        else:
            return None
        if not nm:
            return None
        if ',' in nm:                       # "Pooran, Nicholas" → "Nicholas Pooran"
            sur, fst = nm.split(',', 1)
            nm = f"{fst.strip()} {sur.strip()}".strip()
        return nm

    def _mi_extract_lineup(data: dict, home_nm: str, away_nm: str) -> dict:
        """Best-effort pull of per-team player lists from a lineup/squad doc.
        Tries the known gismo shapes; returns {} if none match (logged for refinement)."""
        out: dict[str, list] = {}
        # Shape A: data.lineups = {home:[...], away:[...]}  /  data.lineup = {...}
        lu = data.get('lineups') or data.get('lineup')
        if isinstance(lu, dict):
            for side, nm in (('home', home_nm), ('away', away_nm)):
                arr = lu.get(side) or lu.get(nm) or []
                names = [n for n in (_mi_player_name(p) for p in arr) if n]
                if names:
                    out[nm or side] = names
        # Shape B: data.match.teams.home.players / .lineup
        m = data.get('match', {}) or {}
        for side, nm in (('home', home_nm), ('away', away_nm)):
            t = (m.get('teams', {}) or {}).get(side, {}) or {}
            arr = t.get('players') or t.get('lineup') or t.get('squad') or []
            names = [n for n in (_mi_player_name(p) for p in arr) if n]
            if names and (nm or side) not in out:
                out[nm or side] = names
        # Shape C: averagesquad → data.team{...} + data.players[]
        if not out:
            arr = data.get('players') or data.get('squad') or []
            t = data.get('team', {}) or {}
            t_nm = t.get('name') if isinstance(t, dict) else None
            names = [n for n in (_mi_player_name(p) for p in arr) if n]
            if names and t_nm:
                out[t_nm] = names
        return out

    async def _on_match_info(response, url):
        try:
            body = await response.json()
        except Exception:
            body = json.loads(await response.body())

        # One-time raw dump per endpoint kind — done FIRST (before any early return)
        # so we always capture the exact lineup/squad shape to refine the parser.
        try:
            kind = ('matchinfo' if 'match_info' in url
                    else 'lineups' if 'match_lineups' in url else 'squad')
            dbgf = Path(f"scraper_state/debug_{kind}.json")
            if not dbgf.exists():
                Path("scraper_state").mkdir(exist_ok=True)
                dbgf.write_text(json.dumps(body)[:300000], encoding="utf-8")
                logger.info(f"[MatchInfo] dumped {kind} sample → {dbgf}")
        except Exception:
            pass

        docs = body.get('doc', [])
        if not docs:
            return
        data = docs[0].get('data', {}) or {}
        match_data = data.get('match', data) if isinstance(data, dict) else {}
        if not isinstance(match_data, dict):
            return

        # Lock to the active fixture (same guard as the score handler) so a
        # background fixture's match_info can't overwrite the selected match.
        home_nm, away_nm = _mi_team_names(match_data)
        active_nm = (g.active_match.get('name') or '').lower()
        if home_nm or away_nm:
            if (home_nm[:4].lower() not in active_nm
                    and away_nm[:4].lower() not in active_nm):
                return  # different fixture

        info = dict(g.match_info or {})

        # ── Toss (from match_info / match doc) ──
        coin = match_data.get('coinToss', {}) or {}
        if coin and (home_nm or away_nm):
            winner_side = coin.get('winner')               # 'home' | 'away'
            elected_bat = bool(coin.get('electedToBat'))
            side_name = {'home': home_nm, 'away': away_nm}
            tw = side_name.get(winner_side)
            if tw:
                info['toss_winner'] = tw
                info['elected'] = 'bat' if elected_bat else 'bowl'
                if elected_bat:
                    bat_first = tw
                else:
                    bat_first = away_nm if winner_side == 'home' else home_nm
                info['bat_first'] = bat_first

        # ── Proactively pull the XI: the page loads match_info but NOT the lineup
        # endpoint (coverage.lineup=2 means it exists server-side). Re-fetch it once
        # from the page context (same host/cookies) when match_info has the toss but
        # no lineup yet; the response routes back through this handler's lineup branch.
        if ('match_info' in url and not _lineup_fetch_done[0]
                and not info.get('lineups')):
            _lineup_fetch_done[0] = True
            for variant in ('match_lineupsV2', 'match_lineups'):
                lu_url = url.replace('/match_info/', f'/{variant}/')
                try:
                    await response.frame.page.evaluate(
                        "(u) => { fetch(u, {credentials:'include'}).catch(()=>{}); }",
                        lu_url)
                    logger.info(f"[MatchInfo] requested lineup → {variant}")
                except Exception as exc:
                    logger.debug(f"[MatchInfo] lineup fetch {variant}: {exc}")

        # ── Lineups / XI (from match_info, lineups, or squad docs) ──
        lus = _mi_extract_lineup(data, home_nm, away_nm)
        if lus:
            merged = dict(info.get('lineups', {}))
            merged.update(lus)
            info['lineups'] = merged

        if info:
            # Only overwrite team names when this response actually had them —
            # otherwise an empty squad/lineup response would blank them out.
            if home_nm:
                info['home'] = home_nm
            if away_nm:
                info['away'] = away_nm
            g.match_info = info
            if info.get('bat_first'):
                logger.info(f"[MatchInfo] toss={info.get('toss_winner')} "
                            f"elected={info.get('elected')} bat_first={info['bat_first']} "
                            f"lineups={ {k: len(v) for k, v in info.get('lineups', {}).items()} }")

    async def _on_score_response(response):
        url = response.url
        if 'gismo' in url or 'sportradar' in url or '/score' in url.lower():
            logger.debug(f"[ScoreProbe] {url[:120]}")
        # ── Toss + playing XI: parse the gismo/match_info feed the page already loads ──
        # (and any lineup/squad endpoint). The page fetches match_info ~35×; we only
        # need to parse it once a real fixture is locked. Purely additive to scoring.
        if ('gismo/match_info' in url or 'gismo/match_lineups' in url
                or 'team_averagesquad' in url):
            try:
                await _on_match_info(response, url)
            except Exception as exc:
                logger.debug(f"[MatchInfo] parse: {exc}")
            return
        if 'gismo/match_timeline' not in url:
            return
        logger.debug(f"[ScoreHit] match_timeline fired: {url[:120]}")
        try:
            try:
                body = await response.json()
            except Exception:
                body = json.loads(await response.body())
            docs       = body.get('doc', [])
            if not docs: return
            match_data = docs[0].get('data', {}).get('match', {})
            if not match_data: return
            events     = docs[0].get('data', {}).get('events', [])

            # ── Last-6-balls accumulator ──────────────────────────────────────
            # Each completed delivery is one event (_typeid 2363) with a unique
            # _id and a uts timestamp. We record its outcome symbol, then keep the
            # most recent 6 (by uts) for the score bar.
            def _ball_symbol(ev_: dict) -> str:
                # NOTE: displayBall is the ball-in-over index (1..6), NOT the runs —
                # verified against the live feed. Runs come from batting.runsScored;
                # wickets from scoringType/dismissal.
                bat_ = ev_.get('batting', {}) or {}
                st   = (ev_.get('scoringType') or '').lower()
                if bat_.get('dismissal') or st == 'wicket':
                    return 'W'
                rs = bat_.get('runsScored')
                return str(int(rs)) if rs is not None else '0'

            for ev in events:
                if str(ev.get('_typeid')) != '2363':
                    continue
                if not ev.get('completed'):
                    continue
                _eid = ev.get('_id')
                if _eid is None:
                    continue
                _recent_balls[_eid] = {
                    'uts': ev.get('uts') or ev.get('updated_uts') or 0,
                    'sym': _ball_symbol(ev),
                    'wkt': bool((ev.get('batting', {}) or {}).get('dismissal')),
                }
            # Trim to a small trailing window so the dict can't grow unbounded
            if len(_recent_balls) > 24:
                for _k in sorted(_recent_balls, key=lambda k: _recent_balls[k]['uts'])[:-24]:
                    _recent_balls.pop(_k, None)

            # Lock onto the Sportradar match ID that belongs to the active match.
            # SkyExch loads match_timeline for many fixtures in the background;
            # without this guard the last response wins (e.g. China overwrites India).
            sr_id = match_data.get('_id')
            active_nm = g.active_match.get('name', '').lower()
            t_home = (match_data.get('teams', {}).get('home', {}).get('name') or '').lower()
            t_away = (match_data.get('teams', {}).get('away', {}).get('name') or '').lower()
            if _score_match_id[0] is None:
                # First response after (re)start: accept only if team names match active match
                if t_home and t_away and (t_home[:4] in active_nm or t_away[:4] in active_nm):
                    _score_match_id[0] = sr_id
                else:
                    return
            elif sr_id != _score_match_id[0]:
                return  # different fixture, ignore
            else:
                # Already locked — re-validate on every response to catch the race where
                # the user switched matches but _score_match_id wasn't reset yet.
                # If current response's teams no longer match the active match, drop the lock.
                if t_home and t_away and t_home[:4] not in active_nm and t_away[:4] not in active_nm:
                    _score_match_id[0] = None
                    _lineup_fetch_done[0] = False
                    _sr_roster.clear()
                    _recent_balls.clear()
                    g.live_score = None
                    g.match_info = None
                    return

            _inn_raw    = match_data.get('inning')
            current_inn = int(_inn_raw) if _inn_raw is not None else 1
            striker = non_striker = bowler_info = None

            # Scan ALL events for the maximum wicket count (not just the most recent delivery).
            # Wickets only increase; taking the max across all events gives the true innings total.
            # This handles session resets where the most-recent event shows 0 session-wickets
            # even though the innings has accumulated wickets from earlier sessions.
            _max_w_seen = _cached_wickets.get(current_inn, 0)
            for ev in events:
                bat = ev.get('batting', {}) or {}
                for wkts_val in [
                    bat.get('innings', {}).get('wickets'),
                    bat.get('total',   {}).get('wickets'),
                    bat.get('score',   {}).get('wickets'),
                    ev.get('wickets'),
                    ev.get('innings', {}).get('wickets'),
                ]:
                    if wkts_val is not None:
                        _max_w_seen = max(_max_w_seen, int(wkts_val))
                        break
            if _max_w_seen > _cached_wickets.get(current_inn, 0):
                _cached_wickets[current_inn] = _max_w_seen
                _save_wickets_file(_cached_wickets)

            # Extract batsmen/bowler: scan ALL delivery events for the roster,
            # capture current players from the most recent event.
            for ev in events:
                if ev.get('_typeid') != '2363':
                    continue
                bat = ev.get('batting', {}) or {}
                bwl = ev.get('bowling', {}) or {}
                for _pinfo in (bat.get('striker'), bat.get('nonStriker'), bwl.get('bowler')):
                    if _pinfo and _pinfo.get('name'):
                        _register_sr_player(_pinfo['name'])
            # Current striker/non-striker/bowler from the last delivery
            for ev in reversed(events):
                if ev.get('_typeid') == '2363':
                    bat = ev.get('batting', {})
                    bwl = ev.get('bowling', {})
                    if bat.get('striker'):    striker     = bat['striker']
                    if bat.get('nonStriker'): non_striker = bat['nonStriker']
                    if bwl.get('bowler'):     bowler_info = bwl['bowler']
                    break

            # Log the raw event wicket values once (DEBUG) to help diagnose future issues
            if events:
                _sample = events[-1]
                _s_bat  = _sample.get('batting', {}) or {}
                logger.debug(
                    "[Score] ev_sample typeid={} bat.innings.wkts={} bat.total.wkts={} "
                    "ev.wickets={} ri_inn1_wkts={} max_w_seen={}",
                    _sample.get('_typeid'),
                    _s_bat.get('innings', {}).get('wickets'),
                    _s_bat.get('total',   {}).get('wickets'),
                    _sample.get('wickets'),
                    match_data.get('resultinfo', {}).get('innings', {}).get('1', {}).get('wickets'),
                    _max_w_seen,
                )

            teams  = match_data.get('teams', {})
            ri     = match_data.get('resultinfo', {}).get('innings', {})
            fmt    = match_data.get('format', {}) or {}
            result = match_data.get('result', {}) or {}

            # resultinfo.innings[N].runs/wickets are session-break checkpoints that lag.
            # result.home/away updates every ball for runs.
            # _cached_wickets updates from delivery events (on page load).
            def _inn(key):
                d = dict(ri.get(key, {}))
                if int(key) == current_inn:
                    # Always derive batting team from the status string — it is
                    # unambiguous ("First innings, home team" = home bats).
                    # resultinfo.innings[N].team is unreliable: some Sportradar
                    # responses store the batting team, others the fielding team.
                    status_name = match_data.get('status', {}).get('name', '').lower()
                    if 'home team' in status_name:
                        batting_team = 'home'
                    elif 'away team' in status_name:
                        batting_team = 'away'
                    else:
                        # Fallback: derive from coin toss
                        coin = match_data.get('coinToss', {}) or {}
                        home_bats_first = (
                            (coin.get('winner') == 'home') == bool(coin.get('electedToBat'))
                        )
                        home_batting = home_bats_first == (int(key) % 2 == 1)
                        batting_team = 'home' if home_batting else 'away'
                    # Store FIELDING team — team_of() in score bar uses this convention
                    d['team'] = 'away' if batting_team == 'home' else 'home'
                    # Live run count from result (updates every ball)
                    live_runs = result.get(batting_team)
                    if live_runs is not None:
                        d['runs'] = live_runs
                # Always apply cached wickets for this innings regardless of current_inn
                # (guards against null/string inning values from Sportradar)
                cached_w = _cached_wickets.get(int(key))
                if cached_w is not None:
                    d['wickets'] = cached_w
                return d

            # Also try to extract venue from match_timeline data directly
            if _cached_venue[0] is None:
                stadium = match_data.get('stadium') or match_data.get('venue') or {}
                if isinstance(stadium, dict) and stadium.get('name'):
                    _cached_venue[0] = {
                        'name':    stadium.get('name', ''),
                        'city':    stadium.get('city', ''),
                        'country': stadium.get('country', ''),
                    }
                    _save_venue_file(_cached_venue[0])

            # Accumulate all batsmen/bowlers seen in events so _canon_for_base can
            # use the official Sportradar spelling rather than a fuzzy match.
            # Format: "Arachchige, Sahan" → key "arachchige", value "Sahan Arachchige"
            for _pinfo in (striker, non_striker, bowler_info):
                if not (_pinfo and _pinfo.get("name")):
                    continue
                _pname = _pinfo["name"].strip()
                if "," in _pname:
                    _sur, _fst = _pname.split(",", 1)
                    _sur, _fst = _sur.strip(), _fst.strip()
                    _official = (_fst + " " + _sur).strip()
                else:
                    _parts = _pname.split()
                    _sur   = _parts[-1] if _parts else _pname
                    _official = _pname
                _sk = _sur.lower()[:10]
                if _sk and _official:
                    g.batters_seen[_sk] = _official

            g.live_score = {
                "teamHome":   teams.get('home', {}).get('name', 'Home'),
                "teamAway":   teams.get('away', {}).get('name', 'Away'),
                "status":     match_data.get('status', {}).get('name', ''),
                "innings1": _inn('1'), "innings2": _inn('2'),
                "innings3": _inn('3'), "innings4": _inn('4'),
                "inning":     current_inn,
                "over":       match_data.get('over', 0),
                "ball":       match_data.get('ball', 0),
                "rrr":        match_data.get('required_run_rate'),
                "maxOvers":   fmt.get('maxOvers'),        # null=Test, 20=T20, 50=ODI
                "currentDay": match_data.get('current_day'),
                "striker":    striker, "nonStriker": non_striker, "bowler": bowler_info,
                "venue":      _cached_venue[0],
                # Last 6 deliveries (oldest→newest), e.g. ["·","1","4","W","2","6"]
                "lastBalls": [
                    _recent_balls[k]['sym']
                    for k in sorted(_recent_balls, key=lambda k: _recent_balls[k]['uts'])
                ][-6:],
            }
            sc = g.live_score
            logger.info(f"[Score] {sc['teamHome']} v {sc['teamAway']} | "
                        f"inn{sc['inning']} {sc['over']}.{sc['ball']} | "
                        f"inn1={sc['innings1']} inn2={sc['innings2']} "
                        f"inn3={sc['innings3']} inn4={sc['innings4']} | "
                        f"result={result} status={match_data.get('status',{}).get('name','')}")
        except Exception as exc:
            logger.debug(f"[SkyExch] Score parse: {exc}")

    while True:   # ── browser restart loop ──────────────────────────────────────
        browser          = None
        ctx              = None
        _cdp_browser     = None          # set when Peach connects via CDP
        tabs:       dict[str, object] = {}   # match_name → Page
        tab_hb:     dict[str, float]  = {}   # match_name → monotonic timestamp
        _not_found: dict[str, int]    = {}   # match_name → match_version when "not found" raised
        _prev_active     = ""                # last known active match name
        _obs_tab         = ""            # which tab has the MutationObserver
        _odds_event      = asyncio.Event()

        async def _odds_ready_cb():
            _odds_event.set()

        try:
            channel  = getattr(scraper, "launch_channel", None)
            pers_dir = getattr(scraper, "launch_persistent_profile", None)
            if pers_dir:
                # Try CDP first: if login_peach.py left Chrome running on port 9222,
                # reconnect instantly — no new Chrome launch, no Cloudflare challenge.
                try:
                    _cdp_browser = await pw.chromium.connect_over_cdp(
                        "http://localhost:9222", timeout=2000
                    )
                    if _cdp_browser.contexts:
                        _cdp_ctx_raw = _cdp_browser.contexts[0]
                        # Close stale pages EXCEPT any already on peachexch.com —
                        # those are warm CF-cleared pages from login_peach.py that
                        # we want to keep alive (closing them kills the clearance).
                        for _sp in list(_cdp_ctx_raw.pages):
                            try:
                                if not _sp.is_closed() and "peachexch.com" not in _sp.url:
                                    await _sp.close()
                            except Exception:
                                pass
                        ctx = _cdp_ctx_raw
                        _warm_pages = [p for p in ctx.pages if "peachexch.com" in p.url and not p.is_closed()]
                        logger.info(f"[{site_name}] CDP reconnect — Chrome already running ({len(_warm_pages)} warm Peach page(s))")
                    else:
                        await _cdp_browser.close()
                        _cdp_browser = None
                except Exception as _cdp_err:
                    logger.debug(f"[{site_name}] CDP unavailable: {_cdp_err!s:.60}")
                    _cdp_browser = None

                if not ctx:
                    # Chrome not running — spawn a REAL Chrome subprocess (no
                    # Playwright automation fingerprint) and connect via CDP.
                    # This is what login_peach.py does manually; doing it here
                    # makes the dashboard self-warming against Cloudflare.
                    from scrapers.peach import spawn_cdp_chrome
                    if spawn_cdp_chrome():
                        for _att in range(10):
                            await asyncio.sleep(1.5)
                            try:
                                _cdp_browser = await pw.chromium.connect_over_cdp(
                                    "http://localhost:9222", timeout=3000
                                )
                                if _cdp_browser.contexts:
                                    ctx = _cdp_browser.contexts[0]
                                    logger.info(
                                        f"[{site_name}] Spawned real Chrome — CDP connected "
                                        f"(attempt {_att + 1})"
                                    )
                                    break
                                await _cdp_browser.close()
                                _cdp_browser = None
                            except Exception:
                                _cdp_browser = None

                if not ctx and site_name == "Peach":
                    # DO NOT fall back to a Playwright-launched context for Peach. It carries the
                    # automation markers Cloudflare scores on, so pointing it at Peach does not
                    # merely fail — it FLAGS THE IP. Observed 2026-07-10 15:41:59: spawn_cdp_chrome
                    # timed out waiting for port 9222, this fallback launched, and its very first
                    # request to /home returned 403, setting a 600s WAF cooldown. The fallback
                    # traded "no data for 30s" for "no data for 10+ minutes, plus a flagged IP".
                    # A failed spawn is a transient (cold Chrome start); retry it, don't route
                    # around it with a browser we know gets blocked.
                    logger.warning(f"[{site_name}] CDP Chrome unavailable — retrying spawn rather "
                                   f"than launching a fingerprinted context at Cloudflare")
                    await asyncio.sleep(SETUP_RETRY)
                    continue

                if not ctx:
                    # Last resort for the OTHER CDP sites: Playwright-launched persistent context.
                    # NOTE: this path carries automation markers that Cloudflare often blocks —
                    # only reached when real Chrome is missing.
                    ctx = await pw.chromium.launch_persistent_context(
                        user_data_dir=str(pers_dir),
                        channel=channel or "chrome",
                        headless=HEADLESS,
                        args=_CHROME_ARGS,
                        viewport={"width": 1366, "height": 768},
                    )
                    await ctx.add_init_script(
                        "Object.defineProperty(navigator,'webdriver',{get:()=>undefined});"
                    )
                    logger.info(f"[{site_name}] Persistent context launched ← {pers_dir}")
            else:
                browser = await pw.chromium.launch(
                    headless=HEADLESS,
                    channel=channel,
                    args=_CHROME_ARGS,
                )
                ctx = await scraper._build_context(browser)
            consecutive = 0

            while True:
                active_name = g.active_match.get("name", "")

                # ── Desired tab set = user-selected + current active ───────
                with g.pool_lock:
                    desired = {m["name"] for m in g.selected_matches}
                if active_name:
                    desired.add(active_name)

                # ── Close tabs for deselected matches ──────────────────────
                for name in list(tabs.keys()):
                    if name not in desired:
                        try:   await tabs[name].close()
                        except Exception: pass
                        del tabs[name];  tab_hb.pop(name, None)
                        g.tab_pool_status.get(site_name, {}).pop(name, None)
                        if _obs_tab == name:
                            _obs_tab = ""
                        logger.info(f"[{site_name}] Tab closed: {name[:30]}")

                # ── Force-reopen: user supplied a new direct URL (e.g. Peach EID) ──
                if site_name in g.site_force_reopen:
                    g.site_force_reopen.discard(site_name)
                    if active_name in tabs:
                        try:   await tabs[active_name].close()
                        except Exception: pass
                        del tabs[active_name]
                        tab_hb.pop(active_name, None)
                        if _obs_tab == active_name:
                            _obs_tab = ""
                        logger.info(f"[{site_name}] Force-reopen tab: {active_name[:30]}")

                # ── Open ONE missing tab per tick (active match first) ─────
                # Skip matches confirmed absent on this site in the current match_version.
                # _not_found resets automatically when match_version changes (user switches match).
                to_open = (desired - set(tabs.keys())) - {
                    n for n, v in _not_found.items() if v == g.match_version
                }
                # PEACH ORIGIN FAILOVER. Before opening a tab, pick the best origin: the first whose
                # WAF cooldown is CLEAR. Two interchangeable sites (peachexch.com / allpanelexch9.co)
                # are configured, so a block on one is routed around rather than waited out. Only if
                # BOTH are cooling do we idle, and then only until the sooner one clears. This is what
                # turns a 10-minute stale window into a seamless switch.
                if to_open and site_name == "Peach":
                    _origin = _peach_select_origin()
                    _cool = _peach_waf_remaining()
                    if _cool > 0:            # every origin is cooling — wait for the soonest
                        g.tab_pool_status.setdefault(site_name, {})[active_name or "?"] = \
                            f"all origins cooling {_cool:.0f}s"
                        if active_name:
                            ss.status = f"WAF cooldown {_cool:.0f}s (all origins)"
                        await asyncio.sleep(min(_cool, 30.0))
                        continue

                if to_open:
                    open_name  = active_name if active_name in to_open else next(iter(to_open))
                    match_dict = _find_match_for_pool(open_name)
                    # PEACH: a match already CONFIRMED absent from the game list (persistent
                    # negative cache) must never be attempted again — even as the active match.
                    # Attempting it loads home to search, and repeated home GETs for a not-on-Peach
                    # match are what warm the WAF until it 403s a working origin. This fires across
                    # match-switch churn and restarts, unlike the match_version-scoped _not_found.
                    if (site_name == "Peach" and match_dict and _peach_not_on_platform(open_name)):
                        _not_found[open_name] = g.match_version
                        g.tab_pool_status.setdefault(site_name, {})[open_name] = "not on Peach"
                        logger.info(f"[Peach] skip '{open_name[:30]}' — known not on Peach "
                                    f"(no home lookup)")
                        match_dict = None
                    # PEACH: never load home to open a NON-active match we cannot resolve without
                    # one. Opening a Peach tab for a match with no direct game-details URL and no
                    # cached eid falls back to loading home to search the game list — a document
                    # GET, the single request Cloudflare rate-limits. For a background PRELOAD of a
                    # match that isn't even on Peach (e.g. 'Namibia v Vidarbha'), that speculative
                    # home GET is pure downside: it finds nothing and can 403, and that 403 sets a
                    # global cooldown that then starves the REAL active match. Observed 2026-07-10
                    # 16:37. Only the active match justifies a home GET to discover its own eid.
                    if (site_name == "Peach" and match_dict and open_name != active_name):
                        _u = _build_match_urls(match_dict).get(site_name, "")
                        _has_eid = ("/game-details/4/" in (_u or "")) or bool(
                            _peach_cached_eid(open_name))
                        if not _has_eid:
                            _not_found[open_name] = g.match_version
                            g.tab_pool_status.setdefault(site_name, {})[open_name] = \
                                "skipped preload (no eid — would reload home)"
                            logger.info(f"[Peach] skip preload '{open_name[:30]}' — no cached eid, "
                                        f"refusing a speculative home GET")
                            match_dict = None   # fall through, open nothing this tick
                    if match_dict:
                        url  = _build_match_urls(match_dict).get(site_name, "")
                        g.tab_pool_status.setdefault(site_name, {})[open_name] = "loading…"
                        if open_name == active_name:
                            ss.status = "opening tab…"
                        pg = None
                        # Computed BEFORE the try: the except below names it, and new_page()
                        # can fail first — an unbound local there would raise NameError and
                        # bury the very error it exists to report.
                        #
                        # 180s bounds the machine's work, for the reason given at the
                        # wait_for below. Under MANUAL_LOGIN _setup_page can additionally sit
                        # waiting MANUAL_LOGIN_TIMEOUT_S for a human, and a flat 180s cap would
                        # kill every manual login slower than three minutes — the wait could
                        # never win. Give the human a separate budget on top of the machine's.
                        _setup_timeout = 180 + (MANUAL_LOGIN_TIMEOUT_S if MANUAL_LOGIN else 0)
                        try:
                            # HARD TIMEOUT. new_page() has none of its own: against a CDP Chrome
                            # whose owning process died (or whose connection was half-closed) it
                            # awaits forever. The site task then hangs INSIDE the try with no
                            # exception, so the retry, the WAF backoff and the 3-strike browser
                            # restart below are all unreachable, and ss.status stays "opening tab…"
                            # for hours. Observed on Peach 2026-07-10: zero log lines for 8 min
                            # while every other book extracted once a second. A timeout turns the
                            # hang into the ordinary tab-open failure the recovery path handles.
                            pg = await asyncio.wait_for(ctx.new_page(), timeout=30)
                            await _stealth.apply_stealth_async(pg)
                            if site_name in ("SkyExch", "SkyExch(Prem)"):
                                pg.on("response", _on_score_response)
                                pg.on("response", _on_venue_response)
                            _setup_kw = {}
                            if site_name == "Peach":
                                _match_od = g.active_match.get("openDate", "") if open_name == active_name else ""
                                _match_od = _match_od or ""
                                for _m in g.discovered:
                                    if _m.get("name") == open_name:
                                        _match_od = _m.get("openDate", "") or _match_od
                                        break
                                _setup_kw["open_date"] = _match_od
                            # Bounded for the same reason: _setup_page's own goto/wait_for_function
                            # calls carry timeouts, but a dead CDP transport stalls before any of
                            # them arm. See _setup_timeout above the try for the budget.
                            await asyncio.wait_for(
                                scraper._setup_page(pg, url, open_name, **_setup_kw),
                                timeout=_setup_timeout)
                            try:
                                await pg.expose_function("__oddsReady", _odds_ready_cb)
                            except Exception:
                                pass   # already exposed on this page
                            tabs[open_name]   = pg
                            tab_hb[open_name] = time.monotonic()
                            g.tab_pool_status[site_name][open_name] = "ready"
                            logger.info(f"[{site_name}] Tab ready: {open_name[:30]}")
                        except Exception as exc:
                            # asyncio.TimeoutError stringifies to '' — the most common failure
                            # here logged as "[Peach] Tab open (Jersey v Nepal): " and nothing
                            # else, which says only that something took too long, not what.
                            # Fall back to the class name so a timeout is at least nameable.
                            _msg = str(exc) or f"{type(exc).__name__} after {_setup_timeout}s"
                            g.tab_pool_status.setdefault(site_name, {})[open_name] = \
                                f"err: {_msg[:50]}"
                            logger.error(f"[{site_name}] Tab open ({open_name[:25]}): {_msg}")
                            if pg:
                                try:   await pg.close()
                                except Exception: pass
                            # Store available-match hints for the sidebar
                            _exc_str = str(exc)
                            if "Available:" in _exc_str:
                                try:
                                    import ast as _ast
                                    _avail = _ast.literal_eval(
                                        _exc_str.split("Available:")[-1].strip()[:1000])
                                    if isinstance(_avail, list):
                                        g.scraper_found[site_name] = [
                                            {"name": _normalize_name(
                                                i.get("name","") if isinstance(i,dict) else str(i)),
                                             "eid": i.get("eid","") if isinstance(i,dict) else ""}
                                            for i in _avail if (i.get("name","") if isinstance(i,dict) else str(i))
                                        ]
                                except Exception:
                                    pass
                            # Browser/context closed — CDP Chrome was killed; restart immediately
                            if ("browser has been closed" in _exc_str
                                    or "context or browser has been closed" in _exc_str
                                    or "Target page, context or browser has been closed" in _exc_str):
                                logger.warning(f"[{site_name}] CDP context closed — triggering browser restart")
                                raise
                            # Match not listed on this site — stop retrying until match changes
                            if "not found" in _exc_str.lower() and "Available:" in _exc_str:
                                _not_found[open_name] = g.match_version
                                g.tab_pool_status.setdefault(site_name, {})[open_name] = \
                                    "not on this site"
                                logger.info(f"[{site_name}] '{open_name[:30]}' not available — skipping")
                                continue  # no sleep, no retry
                            # Session logged out on this origin (login form re-appeared). On a
                            # reCAPTCHA-gated origin automation cannot re-login, so record a cooldown
                            # — which FAILS OVER to an origin that is authenticated — instead of
                            # retrying a dead session. Observed 2026-07-10 17:03: peachexch logged
                            # out (needs manual reCAPTCHA login) while allpanelexch9 was logged in.
                            if "NotAuthenticated" in type(exc).__name__ or "not authenticated" in _exc_str.lower():
                                g.tab_pool_status.setdefault(site_name, {})[open_name] = \
                                    "logged out — needs manual login"
                                logger.warning(f"[{site_name}] not authenticated — cooling this "
                                               f"origin so failover picks a logged-in one")
                                if site_name == "Peach":
                                    _peach_waf_set("not authenticated (login form present)")
                                continue   # next tick: select_origin() switches to the other site
                            # Market DOM not rendered (already SPA-retried in _setup_page, and it is
                            # NOT a WAF page). Retrying the FULL setup every SETUP_RETRY reloads home
                            # each time — and it is those repeated home DOCUMENT GETs that trip the
                            # WAF (observed 2026-07-10 16:27: market-not-ready -> home reload -> 403).
                            # Back off much longer so we probe home rarely, not every 30s.
                            if "MarketDomNotReady" in type(exc).__name__ or "Market DOM not ready" in _exc_str:
                                g.tab_pool_status.setdefault(site_name, {})[open_name] = \
                                    "market not rendered — waiting"
                                logger.warning(f"[{site_name}] market DOM not rendered after SPA "
                                               f"retries — backing off 120s (avoids home-reload WAF)")
                                if open_name == active_name:
                                    await asyncio.sleep(120)
                                continue
                            # WAF/403 block: back off 10 min instead of hammering
                            _is_waf = "403" in _exc_str or "WAF" in _exc_str or "blocked" in _exc_str.lower()
                            backoff = 600 if _is_waf else SETUP_RETRY
                            if _is_waf:
                                g.tab_pool_status.setdefault(site_name, {})[open_name] = "WAF blocked — retry in 10 min"
                                logger.warning(f"[{site_name}] WAF block detected — backing off {backoff}s")
                                # Persist it, so a restart cannot reset the backoff and re-trigger
                                # the rate rule with an immediate navigation.
                                if site_name == "Peach":
                                    _peach_waf_set(_exc_str)
                            if open_name == active_name:
                                await asyncio.sleep(backoff)

                # ── Inject MutationObserver on active tab (once per switch) ─
                if active_name in tabs and _obs_tab != active_name:
                    _obs_tab = active_name
                    _odds_event.clear()
                    try:
                        await tabs[active_name].evaluate(_INJECT_OBSERVER_JS, _obs_sel)
                        logger.debug(f"[{site_name}] Observer → {active_name[:25]}")
                    except Exception as exc:
                        logger.debug(f"[{site_name}] Observer inject: {exc}")

                # ── Reset counters when active match changes ───────────────
                if active_name != _prev_active:
                    _is_match_switch = bool(_prev_active)  # False on initial startup
                    _prev_active = active_name
                    ss.snapshot  = None;  ss.poll_count = 0;  ss.error = ""
                    consecutive  = 0
                    if site_name in ("SkyExch", "SkyExch(Prem)"):
                        _cached_venue[0]   = None
                        _score_match_id[0] = None
                        _lineup_fetch_done[0] = False
                        _sr_roster.clear()
                        _recent_balls.clear()   # last-6-balls belong to the old match
                        if _is_match_switch:
                            # Only wipe wickets cache on a real match change, not on initial startup.
                            # On startup _prev_active is "" so we preserve the persisted cache.
                            _cached_wickets.clear()
                            _save_wickets_file({})
                    ss.status = ("live" if active_name in tabs
                                 else g.tab_pool_status.get(site_name, {})
                                      .get(active_name, "loading…"))

                # ── Extract from active tab ────────────────────────────────
                if active_name in tabs:
                    try:
                        await asyncio.wait_for(_odds_event.wait(), timeout=POLL_INTERVAL)
                    except asyncio.TimeoutError:
                        pass
                    _odds_event.clear()

                    try:
                        snap = await scraper._extract_from_page(tabs[active_name], active_name)
                        # SkyExch: fancy markets are suspended between deliveries (~10s).
                        # When suspended, the extractor returns 0 runners for "Normal".
                        # Preserve the last known Normal/session snapshot so player run
                        # values stay visible rather than disappearing every delivery.
                        # When Sportradar has at-crease info, only preserve runners for
                        # the current striker + non-striker — dismissed player rows drop
                        # the moment the next delivery event names a new batsman.
                        # Hard cap: 60 s, in case Sportradar data is delayed or absent.
                        if site_name in ("SkyExch", "SkyExch(Prem)") and ss.snapshot \
                                and ss.snapshot.match_name == active_name:
                            _sess_names = {"normal", "fancy", "fancy1"}
                            old_sess = [m for m in ss.snapshot.markets
                                        if m.market_name.lower() in _sess_names
                                        or "session" in m.market_name.lower()]
                            new_has_sess = any(m.market_name.lower() in _sess_names
                                               or "session" in m.market_name.lower()
                                               for m in snap.markets)
                            if new_has_sess:
                                _sess_live_ts[0] = time.monotonic()
                            elif old_sess and (time.monotonic() - _sess_live_ts[0]) < 60:
                                # Build surname set for current at-crease batsmen
                                _at_crease: set[str] = set()
                                _ls = g.live_score
                                if _ls:
                                    for _pkey in ("striker", "nonStriker"):
                                        _pinfo = _ls.get(_pkey) or {}
                                        _pname = _pinfo.get("name", "")
                                        if not _pname:
                                            continue
                                        _sur = (
                                            _pname.split(",", 1)[0] if "," in _pname
                                            else (_pname.split()[-1] if _pname.split() else "")
                                        ).strip().lower()
                                        _sur = re.sub(r"^[^a-z]+", "", _sur)
                                        if _sur:
                                            _at_crease.add(_sur[:10])
                                # Filter each session market: keep only active-batsman runners.
                                # If no Sportradar data yet, keep all runners (graceful fallback).
                                _filtered_sess: list[MarketOdds] = []
                                for _sm in old_sess:
                                    if not _at_crease:
                                        _filtered_sess.append(_sm)
                                    else:
                                        _kept = [r for r in _sm.runners
                                                 if any(s in r.name.lower() for s in _at_crease)]
                                        if _kept:
                                            _filtered_sess.append(
                                                MarketOdds(market_name=_sm.market_name,
                                                           runners=_kept))
                                if _filtered_sess:
                                    snap = SiteSnapshot(
                                        site=snap.site,
                                        match_name=snap.match_name,
                                        markets=snap.markets + _filtered_sess,
                                    )
                        ss.snapshot     = snap
                        ss.status       = "live";  ss.error = ""
                        ss.setup_done   = True
                        ss.poll_count  += 1
                        ss.last_updated = datetime.now()
                        consecutive     = 0
                        tab_hb[active_name] = time.monotonic()
                        # A successful extract PROVES the block is over. Clear the persisted
                        # cooldown so the next restart is not needlessly throttled. Keyed on the
                        # file EXISTING, not on time remaining: an already-expired file must still
                        # be tidied, or -Status keeps reporting a stale artefact forever.
                        if site_name == "Peach" and _peach_waf_present():
                            _peach_waf_clear()
                    except Exception as exc:
                        consecutive += 1
                        ss.error = str(exc)[:100]
                        logger.warning(f"[{site_name}] Extract #{consecutive} "
                                       f"({active_name[:20]}): {exc}")
                        if consecutive >= 3:
                            ss.status = "restarting browser…"
                            break
                        ss.status = "recovering…"
                        try:
                            _url = _build_match_urls(g.active_match).get(site_name, "")
                            _rec_kw = {"open_date": g.active_match.get("openDate", "") or ""} if site_name == "Peach" else {}
                            await asyncio.wait_for(
                                scraper._setup_page(tabs[active_name], _url, active_name, **_rec_kw),
                                timeout=180)   # never let re-setup hang the loop either
                            _obs_tab = ""   # force observer re-inject next tick
                            ss.status = "live (recovered)";  ss.error = "";  consecutive = 0
                        except Exception as exc2:
                            logger.error(f"[{site_name}] Re-setup: {exc2}")
                            ss.status = "restarting browser…"
                            break
                else:
                    if not active_name:
                        ss.status = "no match selected"
                    await asyncio.sleep(0.5)

                # ── Heartbeat idle tabs ────────────────────────────────────
                now = time.monotonic()
                for hb_name, hb_page in list(tabs.items()):
                    if hb_name == active_name:
                        continue
                    if now - tab_hb.get(hb_name, 0) > HEARTBEAT_SECS:
                        try:
                            await hb_page.evaluate("1")
                            tab_hb[hb_name] = now
                        except Exception as exc:
                            logger.warning(f"[{site_name}] Heartbeat failed "
                                           f"({hb_name[:20]}): {exc}")
                            try:   await hb_page.close()
                            except Exception: pass
                            tabs.pop(hb_name, None)
                            g.tab_pool_status.get(site_name, {}).pop(hb_name, None)

                # ── Periodic score reload for SkyExch (get fresh match_timeline) ──
                # Sportradar only sends delivery events + score on a full page load.
                # Reload every 5 min so score stays current across innings changes.
                # 120s was too aggressive — frequent reloads triggered SkyExch bot
                # detection, causing the page context to close and restart the browser.
                if site_name.startswith("SkyExch") and tabs:
                    if now - _score_reload_ts[0] > 300:
                        _score_reload_ts[0] = now
                        reload_name = active_name if active_name in tabs else next(iter(tabs), None)
                        if reload_name:
                            try:
                                pg = tabs[reload_name]
                                if not pg.is_closed():
                                    await pg.reload(wait_until="domcontentloaded", timeout=20000)
                                    _obs_tab = ""
                                    consecutive = 0   # post-reload blip shouldn't count as failure
                                    logger.info(f"[{site_name}] Periodic score reload")
                            except Exception as _re:
                                logger.debug(f"[{site_name}] Score reload error: {_re}")

        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.error(f"[{site_name}] Browser error: {exc}")
            ss.status = "restarting…";  ss.error = str(exc)[:100]
        finally:
            if _cdp_browser:
                # CDP mode: closing the connection leaves Chrome running intentionally.
                try:   await _cdp_browser.close()
                except Exception: pass
            elif browser:
                try:   await browser.close()
                except Exception: pass
            elif ctx:
                try:   await ctx.close()
                except Exception: pass

        await asyncio.sleep(5)


async def _discover_matches(pw) -> None:
    """
    Background coroutine: every 5 minutes, open a short-lived SkyExch session,
    scrape the cricket listing page, and update g.discovered with real matches.

    URL construction (all exchanges share the same Betfair event ID):
      SkyExch   → /exchange/member/fullMarket?eventType=4&eventId=EID&marketId=MID
      TomExch   → /sports/eventmarkets/EID
      LuckyExch   → /sport/4/e/EID
    """
    g       = _get_G()
    scraper = SCRAPERS["SkyExch"]
    REFRESH = 300   # seconds between discovery refreshes

    while True:
        browser = None
        try:
            g.discovery_status = "discovering..."
            # BOUND launch + login. These awaits have no internal timeout, and when the network is
            # SUSPENDED (laptop sleep) they never return — so the `while True` loop, which otherwise
            # retries every 5 min, hangs indefinitely. Observed 2026-07-11: the machine slept, the
            # 00:24 cycle hung mid-login, and discovery made ZERO further attempts for 18 HOURS while
            # the scrapers (a separate task) recovered fine — so the feed looked healthy while the
            # match list silently froze on the previous night's fixtures. A timeout turns the hang
            # into a caught error the loop's `except` already handles, so it retries on the next tick.
            browser = await asyncio.wait_for(pw.chromium.launch(headless=HEADLESS), timeout=60)
            ctx     = await scraper._build_context(browser)
            pg      = await ctx.new_page()
            await _stealth.apply_stealth_async(pg)
            await asyncio.wait_for(scraper._login(pg), timeout=90)

            found: dict[str, dict] = {}   # eventId → match dict

            # Capture openDate / name from API responses
            async def on_resp(response):
                url = response.url
                if _SKY_BASE not in url:
                    return
                if "json" not in response.headers.get("content-type", ""):
                    return
                try:
                    body = await response.json()
                    _parse_api_events(body, found)
                except Exception:
                    pass

            pg.on("response", on_resp)

            async def _scrape_page_links(label: str, inplay: bool = False) -> None:
                """Extract all match links from the current page and merge into found.

                inplay=True marks every match found here as currently live — the
                /inplay page lists only in-progress matches, so this flag lets the
                build step keep ongoing games (incl. multi-day Tests) while dropping
                finished ones whose start time is hours in the past.
                """
                matches = await pg.evaluate(_DISCOVER_JS)
                for dm in matches:
                    eid = dm["eventId"]
                    nm  = _normalize_name(dm.get("name", ""))
                    if eid not in found:
                        found[eid] = {}
                    # only overwrite name if we got a better (longer) one
                    prev_nm = found[eid].get("name", "")
                    if len(nm) > len(prev_nm):
                        found[eid]["name"] = nm
                    found[eid].setdefault("eventId",  eid)
                    found[eid].setdefault("marketId", dm.get("marketId", ""))
                    found[eid].setdefault("time",     dm.get("time", ""))
                    if inplay:
                        found[eid]["inplay"] = True
                logger.info(f"[discovery] {label}: {len(matches)} DOM links")

            # ── 1. Cricket lobby (most reliable source for all cricket events) ──
            await pg.goto(f"{_SKY_BASE}/exchange/member/index.jsp?eventType=4",
                          timeout=20000, wait_until="domcontentloaded")
            await pg.wait_for_timeout(4000)
            await _scrape_page_links("cricket-lobby")

            # ── 2. In-play page ───────────────────────────────────────────────
            await pg.goto(f"{_SKY_BASE}/exchange/member/inplay",
                          timeout=20000, wait_until="domcontentloaded")
            await pg.wait_for_timeout(3000)
            await _scrape_page_links("inplay", inplay=True)

            # ── 2. Cricket listing — click every date tab ─────────────────────
            await pg.goto(f"{_SKY_BASE}/exchange/member/cricket",
                          timeout=20000, wait_until="domcontentloaded")
            await pg.wait_for_timeout(4000)
            await _scrape_page_links("cricket/default")

            for tab_text in ("Today", "Tomorrow", "Upcoming", "Future", "Next 24hrs", "In-Play"):
                try:
                    loc = pg.get_by_text(tab_text, exact=False).first
                    if await loc.count() > 0:
                        await loc.click()
                        await pg.wait_for_timeout(2500)
                        await _scrape_page_links(
                            f"cricket/{tab_text}",
                            inplay=(tab_text == "In-Play"),
                        )
                except Exception:
                    pass

            # ── 3. Upcoming events page ───────────────────────────────────────
            try:
                await pg.goto(f"{_SKY_BASE}/exchange/member/upcomingEvents",
                              timeout=15000, wait_until="domcontentloaded")
                await pg.wait_for_timeout(3000)
                await _scrape_page_links("upcomingEvents")
            except Exception:
                pass

            # ── 4. Cricket page again after all tab clicks (API collects more) ─
            await pg.goto(f"{_SKY_BASE}/exchange/member/cricket",
                          timeout=15000, wait_until="domcontentloaded")
            await pg.wait_for_timeout(4000)
            await _scrape_page_links("cricket/final")

        except Exception as exc:
            g.discovery_status = f"error: {exc!s:.60}"
            logger.warning(f"[discovery] {exc}")
            found = {}
        finally:
            if browser:
                try:
                    await browser.close()
                except Exception:
                    pass

        # Build discovered list — skip entries without a name or that are finished.
        # A match is dropped when it started more than STALE_HRS ago AND is not on
        # the in-play page — i.e. it has run its course. In-play matches are always
        # kept (covers ongoing ODIs and multi-day Tests whose start time is old),
        # and matches with a future/recent start time are kept as upcoming.
        STALE_HRS = 3.0
        _now = datetime.now(timezone.utc)
        built = []
        _dropped = 0
        for eid, m in found.items():
            nm = _normalize_name(m.get("name", "").strip())
            if not nm or len(nm) < 4:
                continue

            if not m.get("inplay"):
                od_raw = (m.get("openDate") or "").replace("Z", "")
                if od_raw:
                    try:
                        od_dt = datetime.fromisoformat(od_raw)
                        if od_dt.tzinfo is None:
                            od_dt = od_dt.replace(tzinfo=timezone.utc)
                        if (_now - od_dt).total_seconds() > STALE_HRS * 3600:
                            _dropped += 1
                            continue   # started hours ago, not live → finished
                    except ValueError:
                        pass   # unparseable date → keep (don't over-filter)

            mid = m.get("marketId", "")
            built.append({
                "name":      nm,
                "eventId":   eid,
                "marketId":  mid,
                "openDate":  m.get("openDate", ""),
                "time":      m.get("time", ""),
                "inplay":    bool(m.get("inplay")),
                "urls":      _make_urls(eid, mid),
            })
        if _dropped:
            logger.info(f"[discovery] Filtered out {_dropped} finished match(es)")

        # Sort: live/in-play first, then by openDate (soonest upcoming next)
        def _sort_key(m):
            od = m.get("openDate") or m.get("time") or "9999"
            return (0 if m.get("inplay") else 1, od)

        built.sort(key=_sort_key)

        if built:
            g.discovered       = built
            g.discovery_ts     = datetime.now()
            g.discovery_status = f"ok — {len(built)} match{'es' if len(built)!=1 else ''}"
            logger.info(f"[discovery] Found {len(built)} matches: "
                        + ", ".join(m["name"][:30] for m in built))
        else:
            g.discovery_status = "ok — 0 matches (will retry)"

        await asyncio.sleep(REFRESH)


def _normalize_name(name: str) -> str:
    """
    Clean up match names coming from any source.
      "OmanvHong Kong"      → "Oman v Hong Kong"
      "BahrainvSingapore"   → "Bahrain v Singapore"
      "India  vs  England"  → "India v England"
      "DC  v  KKR"          → "DC v KKR"
    """
    if not name:
        return name
    # collapse multiple spaces first
    name = re.sub(r'\s+', ' ', name).strip()
    # "vs" → "v"
    name = re.sub(r'\bvs\b', 'v', name, flags=re.I)
    # fix missing spaces: "TeamAvTeamB" or "teamvTeam"
    name = re.sub(r'([A-Za-z])v([A-Z])', r'\1 v \2', name)
    # ensure single spaces around v
    name = re.sub(r'\s+v\s+', ' v ', name)
    return name.strip()


def _parse_api_events(body, found: dict) -> None:
    """Walk any SkyExch JSON response and collect cricket event data."""
    def walk(obj, depth=0):
        if depth > 12 or not isinstance(obj, (dict, list)):
            return
        if isinstance(obj, list):
            for x in obj:
                walk(x, depth + 1)
            return

        eid  = (obj.get("eventId") or obj.get("event_id") or obj.get("id"))
        name = (obj.get("eventName") or obj.get("name") or
                obj.get("matchName") or obj.get("event_name") or "")
        etype = str(obj.get("eventTypeId") or obj.get("sportId") or
                    obj.get("sport_id") or obj.get("eventType") or "")
        sport = str(obj.get("sportName") or obj.get("sport") or "").lower()
        is_cricket = etype == "4" or "cricket" in sport

        if eid and name and len(str(name)) > 3 and is_cricket:
            eid_s = str(eid)
            try:
                if int(eid_s) <= 0:   # skip virtual / SRL (negative IDs)
                    return
            except ValueError:
                pass
            if eid_s not in found:
                found[eid_s] = {}
            od = (obj.get("openDate") or obj.get("startTime") or
                  obj.get("eventDate") or obj.get("matchTime") or "")
            found[eid_s].update({
                "eventId":  eid_s,
                "name":     _normalize_name(str(name)[:80]),
                "openDate": str(od)[:19],
            })

        for v in obj.values():
            walk(v, depth + 1)

    walk(body)


# Module-level lock — prevents duplicate _async_main threads even when
# multiple Streamlit sessions render simultaneously.
_BG_LOCK = threading.Lock()


def _capture_scraper_found(exc_str: str, site_name: str, g) -> None:
    """Parse 'Available: [...]' from a MatchNotOnPlatform exception and store
    the match list so the dropdown can offer those matches to the user."""
    if "Available:" not in exc_str:
        return
    try:
        import ast as _ast
        raw  = exc_str.split("Available:")[-1].strip()
        data = _ast.literal_eval(raw[:1200])
        if not isinstance(data, list):
            return
        entries = []
        for item in data:
            if isinstance(item, dict):
                entries.append({
                    "name": _normalize_name(item.get("name", "")),
                    "eid":  item.get("eid", ""),
                })
            elif isinstance(item, str) and len(item) > 3:
                entries.append({"name": _normalize_name(item), "eid": ""})
        if entries:
            g.scraper_found[site_name] = entries
    except Exception:
        pass


async def _async_main() -> None:
    _get_G().match_version = 1   # kick all site pollers to start

    # ONE shared Playwright instance — avoids cross-instance driver conflicts
    async with async_playwright() as pw:
        tasks = [
            asyncio.create_task(_run_site(sn, sc, pw), name=f"poll-{sn}")
            for sn, sc in SCRAPERS.items()
        ]
        # Discovery runs alongside the site pollers
        tasks.append(asyncio.create_task(_discover_matches(pw), name="discovery"))
        await asyncio.gather(*tasks)


def _write_live_export() -> None:
    """Write the 8530 edge-tool feed (data/live/live_odds.json) from the shared scraper
    state. Runs on the SCRAPER daemon path (see _ensure_bg / _export_writer_loop), not the
    html-render path — so the feed keeps flowing on a headless restart with no visible
    browser tab, and a table/html error can't stop it. Purely additive: dumps the already-
    normalized merged odds (Premium + session on the SAME base key) plus the live score,
    and does the per-book freeze detection + stale-tab reload that used to live in _build.
    """
    global _EXPORT_LAST_MATCH
    g   = _get_G()
    now = datetime.now().strftime("%H:%M:%S")
    # One-shot match-switch request from newdash's dropdown.
    _req_f = _MATCH_REQUEST
    if _req_f.exists():
        try:
            _req_name = json.loads(_req_f.read_text(encoding="utf-8")).get("name")
            if _req_name and _req_name != g.active_match.get("name"):
                _m = _find_match_for_pool(_req_name)
                if _m:
                    set_active_match(_m)
                    logger.info(f"[export] newdash requested match → {_req_name}")
        except Exception as _req_err:
            logger.warning(f"[export] bad match_request, ignoring: {_req_err!r}")
        finally:
            try: _req_f.unlink()
            except Exception: pass

    # On a match switch every book legitimately re-navigates; wipe stale freeze
    # timestamps so a book that simply hasn't reconnected yet isn't flagged frozen and
    # needlessly force-reopened. Single-writer: only this thread touches these dicts.
    _cur_match = g.active_match.get("name") or ""
    if _cur_match != _EXPORT_LAST_MATCH:
        _PREV_SITE_CELLS.clear(); _SITE_CHANGE_TS.clear(); _SITE_RELOAD_TS.clear()
        _CELL_PREV.clear(); _CELL_CHANGE_TS.clear()
        _EXPORT_LAST_MATCH = _cur_match

    _nowf = time.time()
    _exp_rows = {}
    _cur_site_cells: dict = {}
    _cur_cell_keys = set()
    for _b, _row in build_data().items():
        _exp_rows[_b] = {}
        for _col, _v in _row.items():
            # Freshness/freeze keyed on the core price fields only ([0:6] =
            # back, lay, nb, nl, oo, uo). Size fields ([6:8] = back_size, lay_size)
            # are excluded so a bet-limit tick doesn't reset a cell's lag/freeze.
            _sig = tuple(_v[:6])
            _cur_site_cells.setdefault(_col, {})[_b] = _sig
            _ck = (_col, _b)
            _cur_cell_keys.add(_ck)
            if _CELL_PREV.get(_ck) != _sig:      # this cell's value changed -> it's fresh now
                _CELL_PREV[_ck] = _sig
                _CELL_CHANGE_TS[_ck] = _nowf
            _exp_rows[_b][_col] = list(_v)        # per-cell lag appended below
    # forget cells that vanished (market removed / player left the book) so state stays bounded
    for _dead in [_k for _k in _CELL_CHANGE_TS if _k not in _cur_cell_keys]:
        _CELL_CHANGE_TS.pop(_dead, None); _CELL_PREV.pop(_dead, None)
    # Per-cell lag RELATIVE TO ITS OWN BOOK: a runner frozen while its peers on the same book
    # keep moving has settled/suspended (dismissed player, closed market). Emit that lag as
    # element [6]; the consumer drops laggy cells from detection. (A whole book freezing —
    # e.g. a disconnected socket — is caught separately as stale_sites below.)
    _book_fresh: dict = {}
    for (_site, _base), _ts in _CELL_CHANGE_TS.items():
        if _ts > _book_fresh.get(_site, 0):
            _book_fresh[_site] = _ts
    for _b, _cols in _exp_rows.items():
        for _col in _cols:
            _lag = _book_fresh.get(_col, _nowf) - _CELL_CHANGE_TS.get((_col, _b), _nowf)
            # Insert lag at index [6] so the cell tuple stays
            # [back, lay, nb, nl, oo, uo, lag, back_size, lay_size]. Consumers that
            # only read [:6] and [6] are unaffected; size lives at [7]/[8] (optional).
            _cols[_col].insert(6, round(max(0.0, _lag), 1))
    # ── per-book freeze detection ──────────────────────────────
    for _site, _cells in _cur_site_cells.items():
        if _PREV_SITE_CELLS.get(_site) != _cells:
            _SITE_CHANGE_TS[_site] = _nowf
        _PREV_SITE_CELLS[_site] = _cells
    _freshest = max(_SITE_CHANGE_TS.values(), default=_nowf)
    _stale_sites = sorted(_s for _s, _ts in _SITE_CHANGE_TS.items()
                          if _freshest - _ts > _FREEZE_SECS)
    # `_stale_sites` (cells unchanged > _FREEZE_SECS) is kept for REPORTING only. We NO LONGER
    # force-reopen on it, and the history of that action is instructive:
    #   - Original: reload any book whose cells stopped changing. But "cells stopped changing" is
    #     ambiguous — a DEAD socket looks identical to STATIC ODDS (a match near its end barely
    #     reprices). It tore down healthy books.
    #   - Then (my 2026-07-10 fix): reload only while STILL EXTRACTING, on the theory that
    #     extracting + static = a stalled socket. That was exactly backwards. A book that is
    #     successfully extracting markets has a LIVE socket; static values just mean static odds.
    #     Observed the same day on England W v India W (23 overs, ending): allpanel was extracting
    #     7 markets/sec, got force-reopened anyway, and the re-navigation cascaded into a false
    #     "logged out" that cooled a working origin for 600s.
    # A genuinely dead socket STOPS extracting (ss.last_updated goes stale), and that is already
    # handled by the extract-failure path (consecutive >= 3 -> browser restart), which keys on
    # extraction actually failing, not on odds being static. So force-reopen is redundant AND
    # destabilising. Removed. The consumer already discards static cells via per-cell lag, and a
    # dead book via book_age.
    _sc = g.live_score or {}
    # Selectable matches with live/in-play status, fed from the same SkyExch discovery
    # the dashboard uses (LIVE matches first, finished active match not pinned to top).
    _meta, _seen = [], set()
    for _mm in ((g.discovered or []) + [g.active_match] + list(g.selected_matches)):
        if not isinstance(_mm, dict):
            continue
        _nm = _mm.get("name")
        if not _nm or _nm in _seen:
            continue
        _seen.add(_nm)
        # eid = the SkyExch/Betfair eventId that discovery already resolved for this match.
        # It is the key size_feed.py needs to poll the exchanges' PUBLIC size endpoints, and
        # without it that feed idles at "awaiting_event_id" forever: no arb ever carries a
        # fillable size, and every exec_report net stays an unprovable UPPER BOUND. We have
        # known this id all along and simply never exported it. "" when discovery has none.
        _meta.append({"name": _nm, "inplay": bool(_mm.get("inplay")),
                      "open": _mm.get("openDate") or "",
                      "eid": str(_mm.get("eventId") or "")})
    _meta.sort(key=lambda m: (0 if m["inplay"] else 1, m["open"]))
    _names = [m["name"] for m in _meta]
    # Seconds since each book's last SUCCESSFUL extract. This is the freshness signal the
    # consumer actually needs. The per-cell lag at [6] is lag-since-last-CHANGE relative to
    # its own book, which cannot see a book that died: when extraction fails, every cell on
    # that book freezes together, so the book's freshest change is equally old and EVERY
    # frozen cell reports lag ~= 0, i.e. maximally fresh. `ss.last_updated` is only advanced
    # on a successful extract (a failed one leaves the old snapshot in place), so this
    # detects a dead book immediately instead of after the 25s stale_sites window.
    _book_age = {}
    for _site in SITE_ORDER:
        _st = g.site_states.get(_site)
        _lu = getattr(_st, "last_updated", None) if _st else None
        if _lu is not None:
            _book_age[_site] = round(max(0.0, time.time() - _lu.timestamp()), 1)
    _exp = {
        "active":  g.active_match.get("name", ""),
        "matches": _names,
        "matches_meta": _meta,
        "fmt":     _sc.get("maxOvers"),
        "score":   (f"{_sc.get('teamHome','')} {_sc.get('over',0)}.{_sc.get('ball',0)}"
                    if _sc else ""),
        "overs":   (f"{_sc.get('over',0)}.{_sc.get('ball',0)}/{_sc.get('maxOvers','')} Ov"
                    if _sc else ""),
        "last6":   _sc.get("lastBalls", []),
        "ts":      now,
        "data":    _exp_rows,
        "stale_sites": _stale_sites,   # books whose tab froze (stale odds)
        "book_age":    _book_age,      # site -> seconds since its last SUCCESSFUL extract
        "match_info": g.match_info,    # toss + XI from Sportradar (None until delivered)
    }
    # Atomic write: tmp + replace, so a concurrent reader never sees a torn JSON file.
    _LIVE_ODDS.parent.mkdir(parents=True, exist_ok=True)
    _tmp = _LIVE_ODDS.with_name(_LIVE_ODDS.name + ".tmp")
    _tmp.write_text(json.dumps(_exp), encoding="utf-8")
    # Windows: MoveFileEx raises a sharing violation if a reader/indexer holds the file
    # open for that instant — retry briefly before conceding this cycle (reader unharmed).
    for _attempt in range(3):
        try:
            _tmp.replace(_LIVE_ODDS)
            break
        except PermissionError:
            if _attempt == 2:
                raise
            time.sleep(0.05)


def _export_writer_loop() -> None:
    """Daemon: refresh the 8530 feed on a fixed cadence, independent of any UI session
    or html render. This is what makes the feed survive a headless 8501 restart.

    Two invariants, both learned the hard way:

    1. The heartbeat runs FIRST and independently of the export. It used to run only after a
       successful `_write_live_export()`, so a transient write failure (an antivirus scan or a
       reader holding live_odds.json — precisely what the 3x PermissionError retry exists for)
       stopped the heartbeat. Thirty such cycles is 15s, the lock goes stale, and a second
       process claims it while this one is perfectly alive.

    2. We only write while we OWN the lock. The write used to be unconditional and `_ensure_bg`
       has no path that demotes a running stack, so after (1) handed ownership away, BOTH
       processes kept writing the same file forever — each with its own browsers and its own
       staleness. The consumer would see the feed flip between two disagreeing views of the
       market twice a second, which is a fabricated-arb machine.
    """
    lost_owner = False
    while True:
        try:
            _heartbeat_owner()                  # keep our claim warm, whatever the export does
            if _owner_status() == "other":
                if not lost_owner:
                    logger.warning(
                        "[export] another process owns the scraper stack — SUSPENDING feed "
                        "writes. Two writers would make the 8530 feed alternate between two "
                        "disagreeing snapshots of the market."
                    )
                    lost_owner = True
            else:
                if lost_owner:
                    logger.info("[export] reclaimed the scraper-owner lock — resuming feed writes")
                    lost_owner = False
                _write_live_export()
        except Exception as _exp_err:
            logger.warning(f"[export] write to 8530 feed FAILED: {_exp_err!r}")
        time.sleep(REFRESH_SECS)


def _ensure_bg() -> None:
    # Thread-name checks survive Streamlit hot-reload / module re-import; the cross-process
    # owner lock ensures only ONE scraper stack runs (engine OR a Streamlit session). Both
    # the scraper AND the export writer start here (the reliable path), so the 8530 feed no
    # longer depends on a page render — a keep-alive session is enough to get data flowing.
    have_scraper = any(t.name == "scraper-bg"   and t.is_alive() for t in threading.enumerate())
    have_export  = any(t.name == "export-writer" and t.is_alive() for t in threading.enumerate())
    if have_scraper and have_export:
        return                     # we already own & run it; the export-writer heartbeats
    if not _claim_owner():
        return                     # another process owns the stack -> we stay a viewer
    with _get_G().bg_lock:
        if not any(t.name == "export-writer" and t.is_alive() for t in threading.enumerate()):
            threading.Thread(target=_export_writer_loop,
                             daemon=True, name="export-writer").start()
        if not any(t.name == "scraper-bg" and t.is_alive() for t in threading.enumerate()):
            threading.Thread(target=lambda: asyncio.run(_async_main()),
                             daemon=True, name="scraper-bg").start()


# ── CSS ───────────────────────────────────────────────────────────────────────
_CSS = """
<style>
[data-testid="stAppViewContainer"] { background:#0d1117; }
[data-testid="stHeader"]           { display:none; }
[data-testid="stDecoration"]       { display:none; }
.main .block-container             { padding-top:.5rem; max-width:1300px; }
section[data-testid="stSidebar"]   { display:none; }
#MainMenu, footer                  { visibility:hidden; }
div[data-testid="stToolbar"]       { display:none; }
html,body,[class*="css"]           { font-family:'Segoe UI',system-ui,sans-serif; }

/* Excel grid */
.xwrap { overflow-x:auto; border:2px solid #30363d; border-radius:8px; margin-top:10px; }
.xtbl  { width:100%; border-collapse:collapse; font-size:.88rem; background:#161b27; table-layout:fixed; }

.xtbl .col-lbl  { width:185px; }
.xtbl .col-site { width:150px; }
.xtbl .col-prem { width:165px; }

.xtbl .h-site {
    background:#1c2538; color:#e6edf3; font-size:.8rem; font-weight:700;
    text-align:center; padding:11px 6px; border:1px solid #30363d; white-space:nowrap;
}
.xtbl .h-site.prem { color:#e6edf3; border-left:1px solid #30363d; }
.xtbl .h-lbl {
    background:#1c2538; color:#7d8590; font-size:.65rem; font-weight:700;
    text-transform:uppercase; letter-spacing:.7px;
    text-align:left; padding:11px 14px; border:1px solid #30363d;
}
.xtbl .h-sub {
    background:#131c2b; color:#7d8590; font-size:.58rem; font-weight:600;
    text-transform:uppercase; letter-spacing:.4px; text-align:center;
    padding:4px 6px; border:1px solid #30363d; border-top:none;
}
.xtbl .h-sub.prem { color:#7d8590; border-left:1px solid #30363d; }

/* Section separators */
.xtbl .sect td {
    background:#0a1423!important; color:#388bfd;
    font-size:.62rem; font-weight:700; text-transform:uppercase; letter-spacing:1px;
    padding:5px 14px; border-top:2px solid #30363d; border-bottom:1px solid #30363d;
}

/* Data cells */
.xtbl td { border:1px solid #21262d; vertical-align:middle; text-align:center; padding:0; }
.xtbl tr:nth-child(even) td { background:#0d1117; }
.xtbl tr:hover td { filter:brightness(1.09); }
.xtbl tr:last-child td { border-bottom:none; }

.xtbl .td-lbl {
    text-align:left; padding:10px 14px;
    font-weight:500; font-size:.88rem; color:#e6edf3;
    border-right:2px solid #30363d!important; border-left:none!important;
    white-space:nowrap; overflow:hidden;
}
.xtbl tr:nth-child(even) .td-lbl { background:#0d1117; }

/* Value block inside cell */
.cv { display:flex; flex-direction:column; align-items:center;
      justify-content:center; gap:3px; padding:8px 6px; min-height:46px; }
.vy { color:#58a6ff; font-size:.85rem; font-weight:600; white-space:nowrap; }
.vn { color:#f85149; font-size:.80rem; font-weight:500; white-space:nowrap; }
.ve { color:#3d444d; font-size:.9rem; }
/* Premium over/under — same look as the YES/NO values in normal columns.
   Label (O/U) and odds (@x.xx) are muted so the line number reads first;
   tabular-nums keeps digits aligned across rows. */
.vo { color:#58a6ff; font-size:.85rem; font-weight:600; white-space:nowrap; }
.vu { color:#f85149; font-size:.80rem; font-weight:500; white-space:nowrap; }
.vo, .vu { display:inline-flex; align-items:baseline; gap:3px;
           font-variant-numeric:tabular-nums; }
.pv-l { font-size:.58rem; font-weight:700; color:#7d8590;
        text-transform:uppercase; letter-spacing:.6px; }
.pv-a { font-size:.72rem; font-weight:500; color:#7d8590; }

/* Best highlights */
.xtbl td.by  { background:#0b2040!important; border:1px solid #1f6feb!important; }
.xtbl td.bn  { background:#251000!important; border:1px solid #8a4500!important; }
.xtbl td.by  .vy { color:#fff; font-weight:800; background:#1f6feb;
                   border-radius:3px; padding:1px 6px; }
.xtbl td.bn  .vn { color:#fff; font-weight:800; background:#b5620a;
                   border-radius:3px; padding:1px 6px; }
.xtbl td.prem-td { border-left:1px solid #30363d!important; }

/* Status strip */
.ss  { display:flex; gap:6px; flex-wrap:wrap; margin:8px 0 6px; }
.sc  { display:inline-flex; align-items:center; gap:4px;
       background:#21262d; border:1px solid #30363d;
       border-radius:20px; padding:3px 10px; font-size:.7rem; }
.dot { width:7px; height:7px; border-radius:50%; display:inline-block; }
.dl  { background:#3fb950; box-shadow:0 0 5px #3fb950; }
.dw  { background:#d29922; box-shadow:0 0 4px #d29922; }
.de  { background:#f85149; }
.dn  { background:#f85149; }

/* Title bar */
.tb  { display:flex; align-items:center; justify-content:space-between;
       background:#161b27; border:1px solid #30363d; border-radius:10px;
       padding:10px 18px; margin-bottom:8px; }
.tb-l  { display:flex; align-items:center; gap:12px; }
.tb-mn { font-size:1.05rem; font-weight:700; color:#e6edf3; }
.tb-ts { font-size:.7rem; color:#7d8590; }
.tb-r  { font-size:.68rem; color:#7d8590; text-align:right; line-height:1.6; }

/* Legend */
.leg { display:flex; gap:14px; flex-wrap:wrap; font-size:.68rem;
       color:#7d8590; margin-top:8px; }
.li  { display:inline-flex; align-items:center; gap:4px; }
.lb  { width:9px; height:9px; border-radius:2px; display:inline-block; }

/* Live score bar */
.sbar {
    background:#0a1423; border:1px solid #1f6feb; border-radius:8px;
    padding:8px 16px; margin-bottom:6px;
    display:flex; align-items:center; gap:12px; flex-wrap:wrap;
}
.sbar-lbl { color:#7d8590; font-size:.65rem; font-weight:700;
            text-transform:uppercase; letter-spacing:.8px; white-space:nowrap; }
.sbar-inn { color:#e6edf3; font-size:.88rem; font-weight:600; }
.sbar-desc { color:#7d8590; font-size:.75rem; }

/* Toss / match time bar */
.tbar {
    background:#0d1117; border:1px solid #30363d; border-radius:8px;
    padding:6px 16px; margin-bottom:6px;
    display:flex; align-items:center; gap:10px; flex-wrap:wrap;
    font-size:.8rem;
}
.tbar-t { color:#f0883e; font-weight:700; white-space:nowrap; }

/* ── Pre-load expander: force dark theme regardless of system setting ── */
[data-testid="stExpander"] {
    border:1px solid #30363d !important;
    border-radius:8px !important;
    background:#161b27 !important;
}
[data-testid="stExpander"] summary {
    background:#1c2538 !important;
    color:#e6edf3 !important;
    font-weight:600 !important;
    font-size:.85rem !important;
    padding:10px 16px !important;
    border-radius:8px !important;
}
[data-testid="stExpander"][open] summary,
details[open] > summary { border-radius:8px 8px 0 0 !important; }
[data-testid="stExpanderDetails"] {
    background:#0d1117 !important;
    padding:14px !important;
    border-top:1px solid #30363d !important;
}
/* Checkbox label text — force bright colour */
[data-testid="stCheckbox"] p,
[data-testid="stCheckbox"] span,
[data-testid="stCheckbox"] label {
    color:#c9d1d9 !important;
    font-size:.85rem !important;
}
[data-testid="stCheckbox"]:hover p,
[data-testid="stCheckbox"]:hover span { color:#e6edf3 !important; }
/* Caption inside expander */
[data-testid="stExpanderDetails"] [data-testid="stCaptionContainer"] p {
    color:#8b949e !important;
    font-size:.75rem !important;
}
/* Pre-load card styles */
.pl-active {
    display:flex; align-items:center; justify-content:space-between;
    background:#0f2d1f; border:1px solid #1a7f37; border-radius:6px;
    padding:7px 12px; margin-bottom:4px;
    font-size:.84rem; color:#3fb950; font-weight:600;
}
.pl-tab-chip {
    display:inline-block; font-size:.68rem; font-weight:600;
    border-radius:10px; padding:2px 8px; white-space:nowrap;
}
.pl-chip-ready { background:#0f2d1f; color:#3fb950; border:1px solid #1a7f37; }
.pl-chip-load  { background:#1c1a00; color:#d29922; border:1px solid #9e6a03; }
.pl-chip-err   { background:#2d0f0f; color:#f85149; border:1px solid #8a1f1f; }
.pl-chip-none  { background:#161b27; color:#7d8590;  border:1px solid #30363d; }
.pl-status-row { display:flex; align-items:center; gap:6px; margin:2px 0; flex-wrap:wrap; }
.pl-site-lbl   { color:#7d8590; font-size:.68rem; min-width:72px; }
.tbar-s { color:#7d8590; }
/* Player-run compact cell */
.pr-cell { display:flex; flex-wrap:wrap; gap:4px 8px; align-items:baseline; }
.pr-item { white-space:nowrap; }
.pr-t  { color:#c9d1d9; font-weight:600; font-size:.82rem; }
.pr-o  { color:#7d8590; font-size:.75rem; }
/* Premium over/under in player rows — same blue/red as normal YES/NO columns */
.pr-oy { color:#58a6ff; font-size:.78rem; font-weight:600; }
.pr-ou { color:#f85149; font-size:.78rem; font-weight:500; }
</style>
"""

# ── HTML helpers ──────────────────────────────────────────────────────────────
def _h(s): return str(s).replace("&","&amp;").replace("<","&lt;").replace(">","&gt;")
def _rv(v):
    if v is None: return "—"
    return str(int(v)) if v == int(v) else str(v)

def _prem_cell(row, col):
    if col not in row:
        return '<td class="prem-td"><div class="cv"><span class="ve">(no market)</span></div></td>'
    back, lay, _, _, oo, uo = (list(row[col]) + [None] * 6)[:6]   # cells carry size fields too
    if back is None and lay is None:
        return '<td class="prem-td"><div class="cv"><span class="ve">—</span></div></td>'
    def _fmt(label: str, line, odds) -> str:
        if line is None:
            return "—"
        s = f'<span class="pv-l">{label}</span><span class="pv-n">{_rv(line)}</span>'
        if odds:
            s += f'<span class="pv-a">@{odds}</span>'
        return s

    o = _fmt("O", back, oo)
    u = _fmt("U", lay, uo)
    return f'<td class="prem-td"><div class="cv"><span class="vo">{o}</span><span class="vu">{u}</span></div></td>'


# ── Table builder (dynamic — only rows with live data are shown) ──────────────
def _table() -> str:
    data = build_data()

    # Only rows where at least one exchange has back OR lay value
    active = {
        b: row for b, row in data.items()
        if any(
            (row.get(ck) or (None, None))[0] is not None
            or (row.get(ck) or (None, None))[1] is not None
            for ck in COL_KEYS
        )
    }

    if not active:
        # Distinguish "scrapers not delivering" from "connected but exchanges
        # have suspended all fancy/session markets" (rain delay, innings break).
        _connected = [s for s in SITE_ORDER if _get_G().site_states[s].snapshot]
        if _connected:
            _msg = (
                'Exchanges connected ({}) — no session/fancy markets are open right now.'
                '<br><span style="font-size:.8rem;">Bookies suspend these during rain delays, '
                'innings breaks and before play; rows appear as soon as lines reopen.</span>'
                .format(_h(", ".join(_connected)))
            )
        else:
            _msg = 'No market data received yet.'
        return (
            '<div style="background:#161b27;border:1px solid #30363d;border-radius:10px;'
            'padding:40px;text-align:center;">'
            f'<div style="font-size:1rem;color:#7d8590;">{_msg}</div></div>'
        )

    # Group by section then sort within each section
    sections: dict[str, list[str]] = {s: [] for s in _SECTION_ORDER}
    for b in active.keys():
        sections[_categorize_base(b)].append(b)
    for sect in _SECTION_ORDER:
        sections[sect] = _sort_section(sections[sect], sect, active)

    def bests(row):
        nbs = [v[2] for ck, v in row.items() if not ck.endswith("(Prem)") and v[2] is not None]
        nls = [v[3] for ck, v in row.items() if not ck.endswith("(Prem)") and v[3] is not None]
        return (min(nbs) if nbs else None), (max(nls) if nls else None)

    P = ['<div class="xwrap"><table class="xtbl">']

    # colgroup
    P.append('<colgroup><col class="col-lbl">')
    for ck in COL_KEYS:
        P.append(f'<col class="{"col-prem" if ck.endswith("(Prem)") else "col-site"}">')
    P.append('</colgroup>')

    # header
    P.append('<thead><tr><th class="h-lbl" rowspan="2">Market</th>')
    for ck in COL_KEYS:
        cls = "h-site prem" if ck.endswith("(Prem)") else "h-site"
        P.append(f'<th class="{cls}">{_h(COL_DISPLAY[ck])}</th>')
    P.append('</tr><tr>')
    for ck in COL_KEYS:
        cls = "h-sub prem" if ck.endswith("(Prem)") else "h-sub"
        txt = "over@odds / under@odds" if ck.endswith("(Prem)") else "YES(norm) ↑ / NO(norm) ↓"
        P.append(f'<th class="{cls}">{txt}</th>')
    P.append('</tr></thead><tbody>')

    n_cols = 1 + len(COL_KEYS)
    for sect in _SECTION_ORDER:
        bases = sections[sect]
        if not bases:
            continue
        P.append(f'<tr class="sect"><td colspan="{n_cols}">{sect}</td></tr>')

        if sect == "Player Runs":
            # ── Player-grouped layout ──────────────────────────────────────────
            # Group all bases by canonical player name:
            #   • Known players (in PLAYER_KW): use the mapped full name.
            #   • Unknown players: strip the threshold + "run" suffix (and trailing
            #     Premium line number) to get the bare player surname.
            #   • Fuzzy merge: bases whose last-word shares the same first-10-chars
            #     are grouped together — handles "Samarawickrama" / "Samarawickreme".

            _batters_seen = _get_G().batters_seen

            def _canon_for_base(b: str) -> str:
                kw = next((k for k in PLAYER_KW if k in b), None)
                if kw:
                    return PLAYER_KW[kw]
                p = re.sub(r'\s+[\d.]+\s+run\b', '', b).strip()
                p = re.sub(r'\s+\d+\s+run\b',   '', p).strip()
                p = re.sub(r'\s+run\b',          '', p).strip()
                p = re.sub(r'\s+[\d.]+$',        '', p).strip()  # trailing Premium line "35.5"
                p = re.sub(r'\s+\d+$',           '', p).strip()  # trailing integer
                # Look up official scorecard name (Sportradar) by surname prefix
                if p:
                    _pw = p.lower().split()
                    _last = _pw[-1] if _pw else ''
                    _last = re.sub(r"^[^a-z]+", "", _last) or _last  # D'Oliveira → oliveira
                    sk = _last[:10]
                    if sk and sk in _batters_seen:
                        return _batters_seen[sk].title()
                return p.title() if p else b.title()

            def _surname_key(canonical: str) -> str:
                w = canonical.lower().split()
                if not w:
                    return canonical.lower()[:10]
                last = w[-1]
                # Strip non-alpha prefix: D'Oliveira → oliveira, D'Costa → costa
                stripped = re.sub(r"^[^a-z]+", "", last)
                return (stripped or last)[:10]

            # Two-pass: collect per-canonical, then merge by 10-char surname prefix
            _c2b: dict[str, list[str]] = {}
            for b in bases:
                _c2b.setdefault(_canon_for_base(b), []).append(b)

            grp: dict[str, list[str]] = {}
            _skey_map: dict[str, str] = {}   # surname_key → canonical already in grp
            for canonical, bs in _c2b.items():
                sk = _surname_key(canonical)
                if sk in _skey_map:
                    # Merge into existing; prefer the canonical with more words (fuller name)
                    existing = _skey_map[sk]
                    if len(canonical.split()) > len(existing.split()):
                        grp[canonical] = grp.pop(existing) + bs
                        _skey_map[sk]  = canonical
                    else:
                        grp[existing].extend(bs)
                else:
                    _skey_map[sk] = canonical
                    grp[canonical] = list(bs)

            # Sort players: most data first, then alphabetically by full name
            def _pg_key(canonical):
                c = sum(1 for b in grp[canonical] for ck in COL_KEYS
                        if active.get(b, {}).get(ck, (None,))[0] is not None)
                return (-c, canonical)
            sorted_kws = sorted(grp.keys(), key=_pg_key)

            for kw in sorted_kws:
                # Sort by numeric threshold — for "to sco N" bases use the integer
                # from the base string; for "total:over N.5" premium bases use back.
                def _sort_key(b):
                    t = _threshold(b)
                    if t is not None:
                        return float(t)
                    # fall back to premium line value stored in back
                    for _ck in COL_KEYS:
                        if _ck.endswith("(Prem)"):
                            _rd = active.get(b, {})
                            if _ck in _rd and _rd[_ck][0] is not None:
                                return float(_rd[_ck][0])
                    return 999.0
                grp_bases = sorted(grp[kw], key=_sort_key)
                player_name = kw  # kw is already the canonical full name

                P.append('<tr>')
                P.append(f'<td class="td-lbl">{_h(player_name)}</td>')

                for ck in COL_KEYS:
                    is_prem = ck.endswith("(Prem)")
                    items = []
                    for b in grp_bases:
                        rd = active.get(b, {})
                        if ck not in rd:
                            continue
                        # Cells grew past 6 elements when the liquidity fields were added
                        # ([6]=back_size, [7]=lay_size), so a strict 6-way unpack raised
                        # "too many values to unpack" and the whole table rendered as an
                        # error. Take the price fields and ignore whatever trails them.
                        back, lay, nb, nl, oo, uo = (list(rd[ck]) + [None] * 6)[:6]
                        if is_prem:
                            if back is None and oo is None:
                                continue
                            # For premium, 'back' IS the line value (e.g. 18.5 or 39.5)
                            line_val = back if back is not None else lay
                            # Only show genuine player-total lines: must have a fractional
                            # part (.5) and be >= 10.  This filters out:
                            #   • integer "to sco N" lines (25, 50, 75, 100)
                            #   • small run-rate values like 4.5
                            if line_val is None:
                                continue
                            if line_val < 10 or line_val % 1 == 0:
                                continue
                            t_html = f'<span class="pr-t">{_rv(line_val)}</span>'
                            o_s = f"{oo:.2f}" if oo else "—"
                            u_s = f"{uo:.2f}" if uo else "—"
                            items.append(
                                f'<span class="pr-item">{t_html}'
                                f'<span class="pr-oy">({o_s}</span>'
                                f'<span class="pr-o">/</span>'
                                f'<span class="pr-ou">{u_s})</span></span>'
                            )
                        else:
                            if nb is None and nl is None:
                                continue
                            thresh = _threshold(b)
                            if thresh is not None:
                                t_html = f'<span class="pr-t">{thresh}</span>'
                            elif back is not None:
                                # No integer threshold in base name — use raw back value
                                # (e.g. Peach/Sky "Rahmat Shah Run 54" stores 54 in back)
                                t_html = f'<span class="pr-t">{_rv(back)}</span>'
                            else:
                                t_html = ''
                            y_s = f"{nb:.1f}" if nb is not None else "—"
                            n_s = f"{nl:.1f}" if nl is not None else "—"
                            items.append(
                                f'<span class="pr-item">{t_html}'
                                f'<span class="pr-oy">({y_s}</span>'
                                f'<span class="pr-o">/</span>'
                                f'<span class="pr-ou">{n_s})</span></span>'
                            )
                    if items:
                        inner = ' <span class="pr-o">·</span> '.join(items)
                        td_cls = "prem-td" if is_prem else ""
                        P.append(f'<td class="{td_cls}"><div class="pr-cell">{inner}</div></td>')
                    else:
                        td_cls = "prem-td" if is_prem else ""
                        P.append(f'<td class="{td_cls}"><div class="cv"><span class="ve">—</span></div></td>')
                P.append('</tr>')

            continue  # done with Player Runs

        # ── Normal section rendering ───────────────────────────────────────────
        for b in bases:
            row   = active[b]
            label = _pretty_label(b)
            bnb, bnl = bests(row)

            P.append('<tr>')
            P.append(f'<td class="td-lbl">{_h(label)}</td>')

            for ck in COL_KEYS:
                if ck.endswith("(Prem)"):
                    P.append(_prem_cell(row, ck))
                    continue
                if ck not in row:
                    P.append('<td><div class="cv"><span class="ve">—</span></div></td>')
                    continue
                bk, ly, nb, nl, _, _ = (list(row[ck]) + [None] * 6)[:6]   # + size fields
                if bk is None and ly is None:
                    P.append('<td><div class="cv"><span class="ve">—</span></div></td>')
                    continue
                b_hi  = nb is not None and bnb is not None and nb == bnb
                l_hi  = nl is not None and bnl is not None and nl == bnl
                bstr  = f"{nb:.1f}({_rv(bk)})" if nb is not None else "—"
                lstr  = f"{nl:.1f}({_rv(ly)})"  if nl is not None else "—"
                td_cls = "by" if b_hi and not l_hi else ("bn" if l_hi and not b_hi else "")
                P.append(
                    f'<td class="{td_cls}"><div class="cv">'
                    f'<span class="vy">{bstr}</span>'
                    f'<span class="vn">{lstr}</span>'
                    f'</div></td>'
                )
            P.append('</tr>')

    P.append('</tbody></table></div>')
    return "".join(P)


def _status() -> str:
    chips = []
    for sn in SITE_ORDER:
        ss = _get_G().site_states[sn]
        if "no URL" in ss.status:
            dot, txt = "dn", "no URL"
        elif not ss.setup_done:
            dot, txt = "dw", ss.status[:24]
        elif ss.error:
            dot, txt = "de", f"ERR {ss.error[:20]}"
        else:
            ts  = ss.last_updated.strftime("%H:%M:%S") if ss.last_updated else "—"
            cnt = sum(len(m.runners) for m in ss.snapshot.markets) if ss.snapshot else 0
            dot = "dl"
            txt = f"✓ {ts} · {cnt}r · #{ss.poll_count}"
        chips.append(
            f'<span class="sc"><span class="dot {dot}"></span>'
            f'<b style="color:#c9d1d9;">{_h(sn)}</b> '
            f'<span style="color:#7d8590;">{_h(txt)}</span></span>'
        )
    return f'<div class="ss">{"".join(chips)}</div>'


# ── Score / toss helpers ──────────────────────────────────────────────────────
def _score_html() -> str:
    """
    Return live score HTML bar from Sportradar API data, or empty string.

    Supports all 3 cricket formats:
      Test  — up to 4 innings (2 per team), no over limit, 5 days
      ODI   — 1 innings per team, 50 overs max
      T20   — 1 innings per team, 20 overs max

    Score dict keys (set by SkyExch response interceptor):
      teamHome, teamAway, status,
      innings1..innings4,           ← Test can use all 4
      inning, over, ball, rrr,
      striker, nonStriker, bowler
    """
    sc = _get_G().live_score
    if not sc:
        return ""

    try:
        home       = _h(sc.get("teamHome", "Home"))
        away       = _h(sc.get("teamAway", "Away"))
        current    = sc.get("inning", 1)   # 1-4 for Test; 1-2 for ODI/T20
        over_n     = sc.get("over", 0)
        ball_n     = sc.get("ball", 0)
        rrr        = sc.get("rrr")
        max_overs  = sc.get("maxOvers")    # None=Test, 20=T20, 50=ODI
        current_day = sc.get("currentDay")
        stk     = sc.get("striker")    or {}
        nstk    = sc.get("nonStriker") or {}
        bwlr    = sc.get("bowler")     or {}

        def team_of(inn):
            # Sportradar inn["team"] is the FIELDING team, not the batting team
            return home if inn.get("team") == "away" else away

        sep = '<span style="color:#30363d;padding:0 6px">|</span>'

        def _wickets_from_markets(batting_team_name: str) -> "int | None":
            """
            Parse live wicket count from SkyExch market runner names.
            '4th WKT IND …' means 3 wickets down.  Returns N-1 or None.
            """
            import re as _re
            # Derive 2-3 letter abbreviation from team name (India→IND, Afghanistan→AFG)
            abbr = batting_team_name[:3].upper()
            g2 = _get_G()
            for sn in ("SkyExch", "SkyExch(Prem)"):
                snap = g2.site_states.get(sn)
                if not snap or not snap.snapshot:
                    continue
                for mkt in snap.snapshot.markets:
                    for runner in mkt.runners:
                        nm = runner.name or ""
                        m = _re.search(r'\b(\d+)(?:st|nd|rd|th)\s+WKT\s+' + abbr, nm, _re.IGNORECASE)
                        if m:
                            return int(m.group(1)) - 1
            return None

        # --- Row 1: show every innings that has data ---
        parts = []
        for i in range(1, 5):
            inn = sc.get(f"innings{i}") or {}
            if not inn:
                continue
            t = team_of(inn)
            r = inn.get("runs", "?")
            w = inn.get("wickets", "?")
            is_live = (i == current)
            if is_live:
                # Sportradar resultinfo.wickets is a session-break checkpoint.
                # SkyExch market names ('4th WKT IND') give the live wicket count.
                mkt_w = _wickets_from_markets(t)
                if mkt_w is not None:
                    w = mkt_w
                ov_s = f"{over_n}.{ball_n}"
                # Show "15.3/20 Ov" for T20/ODI, plain "61.1 Ov" for Test
                if max_overs:
                    ov_s = f"{ov_s}/{max_overs}"
                live_tag = " <span style='color:#3fb950;font-size:.65rem;'>● LIVE</span>"
                ov_html  = f" <span style='color:#7d8590'>({ov_s} Ov)</span>"
            else:
                live_tag = ""
                # Completed innings: show overs if available, skip otherwise
                inn_ov  = inn.get("overs", "")
                ov_html = f" <span style='color:#7d8590'>({inn_ov} Ov)</span>" if inn_ov else ""
            parts.append(
                f"<span class='sbar-inn'>{t} <b>{r}/{w}</b>{ov_html}{live_tag}</span>"
            )

        if not parts:
            return ""

        row1 = sep.join(parts)

        # Chase target for second-innings chasers (T20/ODI: inn2; Test: inn2 or inn4)
        if rrr and current in (2, 4):
            prev_inn = sc.get(f"innings{current - 1}") or {}
            curr_inn = sc.get(f"innings{current}") or {}
            need = prev_inn.get("runs", 0) - curr_inn.get("runs", 0) + 1
            if need > 0:
                row1 += f" {sep} <span class='sbar-desc'>Need {need} · RRR {rrr}</span>"

        # --- Row 2: current batsmen + bowler ---
        bat_parts = []
        if stk.get("name"):
            n = _h(stk["name"].split(",")[0])
            bat_parts.append(f"<b>{n}</b> {stk.get('runs','?')}({stk.get('balls','?')})*")
        if nstk.get("name"):
            n = _h(nstk["name"].split(",")[0])
            bat_parts.append(f"{n} {nstk.get('runs','?')}({nstk.get('balls','?')})")
        if bwlr.get("name"):
            n = _h(bwlr["name"].split(",")[0])
            bat_parts.append(
                f"\U0001f3b3 {n} {bwlr.get('overs','?')}-{bwlr.get('runs','?')}-{bwlr.get('wickets','?')}"
            )

        row2 = ""
        if bat_parts:
            row2 = (f'<div style="font-size:.78rem;color:#c9d1d9;margin-top:4px;">'
                    f'<span class="sbar-lbl" style="font-size:.6rem;">AT CREASE</span> '
                    + f"  {sep}  ".join(bat_parts) +
                    f'</div>')

        # --- Row 3: last 6 balls (oldest → newest) ---
        last_balls = sc.get("lastBalls") or []
        balls_html = ""
        if last_balls:
            chips = []
            for _b in last_balls:
                bs = str(_b).strip().upper()
                if bs == "W":                                   # wicket
                    bg, fg = "#da3633", "#ffffff"
                elif bs == "6":
                    bg, fg = "#8957e5", "#ffffff"
                elif bs == "4":
                    bg, fg = "#1f6feb", "#ffffff"
                elif bs in ("0", "·", ".", ""):                 # dot ball
                    bg, fg, bs = "#21262d", "#7d8590", "•"
                elif any(c.isalpha() for c in bs):              # extras: WD/NB/LB/B
                    bg, fg = "#9e6a03", "#ffffff"
                else:                                           # 1/2/3 runs
                    bg, fg = "#30363d", "#e6edf3"
                chips.append(
                    f'<span style="display:inline-flex;align-items:center;justify-content:center;'
                    f'min-width:20px;height:20px;padding:0 5px;margin-right:4px;border-radius:11px;'
                    f'background:{bg};color:{fg};font-size:.68rem;font-weight:700;">{_h(bs)}</span>'
                )
            balls_html = (
                f'<div style="margin-top:5px;display:flex;align-items:center;">'
                f'<span class="sbar-lbl" style="font-size:.6rem;margin-right:7px;">LAST 6</span>'
                + "".join(chips) +
                f'</div>'
            )

        # Format label
        if max_overs is None:
            hdr_label = "🏏 TEST"
        elif max_overs == 20:
            hdr_label = "🏏 T20"
        elif max_overs == 50:
            hdr_label = "🏏 ODI"
        else:
            hdr_label = "🏏 LIVE"

        if not parts:
            # innings data not populated yet — show at least the over position
            return (f'<div class="sbar"><span class="sbar-lbl">{hdr_label}</span>'
                    f'<span style="color:#7d8590">inn{current} · {over_n}.{ball_n} Ov</span>'
                    f'</div>')

        venue = sc.get("venue") or {}
        venue_parts = [p for p in (venue.get("name",""), venue.get("city","")) if p]
        venue_html = ""
        if venue_parts:
            venue_html = (
                f'<div style="font-size:.7rem;color:#7d8590;margin-top:2px;">'
                f'📍 {_h(", ".join(venue_parts))}'
                f'</div>'
            )

        return (
            f'<div class="sbar">'
            f'<span class="sbar-lbl">{hdr_label}</span>'
            f'{row1}'
            f'{row2}'
            f'{balls_html}'
            f'{venue_html}'
            f'</div>'
        )
    except Exception as exc:
        logger.exception(f"[Score] _score_html error: {exc}")
        return ""


def _toss_html(match: dict) -> str:
    """Return toss-countdown bar if match has a start_time entry (HH:MM IST)."""
    start_str = match.get("start_time", "")
    if not start_str:
        return ""
    try:
        h, m  = map(int, start_str.split(":"))
        now   = datetime.now()
        start = now.replace(hour=h, minute=m, second=0, microsecond=0)
        toss  = start - timedelta(minutes=30)

        if now < toss:
            rem  = int((toss - now).total_seconds())
            mmss = f"{rem // 60}m {rem % 60:02d}s"
            msg  = f"Toss in <b>{mmss}</b>"
            detail = f"Toss ~{toss.strftime('%H:%M')} · Match {start_str}"
        elif now < start:
            rem  = int((start - now).total_seconds())
            msg  = f"🪙 Toss done · Match starts in <b>{rem // 60}m</b>"
            detail = f"Match {start_str}"
        else:
            msg  = "Match in progress"
            detail = f"Started ~{start_str}"

        return (
            f'<div class="tbar">'
            f'<span class="tbar-t">⏰ {msg}</span>'
            f'<span class="tbar-s">{detail}</span>'
            f'</div>'
        )
    except Exception:
        return ""


# ── Background live-data server ────────────────────────────────────────────────
# Builds dashboard HTML every second in a background thread and serves it via a
# tiny HTTP server on port 8502. JavaScript in the page fetches and updates the
# DOM silently — Streamlit never reruns, so there is no URL blink or page flash.

_live_html_cache: str = ""
_live_html_lock         = threading.Lock()
# Must stay far away from Streamlit's port range (8501+). On Windows, binding
# 127.0.0.1:<port> SUCCEEDS even when Streamlit holds 0.0.0.0:<port> — the
# specific bind shadows the wildcard and silently hijacks all localhost traffic,
# serving raw JSON instead of the app.
_LIVE_DATA_PORT         = 8765
_LIVE_SRV_PORT          = None    # actual bound port of the ONE live-data server (once started)

# ── Weather cache (Open-Meteo hourly, refreshed every 30 min) ─────────────────
_weather_cache: dict[str, dict] = {}   # city → {hours: [...], tz: ...}
_weather_ts:    dict[str, float] = {}  # city → monotonic timestamp of last fetch
_WEATHER_TTL = 1800                    # 30 minutes

# Fallback: county cricket team keyword → home city (used when Sportradar omits venue)
_COUNTY_HOME_CITY: dict[str, str] = {
    "hampshire":      "Southampton",
    "essex":          "Chelmsford",
    "somerset":       "Taunton",
    "warwickshire":   "Birmingham",
    "yorkshire":      "Leeds",
    "surrey":         "Kennington",
    "nottinghamshire": "Nottingham",
    "lancashire":     "Manchester",
    "kent":           "Canterbury",
    "sussex":         "Hove",
    "middlesex":      "Lord's Cricket Ground",
    "derbyshire":     "Derby",
    "durham":         "Chester-le-Street",
    "gloucestershire": "Bristol",
    "worcestershire": "Worcester",
    "leicestershire": "Leicester",
    "northamptonshire": "Northampton",
    "glamorgan":      "Cardiff",
    "scotland":       "Edinburgh",
    "ireland":        "Dublin",
}

def _venue_city_from_teams(team_home: str, team_away: str = "") -> str:
    """Derive venue city from team names when Sportradar venue is missing."""
    for team in (team_home, team_away):
        tl = team.lower()
        for kw, city in _COUNTY_HOME_CITY.items():
            if kw in tl:
                return city
    return ""

def _wmo_icon(code: int) -> str:
    """WMO weather code → emoji (Open-Meteo uses WMO codes)."""
    if code == 0:            return "☀️"
    if code in (1, 2):       return "⛅"
    if code == 3:            return "☁️"
    if code in (45, 48):     return "🌫️"
    if code in (51,53,55,56,57): return "🌦️"
    if code in (61,63,65,66,67): return "🌧️"
    if code in (71,73,75,77):    return "🌨️"
    if code in (80,81,82):       return "🌦️"
    if code in (85,86):          return "🌨️"
    if code in (95,96,99):       return "⛈️"
    return "🌡️"

def _fetch_weather_bg(city: str) -> None:
    """
    Two-step Open-Meteo fetch (no API key needed):
      1. Geocode city name → lat/lon/timezone
      2. Fetch hourly forecast for next 2 days
    Stores list of hourly dicts in _weather_cache[city].
    """
    import urllib.request, urllib.parse, json as _j
    try:
        # Step 1 — geocode
        geo_url = (
            "https://geocoding-api.open-meteo.com/v1/search"
            f"?name={urllib.parse.quote(city)}&count=1&language=en&format=json"
        )
        with urllib.request.urlopen(geo_url, timeout=8) as r:
            geo = _j.loads(r.read())
        results = geo.get('results') or []
        if not results:
            logger.debug(f"[Weather] geocode no result for {city!r}")
            return
        lat = results[0]['latitude']
        lon = results[0]['longitude']
        tz  = results[0].get('timezone', 'auto')

        # Step 2 — hourly forecast
        wx_url = (
            "https://api.open-meteo.com/v1/forecast"
            f"?latitude={lat}&longitude={lon}"
            "&hourly=temperature_2m,relative_humidity_2m,"
            "precipitation_probability,wind_speed_10m,wind_direction_10m,weather_code"
            f"&timezone={urllib.parse.quote(tz)}"
            "&forecast_days=2"
        )
        with urllib.request.urlopen(wx_url, timeout=8) as r:
            wx = _j.loads(r.read())

        hourly = wx.get('hourly', {})
        times  = hourly.get('time', [])
        temps  = hourly.get('temperature_2m', [])
        hums   = hourly.get('relative_humidity_2m', [])
        probs  = hourly.get('precipitation_probability', [])
        winds  = hourly.get('wind_speed_10m', [])
        codes  = hourly.get('weather_code', [])

        hours = [
            {
                'time': times[i],                              # "2026-06-07T10:00"
                'temp': round(temps[i]) if i < len(temps) and temps[i] is not None else None,
                'hum':  int(hums[i])   if i < len(hums)  and hums[i]  is not None else None,
                'rain': int(probs[i])  if i < len(probs) and probs[i] is not None else None,
                'wind': round(winds[i])if i < len(winds) and winds[i] is not None else None,
                'code': int(codes[i])  if i < len(codes) and codes[i] is not None else 0,
            }
            for i in range(len(times))
        ]
        _weather_cache[city] = {'hours': hours, 'tz': tz}
        logger.info(f"[Weather] {city} ({lat:.2f},{lon:.2f}): {len(hours)}h cached")
    except Exception as exc:
        logger.debug(f"[Weather] fetch error for {city!r}: {exc}")


def _match_odds_html(g) -> str:
    """Compact match-winner (Match Odds) panel from TomExch, shown beside the weather
    strip. Fully defensive — any problem returns '' so the header never breaks."""
    try:
        ss = g.site_states.get("TomExch")
        snap = getattr(ss, "snapshot", None) if ss else None
        if not snap or not getattr(snap, "markets", None):
            return ""
        # skip if the TomExch scrape is stale (tab closed / not updating)
        age = (datetime.now(timezone.utc) - snap.scraped_at).total_seconds()
        if age > 30:
            return ""
        mkt = next((m for m in snap.markets
                    if m.market_name.strip().lower() == "match odds"), None)
        if not mkt or not mkt.runners:
            return ""
        cells = ('<span></span>'
                 '<span style="color:#1f6feb;font-weight:600;text-align:center;">Back</span>'
                 '<span style="color:#c0506e;font-weight:600;text-align:center;">Lay</span>')
        for r in mkt.runners[:3]:
            b = f"{r.back:g}" if r.back is not None else "–"
            l = f"{r.lay:g}"  if r.lay  is not None else "–"
            cells += (
                f'<span style="color:#c9d1d9;white-space:nowrap;overflow:hidden;'
                f'text-overflow:ellipsis;max-width:140px;">{_h(r.name)}</span>'
                f'<span style="background:#132c50;border-radius:4px;text-align:center;'
                f'padding:1px 0;color:#79b8ff;">{b}</span>'
                f'<span style="background:#3a1622;border-radius:4px;text-align:center;'
                f'padding:1px 0;color:#f0879e;">{l}</span>')
        return (
            '<div style="background:#161b27;border:1px solid #30363d;border-radius:10px;'
            'padding:8px 12px;min-width:215px;font-size:.82rem;align-self:center;">'
            '<div style="color:#7d8590;font-weight:600;margin-bottom:5px;">'
            '🏆 Match Odds · TomExch</div>'
            '<div style="display:grid;grid-template-columns:1fr 46px 46px;'
            f'gap:3px 10px;align-items:center;">{cells}</div></div>')
    except Exception:
        return ""


def _weather_bar_html(city: str, max_overs) -> str:
    """
    Build the hourly weather strip for the match duration.
    max_overs: None=Test(6h), 20=T20(4h), 50=ODI(8h)
    """
    w = _weather_cache.get(city)
    if not w:
        return ""
    hours = w['hours']
    if not hours:
        return ""

    duration_h = 6 if max_overs is None else (4 if max_overs == 20 else 8)

    # Find first hour >= now (local comparison on "YYYY-MM-DDTHH:MM" strings)
    from datetime import datetime as _dt
    now_prefix = _dt.now().strftime('%Y-%m-%dT%H:')
    start = 0
    for j, h in enumerate(hours):
        if h['time'] >= now_prefix:
            start = j
            break

    show = hours[start: start + duration_h + 1]
    if not show:
        return ""

    cols = ""
    for h in show:
        t    = h['time'][11:16]            # "HH:MM"
        icon = _wmo_icon(h['code'])
        temp = f"{h['temp']}°" if h['temp'] is not None else "?"
        rain = f"{h['rain']}%" if h['rain'] is not None else "-"
        wind = f"{h['wind']}"  if h['wind'] is not None else "-"
        hum  = f"{h['hum']}%"  if h['hum']  is not None else "-"
        cols += (
            f'<div style="text-align:center;min-width:48px;padding:2px 4px;'
            f'border-right:1px solid #21262d;">'
            f'<div style="color:#7d8590;font-size:.6rem;margin-bottom:2px;">{t}</div>'
            f'<div style="font-size:.85rem;line-height:1;">{icon}</div>'
            f'<div style="color:#e6edf3;font-size:.72rem;font-weight:600;margin-top:2px;">{temp}</div>'
            f'<div style="color:#58a6ff;font-size:.6rem;">💧{hum}</div>'
            f'<div style="color:#3fb950;font-size:.6rem;">🌧{rain}</div>'
            f'<div style="color:#7d8590;font-size:.6rem;">💨{wind}</div>'
            f'</div>'
        )

    label = "T20 · 4h" if max_overs == 20 else ("ODI · 8h" if max_overs == 50 else "Test · 6h")
    return (
        f'<div style="background:#0d1117;border:1px solid #30363d;border-radius:8px;'
        f'padding:6px 10px;margin-bottom:6px;">'
        f'<div style="display:flex;align-items:center;gap:4px;">'
        f'<span style="color:#7d8590;font-size:.6rem;font-weight:700;'
        f'text-transform:uppercase;letter-spacing:.5px;min-width:52px;">'
        f'📍 {_h(city)}<br>Weather·{label}</span>'
        f'<div style="display:flex;overflow-x:auto;gap:0;">{cols}</div>'
        f'</div>'
        f'</div>'
    )


class _LiveDataHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        with _live_html_lock:
            payload = json.dumps({"html": _live_html_cache}).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(payload)))
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(payload)

    def log_message(self, *args): pass   # suppress request logs


def _start_live_services() -> int:
    """Start the live-data HTTP server + HTML-builder thread (idempotent). Returns the port.

    Not cached: the thread-name guards below make it safe to call every render, and dropping
    st.cache_resource lets the standalone engine call it too. Only the scraper-stack OWNER
    binds 8765 + runs the builder; a viewer just points its poller at the owner's 8765."""
    global _LIVE_SRV_PORT
    if _owner_status() == "other":
        return _LIVE_DATA_PORT     # the owner (engine / other session) already serves 8765

    def _serve():
        global _LIVE_SRV_PORT
        for p in range(_LIVE_DATA_PORT, _LIVE_DATA_PORT + 10):
            try:
                # Threading: browsers hold keep-alive connections; a single-threaded
                # server serializes behind them and stalls the live panel.
                srv = ThreadingHTTPServer(("127.0.0.1", p), _LiveDataHandler)
                _LIVE_SRV_PORT = p
                srv.serve_forever()
                return
            except OSError:
                continue

    def _build():
        global _live_html_cache
        while True:
            try:
                g             = _get_G()
                selected      = g.active_match
                selected_name = selected.get("name", "")
                now           = datetime.now().strftime("%H:%M:%S")
                polls         = sum(ss.poll_count for ss in g.site_states.values())

                # Weather: trigger background fetch from Sportradar venue city
                sc = g.live_score
                venue_city = (sc.get('venue') or {}).get('city', '') if sc else ''
                if not venue_city and sc:
                    venue_city = _venue_city_from_teams(
                        sc.get('teamHome', ''),
                        sc.get('teamAway', ''),
                    )
                max_overs  = sc.get('maxOvers') if sc else None
                if venue_city:
                    now_t = time.monotonic()
                    # Fire on first call (city not yet in dict) OR after TTL expires
                    if venue_city not in _weather_ts or now_t - _weather_ts[venue_city] > _WEATHER_TTL:
                        _weather_ts[venue_city] = now_t
                        threading.Thread(target=_fetch_weather_bg, args=(venue_city,),
                                         daemon=True, name=f"weather-{venue_city}").start()

                title = (
                    f'<div class="tb"><div class="tb-l">'
                    f'<span style="font-size:1.4rem;">🏏</span>'
                    f'<div><div class="tb-mn">{_h(selected_name)}</div>'
                    f'<div class="tb-ts">Live</div></div></div>'
                    f'<div class="tb-r">🕐 {now} · {polls} polls<br>'
                    f'<span style="color:#3fb950;">● LIVE</span></div></div>'
                )
                weather = _weather_bar_html(venue_city, max_overs) if venue_city else ""
                _mo = _match_odds_html(g)               # TomExch match-winner, beside weather
                if _mo:
                    weather = ('<div style="display:flex;gap:20px;align-items:center;'
                               f'flex-wrap:wrap;">{weather}{_mo}</div>')
                score   = _score_html() or ""
                toss   = _toss_html(selected) or ""
                status = _status() or ""

                any_data = any(ss.snapshot is not None for ss in g.site_states.values())
                if any_data:
                    try:
                        table = _table()
                    except Exception as exc:
                        table = f'<div style="color:#f85149;padding:16px;">Table error: {exc}</div>'
                    legend = (
                        '<div class="leg">'
                        '<span class="li"><span class="lb" style="background:#1f6feb;"></span>'
                        ' YES best = lowest norm</span>'
                        '<span class="li"><span class="lb" style="background:#b5620a;"></span>'
                        ' NO best = highest norm</span>'
                        '<span class="li" style="color:#555;">NORM(raw) = line−(rate−100)÷5</span>'
                        '<span class="li" style="color:#6e40c9;">◆ Sky Premium: o:line@odds / u:line@odds</span>'
                        '</div>'
                    )
                else:
                    done  = sum(1 for ss in g.site_states.values() if ss.setup_done)
                    table = (
                        f'<div style="background:#161b27;border:1px solid #30363d;'
                        f'border-radius:10px;padding:40px;text-align:center;margin-top:16px;">'
                        f'<div style="font-size:2rem;margin-bottom:10px;">⏳</div>'
                        f'<div style="font-size:1.05rem;font-weight:600;color:#c9d1d9;margin-bottom:8px;">'
                        f'Starting browsers… ({done}/{len(SITE_ORDER)} ready)</div>'
                        f'<div style="font-size:.85rem;color:#7d8590;">'
                        f'Browsers are opening and logging in. Live data appears shortly.</div></div>'
                    )
                    legend = ""

                html = title + weather + toss + score + status + table + legend
                with _live_html_lock:
                    _live_html_cache = html

                # Raw-odds export for the 8530 edge tool now runs on its OWN daemon
                # (_export_writer_loop, started in _ensure_bg) — decoupled from this html
                # render so the feed keeps flowing headless / on a restart with no visible
                # tab, and a table/html error can never stop the export.
            except Exception as _build_err:
                logger.warning(f"[_build] html cycle FAILED: {_build_err!r}")
            time.sleep(REFRESH_SECS)

    # Name-guarded so a Streamlit rerun (or the engine's repeated bootstrap loop) never
    # leaks a second server/builder — the html cache (_live_html_cache) is a shared global,
    # so ONE server+builder pair serves everyone. Only sleep on the cycle that starts it.
    started = False
    with _get_G().bg_lock:
        if not any(t.name == "live-data-srv" and t.is_alive() for t in threading.enumerate()):
            threading.Thread(target=_serve, daemon=True, name="live-data-srv").start(); started = True
        if not any(t.name == "html-builder" and t.is_alive() for t in threading.enumerate()):
            threading.Thread(target=_build, daemon=True, name="html-builder").start();  started = True
    if started:
        time.sleep(0.2)   # let the server bind before the page (or engine) first uses it
    return _LIVE_SRV_PORT or _LIVE_DATA_PORT


def _live_panel():
    """Renders a static container + JS poller. No Streamlit reruns — zero blink."""
    port = _start_live_services()
    st.markdown('<div id="__livepanel__"></div>', unsafe_allow_html=True)
    st.components.v1.html(
        f"""
        <script>
        (function() {{
            var last = '';
            function tick() {{
                fetch('http://127.0.0.1:{port}/')
                    .then(function(r) {{ return r.json(); }})
                    .then(function(d) {{
                        if (d.html !== last) {{
                            var el = window.parent.document.getElementById('__livepanel__');
                            if (el) {{ el.innerHTML = d.html; last = d.html; }}
                        }}
                    }})
                    .catch(function() {{}});
            }}
            tick();
            setInterval(tick, {REFRESH_SECS * 1000});
        }})();
        </script>
        """,
        height=0,
    )


# ── Streamlit app ─────────────────────────────────────────────────────────────
def _run(configure_page: bool = True):
    # configure_page=False when embedded in the merged dashboard: st.set_page_config must be
    # the first Streamlit call on a page and may run only once, and there the merged entry
    # has already made it for the whole page.
    if configure_page:
        st.set_page_config(
            page_title="Cricket Live Odds", page_icon="🏏",
            layout="wide", initial_sidebar_state="collapsed",
        )
    _ensure_bg()
    st.markdown(_CSS, unsafe_allow_html=True)

    g = _get_G()
    _ensure_pool_attrs(g)

    # ── Build match list: discovered > config fallback ────────────────────────
    # Discovered matches come from the background _discover_matches() coroutine.
    # If none yet, fall back to the static MATCHES list in config.py.
    discovered = g.discovered or []
    # Merge: start with discovered, then append config entries not already present
    disc_names  = {m["name"] for m in discovered}
    merged      = list(discovered)
    for cm in MATCHES:
        if cm.get("name") not in disc_names:
            cm = dict(cm)
            cm["urls"] = _build_match_urls(cm)
            merged.append(cm)

    # Include matches found by individual scrapers during navigation.
    # Only add international matches — filters out county/domestic noise that
    # causes rapid match-switching when all 10+ entries land simultaneously.
    _INTL = {
        "india","england","australia","pakistan","new zealand","south africa",
        "west indies","sri lanka","bangladesh","zimbabwe","afghanistan","ireland",
        "oman","hong kong","bahrain","singapore","uae","nepal","kenya","scotland",
    }
    existing_names = {m["name"] for m in merged}
    for site_nm, avail in g.scraper_found.items():
        for entry in avail:
            nm  = entry.get("name", "") if isinstance(entry, dict) else str(entry)
            eid = entry.get("eid", "")  if isinstance(entry, dict) else ""
            nm  = _normalize_name(nm)
            if not nm or nm in existing_names:
                continue
            # Skip county/domestic matches (e.g. Surrey W v Essex W)
            if not any(kw in nm.lower() for kw in _INTL):
                continue
            existing_names.add(nm)
            urls = {
                "Peach":          "https://peachexch.com",
                # Base URL triggers SkyExch's built-in keyword search in _find_match_url
                "SkyExch":        SKYEXCH_CREDS["base_url"],
                "SkyExch(Prem)":  SKYEXCH_CREDS["base_url"],
            }
            if eid:
                urls["TomExch"]   = f"https://www.tomexch.com/sports/eventmarkets/{eid}"
                urls["LuckyExch"] = f"https://www.luckyexch.io/sport/4/e/{eid}"
            merged.append({
                "name":     nm,
                "eventId":  eid,
                "marketId": "",
                "openDate": "",
                "urls":     urls,
            })

    if not merged:
        st.markdown(
            '<div style="background:#161b27;border:1px solid #30363d;border-radius:10px;'
            'padding:32px;text-align:center;margin-top:24px;">'
            '<div style="font-size:2rem;margin-bottom:8px;">⏳</div>'
            '<div style="font-size:1rem;color:#c9d1d9;">Discovering cricket matches…</div>'
            '<div style="font-size:.8rem;color:#7d8590;margin-top:6px;">Page will update automatically.</div>'
            '</div>',
            unsafe_allow_html=True,
        )
        # JS reload every 5 s until discovery is done (happens once at startup).
        #
        # Merged into the tabbed dashboard this is a full BROWSER reload, which resets
        # st.tabs to the first tab — so while no match is discovered (a normal state
        # between matches) anyone reading the Edge tab was thrown back to this one every
        # 5 s. Only reload while this tab is the one actually being looked at. With no
        # tabs on the page (standalone :8501) the guard finds none and reloads exactly as
        # it always did.
        st.components.v1.html(
            """<script>setTimeout(function(){
                var tabs = window.parent.document.querySelectorAll('[data-baseweb="tab"]');
                var mine = tabs.length === 0 || tabs[0].getAttribute('aria-selected') === 'true';
                if (mine) { window.parent.location.reload(); }
            },5000);</script>""",
            height=0,
        )
        return

    # ── Match dropdown ────────────────────────────────────────────────────────
    def _match_label(m: dict) -> str:
        """Format dropdown label: name + time badge."""
        name = m["name"]
        od   = m.get("openDate") or m.get("time") or ""
        # Detect live
        is_live = any(
            ss.setup_done and ss.snapshot is not None
            for ss in g.site_states.values()
        ) and g.active_match.get("name") == name

        badge = ""
        if is_live:
            badge = " 🔴 LIVE"
        elif od:
            try:
                # Parse ISO date → show "HH:MM" local time
                dt = datetime.fromisoformat(od.replace("Z", "+00:00"))
                badge = f" · {dt.strftime('%d %b %H:%M')}"
            except Exception:
                if od:
                    badge = f" · {od[:16]}"
        return name + badge

    labels      = [_match_label(m) for m in merged]
    active_name = g.active_match.get("name", "")

    # Auto-select first match on very first load (no active match yet)
    if not active_name and merged:
        set_active_match(merged[0])
        active_name = merged[0]["name"]
        if "sel_match" not in st.session_state:
            st.session_state.sel_match = active_name

    # Sync session state with shared active match (handles new browser tabs)
    if "sel_match" not in st.session_state:
        st.session_state.sel_match = active_name

    active_idx = next(
        (i for i, m in enumerate(merged) if m["name"] == active_name), 0
    )

    # Discovery status chip shown next to the dropdown
    disc_ts  = g.discovery_ts.strftime("%H:%M:%S") if g.discovery_ts else "—"
    disc_txt = g.discovery_status
    disc_col = "#3fb950" if disc_txt.startswith("ok") else "#f0883e"

    col_sel, col_info = st.columns([4, 1])
    with col_sel:
        selected_label = st.selectbox(
            "🏏 Select Match",
            options=labels,
            index=active_idx,
            key="match_sel",
        )
    with col_info:
        st.markdown(
            f'<div style="padding-top:28px;font-size:.7rem;color:{disc_col};">'
            f'⟳ {disc_txt}<br>'
            f'<span style="color:#7d8590;">last scan {disc_ts}</span></div>',
            unsafe_allow_html=True,
        )

    # Map selected label back to match dict
    sel_idx  = labels.index(selected_label) if selected_label in labels else 0
    selected = merged[sel_idx]

    # Only call set_active_match when the USER changed the dropdown
    # (session state tracks last known selection — prevents list reorder from flapping)
    user_changed = selected["name"] != st.session_state.get("sel_match", "")
    needs_urls   = not g.active_match.get("urls")
    if user_changed or needs_urls:
        st.session_state.sel_match = selected["name"]
        set_active_match(selected)

    selected_name = selected["name"]

    # ── Peach EID override ────────────────────────────────────────────────────
    # Use when Peach picks the wrong match (e.g. men's vs women's with same team names).
    # Paste the Peach game URL (or just the numeric EID) and press Enter.
    with st.expander("🍑  Peach URL override", expanded=False):
        st.markdown(
            '<p style="color:#8b949e;font-size:.78rem;margin:0 0 8px;">'
            'Paste the full Peach URL or just the numeric EID to force Peach to the correct match.<br>'
            'Example: <code>https://peachexch.com/game-details/4/600823139</code> or just <code>600823139</code></p>',
            unsafe_allow_html=True,
        )
        _peach_input = st.text_input(
            "Peach URL / EID",
            value="",
            placeholder="600823139 or full URL",
            key="peach_eid_input",
            label_visibility="collapsed",
        )
        if st.button("Apply Peach URL", key="peach_eid_apply"):
            _raw = (_peach_input or "").strip()
            # Extract numeric EID from full URL or bare number
            _eid_m = re.search(r'(\d{7,12})', _raw)
            if _eid_m:
                _eid = _eid_m.group(1)
                _new_peach_url = f"https://peachexch.com/game-details/4/{_eid}"
                # Update active match URLs
                _am = dict(g.active_match)
                _am["urls"] = dict(_am.get("urls") or {})
                _am["urls"]["Peach"] = _new_peach_url
                with g.match_lock:
                    g.active_match = _am
                # Signal Peach scraper to close and reopen its tab with the new URL
                g.site_force_reopen.add("Peach")
                st.success(f"Peach will navigate to EID {_eid} on next poll.")
                logger.info(f"[UI] Peach EID override → {_eid}")
            else:
                st.error("Could not extract a numeric EID from the input.")

    # ── Pre-load match tabs ────────────────────────────────────────────────────
    with st.expander("⚙  Pre-load matches", expanded=False):
        st.markdown(
            '<p style="color:#8b949e;font-size:.78rem;margin:0 0 10px;">'
            'Check matches to open background browser tabs. '
            'Switching to a pre-loaded match is instant — no login or navigation delay.</p>',
            unsafe_allow_html=True,
        )
        if "preload_names" not in st.session_state:
            st.session_state.preload_names = set()

        new_preload: set[str] = set()
        chunk = st.columns(2)
        for i, m in enumerate(merged):
            mname     = m["name"]
            is_active = mname == selected_name
            ready_cnt = sum(
                1 for sn in SCRAPERS
                if g.tab_pool_status.get(sn, {}).get(mname) == "ready"
            )
            total_sites = len(SCRAPERS)
            col = chunk[i % 2]

            if is_active:
                tab_txt = f"{ready_cnt}/{total_sites} tabs ready" if ready_cnt else "opening tabs…"
                col.markdown(
                    f'<div class="pl-active">'
                    f'<span>● &nbsp;{_h(mname)}</span>'
                    f'<span style="font-size:.7rem;font-weight:400;color:#56d364;">'
                    f'monitoring &nbsp;·&nbsp; {tab_txt}</span>'
                    f'</div>',
                    unsafe_allow_html=True,
                )
                new_preload.add(mname)
            else:
                tab_badge = ""
                if ready_cnt > 0:
                    tab_badge = f"  ✓ {ready_cnt}/{total_sites}"
                elif mname in st.session_state.preload_names:
                    tab_badge = "  ⏳"
                label = _match_label(m) + tab_badge
                if col.checkbox(label, value=(mname in st.session_state.preload_names),
                                key=f"preload_{mname}"):
                    new_preload.add(mname)

        st.session_state.preload_names = new_preload
        with g.pool_lock:
            g.selected_matches = [
                m for m in merged
                if m["name"] in new_preload and m["name"] != selected_name
            ]

        # ── Tab status chips ───────────────────────────────────────────────
        any_tabs = any(g.tab_pool_status.get(sn) for sn in SCRAPERS)
        if any_tabs:
            st.markdown(
                '<div style="margin-top:12px;padding-top:10px;'
                'border-top:1px solid #21262d;">'
                '<span style="color:#7d8590;font-size:.68rem;font-weight:700;'
                'text-transform:uppercase;letter-spacing:.6px;">Tab status</span>'
                '</div>',
                unsafe_allow_html=True,
            )
            for sn in SCRAPERS:
                pool = g.tab_pool_status.get(sn, {})
                if not pool:
                    continue
                chips_html = ""
                for mname, val in pool.items():
                    if val == "ready":
                        cls, sym = "pl-chip-ready", "✓"
                    elif "err" in val.lower():
                        cls, sym = "pl-chip-err", "✕"
                    elif "load" in val.lower():
                        cls, sym = "pl-chip-load", "⏳"
                    else:
                        cls, sym = "pl-chip-none", "·"
                    short = mname[:20]
                    chips_html += (
                        f'<span class="pl-tab-chip {cls}">{sym} {_h(short)}</span> '
                    )
                st.markdown(
                    f'<div class="pl-status-row">'
                    f'<span class="pl-site-lbl">{sn}</span>{chips_html}'
                    f'</div>',
                    unsafe_allow_html=True,
                )

    # ── Player aliases management ──────────────────────────────────────────────
    with st.expander("🔤  Player Aliases", expanded=False):
        st.markdown(
            '<p style="color:#8b949e;font-size:.78rem;margin:0 0 10px;">'
            'When two exchange names refer to the same player but show as separate rows, '
            'add an alias here. Edits to <code>player_aliases.json</code> are hot-reloaded '
            'within seconds — no dashboard restart needed.</p>',
            unsafe_allow_html=True,
        )
        _cur_al = _get_aliases()
        if _cur_al:
            rows_html = "".join(
                '<div style="display:flex;gap:8px;align-items:center;'
                'padding:3px 0;font-size:.8rem;">'
                '<code style="background:#161b22;padding:2px 6px;border-radius:4px;'
                'color:#79c0ff;">' + _h(k) + '</code>'
                '<span style="color:#7d8590;">&#8594;</span>'
                '<code style="background:#161b22;padding:2px 6px;border-radius:4px;'
                'color:#56d364;">' + _h(v) + '</code>'
                '</div>'
                for k, v in sorted(_cur_al.items())
            )
            st.markdown(
                '<div style="margin-bottom:12px;padding:8px;background:#0d1117;'
                'border:1px solid #21262d;border-radius:6px;">' + rows_html + '</div>',
                unsafe_allow_html=True,
            )
        else:
            st.markdown(
                '<p style="color:#7d8590;font-size:.78rem;font-style:italic;">'
                'No aliases defined yet.</p>',
                unsafe_allow_html=True,
            )
        st.markdown(
            '<p style="color:#7d8590;font-size:.73rem;margin:8px 0 4px;">'
            '<b>Add new alias</b></p>',
            unsafe_allow_html=True,
        )
        _alcol1, _alcol2, _alcol3 = st.columns([3, 3, 1])
        _al_from = _alcol1.text_input(
            "Exchange shows", key="alias_from",
            placeholder="e.g. danielle wyatt",
            label_visibility="collapsed",
        )
        _al_to = _alcol2.text_input(
            "Should be (canonical key)", key="alias_to",
            placeholder="e.g. hodge",
            label_visibility="collapsed",
        )
        if _alcol3.button("Add", key="alias_add_btn", use_container_width=True):
            if _al_from.strip() and _al_to.strip():
                _save_alias(_al_from.strip(), _al_to.strip())
                st.success(f"Saved: '{_al_from.strip()}' -> '{_al_to.strip()}'")
                st.rerun()
            else:
                st.warning("Both fields are required.")

    # ── Live panel (fragment — refreshes without URL blinking) ───────────────
    _live_panel()


if not STANDALONE_MODE and not EMBEDDED_MODE:
    # engine.py sets ODDS_STANDALONE=1 and drives the stack itself (no UI).
    # The merged dashboard sets ODDS_EMBED=1 and calls _run(configure_page=False) in its tab.
    _run()
