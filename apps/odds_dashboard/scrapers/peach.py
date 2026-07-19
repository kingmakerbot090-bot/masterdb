"""
Peach scraper — peachexch.com
==============================
React SPA with the same DOM structure as ALLExchange.

Login flow (R24.py pattern — avoids Cloudflare WAF):
  1. Open HOME (peachexch.com) — Cloudflare allows first nav from fresh context.
  2. If login form visible → fill real credentials + submit.
  3. Wait up to 90 s for URL to change (handles manual reCAPTCHA solve in headed mode).
  4. Wait for game links to render in the SPA.
  5. Find the match link by name-matching → navigate via JS (avoids WAF on goto()).
  6. Wait for market DOM.

Uses a Chrome persistent-profile directory so the session survives process restarts
without needing to export/import cookies via JSON.

DOM structure (same as ALLExchange):
  div.game-market
    div.market-title > span          → market name
    div.market-body > div.market-row → one per runner
      .market-nation-name            → runner name
      .market-odd-box.back  .market-odd → best back price
      .market-odd-box.lay   .market-odd → best lay  price
"""

from __future__ import annotations

import json
import os
import random
import re
import socket
import subprocess
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

from loguru import logger
from playwright.async_api import Page

from config import MANUAL_LOGIN, SESSION_PATHS, PEACH_CREDS

try:                                   # ordered list of interchangeable origins (auto-failover)
    from config import PEACH_ORIGINS as _PEACH_ORIGINS
except ImportError:                    # pragma: no cover — older config, single origin
    _PEACH_ORIGINS = None

try:                                   # white-label origin (see config.PEACH_BASE_URL)
    from config import PEACH_BASE_URL as _PEACH_BASE_URL
except ImportError:                    # pragma: no cover — older config, keep the original site
    _PEACH_BASE_URL = "https://peachexch.com"

if not _PEACH_ORIGINS:
    _PEACH_ORIGINS = [dict(url=_PEACH_BASE_URL,
                           **{k: (PEACH_CREDS or {}).get(k, "") for k in ("username", "password")})]

# Opt-in demo-account fallback. Off by default: silently substituting a demo account for a
# failed real login produced plausible-looking odds from the wrong account, and clobbered the
# real session in the shared Chrome profile. Set PEACH_ALLOW_DEMO=1 to restore the old behaviour.
PEACH_ALLOW_DEMO = os.environ.get("PEACH_ALLOW_DEMO", "").strip() in ("1", "true", "True")
from models import MarketOdds, RunnerOdds, SiteSnapshot
from .base import BaseScraper

# ── Site constant ─────────────────────────────────────────────────────────────

# Origin only. peachexch.com and its white labels (allpanelexch9.co) serve the SAME SPA, the same
# DOM and the same backend event IDs, so every selector, the SPA pushState navigation and the EID
# cache carry over unchanged. Switch origins in config.py; nothing else here is site-specific.
BASE_URL = _PEACH_BASE_URL

# Dedicated Chrome profile — session stored natively, survives restarts.
# Shared across the monorepo via state/peach_profile (see cricketlib.paths).
from cricketlib.paths import PEACH_PROFILE, STATE  # noqa: E402

# Peach runtime state lives beside the ONE peach_profile under state/, so the
# dashboard scraper and the standalone login_peach.py warm-up always agree on it
# regardless of the working directory they're launched from.
# Game links cache written by login_peach.py — lets _setup_page use direct EID
# path so the WAF-triggering game-list XHR is never needed in the dashboard.
_GAME_LINKS_CACHE = STATE / "peach_game_links.json"

# Persistent NEGATIVE cache: matches confirmed absent from Peach's game list. Opening a Peach tab
# for a match with no eid falls back to loading home to search the list — a document GET, the one
# request Cloudflare rate-limits. For a match that simply is not on Peach ('Namibia v Vidarbha'),
# that home GET finds nothing and, repeated across match-switch churn, warms the rate rule until it
# 403s and takes a WORKING origin down. Once we have READ the list and confirmed a match is absent,
# remember it here (across match_version bumps AND restarts) and never load home for it again. TTL'd
# because a match can be listed later (pre-match): after it expires we re-check once.
_NOT_ON_PLATFORM = STATE / "peach_not_on_platform.json"
NOT_ON_PLATFORM_TTL_S = 5400.0            # 90 min


def _norm_match(name: str) -> str:
    return re.sub(r"\s+", " ", (name or "").strip().lower())


def mark_not_on_platform(match_name: str) -> None:
    """Record that `match_name` is absent from Peach's game list (persisted, TTL'd)."""
    try:
        d = json.loads(_NOT_ON_PLATFORM.read_text(encoding="utf-8")) if _NOT_ON_PLATFORM.exists() else {}
    except Exception:
        d = {}
    d[_norm_match(match_name)] = {"ts": time.time(), "name": match_name}
    try:
        _NOT_ON_PLATFORM.parent.mkdir(parents=True, exist_ok=True)
        _NOT_ON_PLATFORM.write_text(json.dumps(d), encoding="utf-8")
        logger.info(f"[Peach] '{match_name[:30]}' recorded not-on-platform "
                    f"(skip home lookups for {NOT_ON_PLATFORM_TTL_S / 60:.0f}m)")
    except Exception:
        pass


def is_not_on_platform(match_name: str) -> bool:
    """True if `match_name` was recently confirmed absent from Peach (within TTL). Never raises."""
    try:
        d = json.loads(_NOT_ON_PLATFORM.read_text(encoding="utf-8"))
        e = d.get(_norm_match(match_name))
        return bool(e) and (time.time() - float(e.get("ts", 0)) < NOT_ON_PLATFORM_TTL_S)
    except Exception:
        return False

# ── WAF cooldown + ORIGIN FAILOVER, PERSISTED ON DISK ────────────────────────
# Persisted so it outlives the process: the 600s backoff used to be a local var in _run_site, so a
# restart reset it and re-navigated immediately, refreshing Cloudflare's rate rule -- how a 10-min
# block became an hour. It is now PER-ORIGIN. The block is per-origin, not per-IP: measured
# 2026-07-10 15:56 through one real Chrome, seconds apart, allpanelexch9.co -> 403 while
# peachexch.com -> 200. So instead of idling on a cooldown we FAIL OVER to the other origin
# (config.PEACH_ORIGINS); each origin has its own account and its own cooldown entry.
_WAF_COOLDOWN = STATE / "peach_waf_cooldown.json"   # { origin_url: {"until":..,"reason":..}, ... }
WAF_COOLDOWN_S = 600.0

# The currently-selected origin's credentials. select_origin() keeps this and BASE_URL in step.
_ACTIVE_CREDS = {k: _PEACH_ORIGINS[0].get(k, "") for k in ("username", "password")}


def _load_cooldowns() -> dict:
    try:
        d = json.loads(_WAF_COOLDOWN.read_text(encoding="utf-8"))
        # Migrate the old single-origin shape {"until":..,"origin":..} -> {origin: {...}}.
        if "until" in d and "origin" in d:
            return {d["origin"]: {"until": d["until"], "reason": d.get("reason", "")}}
        return d if isinstance(d, dict) else {}
    except Exception:
        return {}


def _save_cooldowns(d: dict) -> None:
    try:
        _WAF_COOLDOWN.parent.mkdir(parents=True, exist_ok=True)
        _WAF_COOLDOWN.write_text(json.dumps(d), encoding="utf-8")
    except Exception as exc:
        logger.warning(f"[Peach] could not persist WAF cooldowns: {exc!r}")


def origin_cooldown_remaining(origin: str) -> float:
    """Seconds left on `origin`'s WAF cooldown; 0.0 when clear."""
    e = _load_cooldowns().get(origin)
    if not e:
        return 0.0
    try:
        return max(0.0, float(e.get("until", 0)) - time.time())
    except Exception:
        return 0.0


def waf_cooldown_remaining() -> float:
    """Seconds left on the CURRENT origin's cooldown (0.0 when clear)."""
    return origin_cooldown_remaining(BASE_URL)


def select_origin() -> str:
    """Point BASE_URL + _ACTIVE_CREDS at the best origin and return it.

    Prefer, in config order, the first origin whose cooldown is CLEAR. If every origin is cooling,
    pick the one expiring soonest (least bad). Sets the module globals the rest of the file reads,
    so a switch needs no other coordination. Logs only on an actual change of origin.
    """
    global BASE_URL, _ACTIVE_CREDS
    best, best_left = None, None
    for o in _PEACH_ORIGINS:
        left = origin_cooldown_remaining(o["url"])
        if left <= 0:
            best = o
            best_left = 0
            break
        if best_left is None or left < best_left:
            best, best_left = o, left
    if best is None:                       # no origins configured (should not happen)
        return BASE_URL
    if best["url"] != BASE_URL:
        logger.warning(f"[Peach] switching origin -> {best['url']} "
                       + (f"(all cooling; {best_left:.0f}s least)" if best_left
                          else "(clear)"))
    BASE_URL = best["url"]
    _ACTIVE_CREDS = {k: best.get(k, "") for k in ("username", "password")}
    return BASE_URL


def active_creds() -> dict:
    """Credentials for the currently-selected origin (see select_origin)."""
    return dict(_ACTIVE_CREDS)


def set_waf_cooldown(seconds: float = WAF_COOLDOWN_S, reason: str = "") -> None:
    """Record a WAF block against the CURRENT origin, then fail over to the other if it is clear."""
    d = _load_cooldowns()
    d[BASE_URL] = {"until": time.time() + float(seconds),
                   "set_at": datetime.now(timezone.utc).isoformat(),
                   "reason": reason[:200]}
    _save_cooldowns(d)
    logger.warning(f"[Peach] WAF cooldown set for {seconds:.0f}s on {BASE_URL} — {reason[:70]}")
    prev = BASE_URL
    if select_origin() != prev:
        logger.warning(f"[Peach] failing over from {prev} to {BASE_URL} (no long wait)")


def waf_cooldown_present() -> bool:
    """Does ANY origin currently have an active cooldown? Used to decide when to tidy the file."""
    return any(origin_cooldown_remaining(o["url"]) > 0 for o in _PEACH_ORIGINS)


def clear_waf_cooldown() -> None:
    """Called after a SUCCESSFUL extract on the current origin: its block is demonstrably over."""
    d = _load_cooldowns()
    if d.pop(BASE_URL, None) is not None:
        _save_cooldowns(d)
        logger.info(f"[Peach] WAF cooldown cleared for {BASE_URL} — a successful extract proves it")


# ── Real-Chrome CDP spawn (shared by login_peach.py and the dashboard) ────────

CDP_PORT  = 9222
CDP_WAIT_S = 30           # seconds to wait for the CDP port; a cold Chrome start exceeded 15s
_PID_FILE = STATE / "peach_chrome.pid"


def find_chrome_exe() -> Optional[str]:
    """Return path to the real Chrome executable on Windows, or None."""
    candidates = [
        os.path.expandvars(r"%ProgramFiles%\Google\Chrome\Application\chrome.exe"),
        os.path.expandvars(r"%ProgramFiles(x86)%\Google\Chrome\Application\chrome.exe"),
        os.path.expandvars(r"%LOCALAPPDATA%\Google\Chrome\Application\chrome.exe"),
        r"C:\Program Files\Google\Chrome\Application\chrome.exe",
        r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
    ]
    return next((p for p in candidates if Path(p).exists()), None)


def _cdp_port_open() -> bool:
    try:
        with socket.create_connection(("127.0.0.1", CDP_PORT), timeout=1.5):
            return True
    except Exception:
        return False


def _kill_locked_profile_chrome() -> None:
    """Terminate Chrome processes holding peach_profile WITHOUT a CDP port.

    Such an instance owns the profile lock: any new Chrome we spawn just hands
    off its URL to it and exits, so CDP on 9222 never comes up and callers
    would spawn again on every retry — endless Chrome pileup. The profile is
    exclusive to this project, so killing its locked instance is always safe.
    """
    try:
        import psutil
    except ImportError:
        return
    needle = "peach_profile"
    for proc in psutil.process_iter(["name", "cmdline"]):
        try:
            if (proc.info["name"] or "").lower() != "chrome.exe":
                continue
            cmd = " ".join(proc.info["cmdline"] or []).lower()
            if "--type=" in cmd:
                continue   # renderer/gpu child — killing the main process is enough
            if needle in cmd and f"--remote-debugging-port={CDP_PORT}" not in cmd:
                logger.warning(f"[Peach] Killing Chrome PID {proc.pid} — holds profile lock without CDP")
                proc.kill()
        except Exception:
            continue


def spawn_cdp_chrome() -> bool:
    """Ensure a real Chrome with the peach profile is serving CDP on port 9222.

    A plain Chrome subprocess carries no Playwright automation fingerprint, so
    it passes Cloudflare bot scoring that blocks launch_persistent_context.
    Callers connect to it afterwards via connect_over_cdp; closing the CDP
    connection leaves Chrome (and its CF clearance) alive.

    Returns True only once the CDP port actually accepts connections — never
    spawns a second instance when one is already up.
    """
    if _cdp_port_open():
        return True
    chrome = find_chrome_exe()
    if not chrome:
        logger.warning("[Peach] Chrome executable not found — cannot spawn CDP Chrome")
        return False
    # A profile-locked Chrome without CDP would swallow our spawn — clear it first
    _kill_locked_profile_chrome()
    PEACH_PROFILE.mkdir(exist_ok=True)
    _PID_FILE.parent.mkdir(parents=True, exist_ok=True)
    # ALWAYS open the Peach site as the start page — this is what earns and holds Cloudflare's
    # clearance cookie for the profile. A brief experiment (2026-07-11) opened about:blank during a
    # cooldown to "avoid a request"; it backfired badly: a Chrome that starts blank never warms CF
    # clearance, so EVERY later navigation hits a fresh challenge and 403s (4 home loads in 3h, all
    # instant 403s — a clearance failure, not rate-limiting). Earning clearance with one load is
    # worth far more than the every-subsequent-load that fails without it.
    proc = subprocess.Popen(
        [
            chrome,
            f"--remote-debugging-port={CDP_PORT}",
            f"--user-data-dir={PEACH_PROFILE.absolute()}",
            "--no-first-run",
            "--no-default-browser-check",
            "--disable-blink-features=AutomationControlled",
            # Keep background match tabs updating (no timer/render throttling) so
            # pooled tabs don't freeze their odds when not in the foreground.
            "--disable-background-timer-throttling",
            "--disable-backgrounding-occluded-windows",
            "--disable-renderer-backgrounding",
            BASE_URL,   # earns + holds Cloudflare clearance for the profile
        ],
        creationflags=subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP,
    )
    try:
        _PID_FILE.write_text(str(proc.pid), encoding="utf-8")
    except Exception:
        pass
    # Block until CDP is actually reachable so callers never race or re-spawn.
    # 15s was not enough for a COLD Chrome start (2026-07-10 15:41:59: port never opened, the
    # caller fell through to a fingerprinted Playwright context, and its first request to /home
    # 403'd — a timeout here costs an IP flag, so be generous).
    for _ in range(CDP_WAIT_S):
        time.sleep(1)
        if _cdp_port_open():
            logger.info(f"[Peach] Real Chrome spawned (PID {proc.pid}) — CDP port {CDP_PORT} ready")
            return True
    logger.warning(f"[Peach] Spawned Chrome (PID {proc.pid}) but CDP port {CDP_PORT} never opened "
                   f"after {CDP_WAIT_S}s")
    return False

# ── JS predicates ─────────────────────────────────────────────────────────────

_HOME_READY_JS = """() => (
    document.querySelectorAll('a[href*="/game-details/4/"]').length > 0 ||
    [...document.querySelectorAll('button, a, [role="button"]')]
        .some(el => (el.textContent || '').toLowerCase().includes('demo')
               && window.getComputedStyle(el).display !== 'none'
               && window.getComputedStyle(el).visibility !== 'hidden')
)"""

# A password input must be VISIBLE to mean "the login form is up". Peach is an SPA and keeps
# the login modal in the DOM after a successful login, merely hidden. Testing for mere presence
# made _real_login declare failure on a login that had in fact just succeeded.
_LOGIN_FORM_JS = """() => [...document.querySelectorAll('input[type="password"]')]
    .some(el => el.offsetParent !== null && el.getClientRects().length > 0)"""

# What the manual-login poll waits for: the login form is gone, i.e. you are in. Derived from
# _LOGIN_FORM_JS rather than rewritten, so the two can never disagree on what the form looks like.
_LOGGED_IN_JS = f"() => !({_LOGIN_FORM_JS})()"

_RECAPTCHA_JS = """() => !!document.querySelector(
    '.g-recaptcha, iframe[src*="recaptcha"], #recaptcha, .grecaptcha-badge')"""

_CF_CHALLENGE_JS = """() => {
    if (document.querySelector('#challenge-form, .cf-turnstile, #cf-chl-widget')) return true;
    const t = (document.title || '') + ' ' +
              (document.body ? document.body.innerText.slice(0, 400) : '');
    return /just a moment|checking your browser|verify you are human|attention required|cloudflare/i.test(t);
}"""

_MARKET_READY_JS = """() => (
    document.querySelectorAll('.market-odd').length > 0 ||
    document.querySelectorAll('.market-row').length > 0 ||
    document.querySelectorAll('.game-market').length > 0
)"""

_GAME_LINKS_JS = """
() => {
    const out = [];
    document.querySelectorAll('a[href*="/game-details/4/"]').forEach(a => {
        const href = a.href || '';
        const text = (a.textContent || '').trim().replace(/\\s+/g, ' ');
        if (href && text) out.push({ href, text });
    });
    return out;
}
"""

def save_game_links(links: list) -> None:
    """Persist game links (as returned by _GAME_LINKS_JS) to the shared cache
    so _eid_from_cache can serve the direct-EID fast path.

    Shared by login_peach.py and the dashboard scraper. Refreshing this every
    time the game list is actually visible keeps the cache warm, so a WAF
    flare on the game-list XHR never strands the scraper: without a fresh
    cache the 4h stale guard in _eid_from_cache rejects the old file and the
    only remaining path is the WAF-prone game list on home.
    """
    try:
        _GAME_LINKS_CACHE.parent.mkdir(parents=True, exist_ok=True)
        _GAME_LINKS_CACHE.write_text(
            json.dumps({
                "timestamp": datetime.now(timezone.utc).isoformat(),
                "links": [
                    {
                        "text": g["text"],
                        "href": g["href"],
                        "eid":  g["href"].rstrip("/").split("/")[-1],
                    }
                    for g in links
                ],
            }, indent=2),
            encoding="utf-8",
        )
        logger.debug(f"[Peach] Game links cached → {_GAME_LINKS_CACHE} ({len(links)} entries)")
    except Exception as exc:
        logger.warning(f"[Peach] Could not save game links cache: {exc}")


_EXTRACT_JS = """
() => {
    const markets = [];
    for (const gm of document.querySelectorAll('.game-market')) {
        const titleEl = gm.querySelector('.market-title span');
        const marketName = titleEl ? titleEl.textContent.trim() : null;
        if (!marketName) continue;

        // Per-market MAX BET cap: Peach renders a "Max: N" (and "Min: N") limit row
        // inside each game-market. That number is the largest stake the book will
        // accept on this market — the only liquidity signal these books expose — so we
        // capture it and attach it to every runner as back_size/lay_size. Absent -> null.
        let gmMax = null;
        for (const lrow of gm.querySelectorAll('.market-row')) {
            const lnm = lrow.querySelector('.market-nation-name');
            const lt  = lnm ? lnm.textContent.trim() : '';
            const mm  = lt.match(/max[:\\s]*([\\d,]+(?:\\.\\d+)?)/i);
            if (mm) {
                const v = parseFloat(mm[1].replace(/,/g, ''));
                if (!isNaN(v) && v > 0) { gmMax = v; break; }
            }
        }

        const runners = [];
        for (const row of gm.querySelectorAll('.market-row')) {
            if (row.classList.contains('suspended') || row.classList.contains('disabled') || row.classList.contains('market-suspend')) continue;
            const nameEl = row.querySelector('.market-nation-name');
            if (!nameEl) continue;
            const name = nameEl.textContent.trim();
            if (!name || /max:|min:|ball\\s+running/i.test(name)) continue;

            const getValRate = (box) => {
                if (!box) return { val: null, rate: 100 };
                if (box.classList.contains('suspended') || box.classList.contains('disabled') || 
                    box.classList.contains('suspend') || box.querySelector('.lock') || 
                    box.querySelector('i.fa-lock') || box.textContent.includes('SUSPENDED')) {
                    return { val: null, rate: 100 };
                }
                const nums = [];
                const walker = document.createTreeWalker(box, NodeFilter.SHOW_TEXT);
                let node;
                while ((node = walker.nextNode())) {
                    const t = node.textContent.trim();
                    if (!t || t === '-') continue;
                    const n = parseFloat(t);
                    if (!isNaN(n) && isFinite(n)) nums.push(n);
                }
                if (nums.length === 0) return { val: null, rate: 100 };
                const val  = nums[0];
                const last = nums[nums.length - 1];
                const rate = (nums.length > 1 && last !== val && last >= 5 && last <= 300)
                             ? last : 100;
                return { val, rate };
            };

            const backBox = row.querySelector('.market-odd-box.back');
            const layBox  = row.querySelector('.market-odd-box.lay');
            const { val: back, rate: backRate } = getValRate(backBox);
            const { val: lay,  rate: layRate  } = getValRate(layBox);

            if (back === null && lay === null) continue;

            const rateTag = (backRate !== 100 || layRate !== 100)
                            ? `(${backRate}/${layRate})` : '';
            runners.push({ name: name + rateTag, back, lay,
                           back_size: gmMax, lay_size: gmMax });
        }
        if (runners.length > 0) markets.push({ market_name: marketName, runners });
    }
    return { markets };
}
"""


def _match_qualifier(name: str) -> str:
    """Team-strength / category that distinguishes otherwise-identical fixtures:
    "India A" vs "India W" vs "India U19" vs senior "India". Returns '' for senior.
    """
    n = name.lower()
    if "women" in n or re.search(r"\bw\b", n):   return "w"
    if re.search(r"\bu-?19\b", n):               return "u19"
    if re.search(r"\bu-?23\b", n):               return "u23"
    if "emerging" in n:                          return "emerging"
    if re.search(r"\bxi\b", n):                  return "xi"
    if re.search(r"\ba\b", n):                   return "a"
    return ""


def _names_compatible(needle: str, candidate: str) -> bool:
    """True only if `candidate` can be the SAME fixture as `needle`.

    Guards the fuzzy EID lookup against matching the wrong match: a needle that
    shares a country with a different fixture ("Sri Lanka A v India A" vs
    "Sri Lanka W v Scotland W") must not match. Requires (1) the same A/W/U19/…
    qualifier and (2) when the needle names two sides, BOTH sides represented.
    """
    if _match_qualifier(needle) != _match_qualifier(candidate):
        return False
    cand_words = {w for w in re.split(r"[\W_]+", candidate.lower()) if len(w) >= 3}
    sides = [
        {w for w in re.split(r"[\W_]+", p) if len(w) >= 3 and w != "women"}
        for p in re.split(r"\s+v(?:s)?\s+", needle.lower(), maxsplit=1)
    ]
    if len(sides) == 2 and all(sides):
        return all(bool(side & cand_words) for side in sides)
    needle_words = {w for w in re.split(r"[\W_]+", needle.lower()) if len(w) >= 3}
    return len(needle_words & cand_words) >= 2


def _eid_from_cache(match_name: str) -> Optional[str]:
    """Look up a cached EID for match_name from login_peach.py's game links dump.

    Returns the EID string if a confident, UNAMBIGUOUS name match is found, else
    None. Falls back gracefully if the cache file is missing or stale (>4 hours).
    A wrong match here loads a different game's odds under this match, so the
    matcher requires both teams + a compatible qualifier (see _names_compatible).
    """
    try:
        if not _GAME_LINKS_CACHE.exists():
            return None
        data = json.loads(_GAME_LINKS_CACHE.read_text(encoding="utf-8"))
        # Reject stale cache (older than 4 hours)
        ts = datetime.fromisoformat(data.get("timestamp", "2000-01-01T00:00:00+00:00"))
        age_h = (datetime.now(timezone.utc) - ts).total_seconds() / 3600
        if age_h > 4:
            logger.debug(f"[Peach] Game links cache is {age_h:.1f}h old — ignoring")
            return None
        needle = match_name.lower()
        best_eid, best_score = None, 0
        for entry in data.get("links", []):
            text = entry.get("text", "")
            if not _names_compatible(match_name, text):
                continue   # different fixture — skip even if some words overlap
            score = sum(1 for w in needle.split() if len(w) >= 3 and w in text.lower())
            if score > best_score:
                best_score, best_eid = score, entry.get("eid")
        if best_score >= 2 and best_eid:
            logger.info(f"[Peach] Cache hit: {match_name!r} → EID {best_eid} (score={best_score})")
            return best_eid
        logger.info(f"[Peach] No confident cache match for {match_name!r} — using game list")
    except Exception as exc:
        logger.debug(f"[Peach] Game links cache read error: {exc}")
    return None


class MatchNotOnPlatform(ValueError):
    """Raised when the current match is not listed on Peach's game menu."""


class MarketDomNotReady(ValueError):
    """The game-details page loaded and we are authenticated, but the market DOM has not rendered
    yet (transient slow render). Signals _run_site to re-navigate VIA SPA, NOT via a home reload —
    a home document GET is what Cloudflare rate-limits, so reloading home to fix a slow render is
    what turns it into a WAF block."""


class NotAuthenticated(ValueError):
    """The session for this origin is logged out (login form present). On a reCAPTCHA-gated origin
    automation cannot re-login, so _run_site should FAIL OVER to an origin that is authenticated
    rather than retry this dead session. Needs a manual login to restore the blocked origin."""


class PeachScraper(BaseScraper):
    site_name    = "Peach"
    session_path = SESSION_PATHS["Peach"]
    selectors    = {}
    # Use real Chrome binary + persistent profile for Cloudflare resistance.
    # launch_persistent_profile triggers launch_persistent_context in _run_site.
    launch_channel            = "chrome"
    launch_persistent_profile = PEACH_PROFILE

    _cached_eid:        Optional[str] = None
    _cached_match_name: Optional[str] = None

    async def _build_context(self, browser):
        sp  = Path(self.session_path)
        kw: dict = {
            "viewport":   {"width": 1366, "height": 768},
            "user_agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/124.0.0.0 Safari/537.36"
            ),
        }
        if sp.exists():
            kw["storage_state"] = str(sp)
            logger.info(f"[{self.site_name}] Cookies loaded ← {sp}")
        else:
            logger.warning(f"[{self.site_name}] No session at {sp} — scraping unauthenticated")
        ctx = await browser.new_context(**kw)
        await ctx.add_init_script(
            "Object.defineProperty(navigator,'webdriver',{get:()=>undefined});"
        )
        return ctx

    # ── Human-like input helpers ──────────────────────────────────────────────

    async def _human_mouse_to(self, page: Page, tx: float, ty: float) -> None:
        sx = tx + random.randint(-300, 300)
        sy = ty + random.randint(-200, 200)
        await page.mouse.move(sx, sy)
        steps = random.randint(2, 4)
        for i in range(1, steps + 1):
            frac = i / (steps + 1)
            wobble_x = random.randint(-20, 20) * (1 - frac)
            wobble_y = random.randint(-10, 10) * (1 - frac)
            await page.mouse.move(sx + (tx - sx) * frac + wobble_x,
                                  sy + (ty - sy) * frac + wobble_y)
            await page.wait_for_timeout(random.randint(30, 80))
        await page.mouse.move(tx + random.uniform(-2, 2), ty + random.uniform(-2, 2))
        await page.wait_for_timeout(random.randint(60, 120))

    async def _human_click(self, page: Page, locator) -> None:
        box = await locator.bounding_box()
        if not box:
            await locator.click()
            return
        cx = box["x"] + box["width"]  * random.uniform(0.35, 0.65)
        cy = box["y"] + box["height"] * random.uniform(0.35, 0.65)
        await self._human_mouse_to(page, cx, cy)
        await page.mouse.click(cx, cy)

    async def _human_type(self, page: Page, text: str) -> None:
        for ch in text:
            await page.keyboard.type(ch, delay=random.randint(60, 180))
            if random.random() < 0.08:
                await page.wait_for_timeout(random.randint(200, 500))

    # ── SPA navigation (WAF-safe) ─────────────────────────────────────────────

    async def _spa_goto(self, page: Page, href: str) -> None:
        """Navigate to a game-details URL WITHOUT issuing a document request.

        Peach's WAF now 403s document GETs of /game-details/* (SPA deep links)
        and flags the whole session afterwards, so goto()/location.href are no
        longer safe. Real users reach game pages via client-side routing only:
        click the matching game link when it is in the DOM, else drive the
        router directly with history.pushState + a popstate event.
        """
        path = "/game-details" + href.split("/game-details", 1)[1]
        try:
            loc = page.locator(f'a[href*="{path}"]')
            if await loc.count() > 0:
                await self._human_click(page, loc.first)
                await page.wait_for_timeout(500)
                if path in page.url:
                    return
        except Exception:
            pass
        await page.evaluate(
            "(p) => { history.pushState({}, '', p);"
            " window.dispatchEvent(new PopStateEvent('popstate')); }",
            path,
        )

    # ── Cloudflare challenge handling ─────────────────────────────────────────

    async def _wait_cf_clear(self, page: Page, max_wait_s: int = 60) -> bool:
        """If a Cloudflare challenge page is showing, wait for it to auto-clear.

        Real Chrome usually passes the managed challenge within seconds without
        interaction. Returns True when no challenge is showing (or it cleared),
        False if the challenge persisted past max_wait_s.
        """
        try:
            if not await page.evaluate(_CF_CHALLENGE_JS):
                return True
        except Exception:
            return True
        logger.warning(f"[{self.site_name}] Cloudflare challenge detected — waiting up to {max_wait_s}s for auto-clear")
        waited = 0
        while waited < max_wait_s:
            await page.wait_for_timeout(2_000)
            waited += 2
            try:
                if not await page.evaluate(_CF_CHALLENGE_JS):
                    logger.info(f"[{self.site_name}] Cloudflare challenge cleared after {waited}s")
                    return True
            except Exception:
                # Navigation in flight = challenge just passed
                await page.wait_for_timeout(1_500)
                return True
        logger.error(
            f"[{self.site_name}] Cloudflare challenge NOT cleared after {max_wait_s}s — "
            "run login_peach.py or solve it manually in the browser window"
        )
        return False

    # ── Login ─────────────────────────────────────────────────────────────────

    async def _login(self, page: Page) -> bool:
        """Wait for a manual login (default), or try real credentials if MANUAL_LOGIN=False.

        The demo fallback used to be unconditional. When the configured credentials were wrong
        or expired, this silently clicked "Login with demo ID" and carried on scraping — under a
        different account, with demo odds, reporting no error. Worse, Peach shares one Chrome
        profile, so the demo session OVERWROTE a real login established by hand. A failed login
        must be loud: bad odds attributed to the right account are more dangerous than no odds.
        """
        # ── Manual login: you type it, in the real Chrome window on CDP 9222 ───
        # This is the origin's OWN window, so whichever origin failover selected is the one
        # you are looking at. The persistent profile keeps the session across restarts, and
        # peachexch's reCAPTCHA — which no automation here can pass — is just another field
        # to a human. Nothing else in this method runs.
        if MANUAL_LOGIN:
            return await self._await_manual_login(
                page,
                lambda p: p.evaluate(_LOGGED_IN_JS),
                hint=f"logging in to {BASE_URL} — solve the reCAPTCHA if it appears",
            )

        # Credentials for the CURRENTLY-SELECTED origin (failover picks the account with it).
        creds    = active_creds() or PEACH_CREDS or {}
        username = creds.get("username", "").strip()
        password = creds.get("password", "").strip()
        if username and password:
            ok = await self._real_login(page, username, password)
            if ok:
                return True
            logger.error(
                f"[{self.site_name}] REAL LOGIN FAILED for user {username!r} — credentials in "
                f"config.py are wrong or expired. NOT falling back to the demo account (it would "
                f"overwrite your real session in state/peach_profile). Fix PEACH_CREDS, or log in "
                f"by hand via login_peach.py."
            )
        else:
            logger.error(f"[{self.site_name}] No PEACH_CREDS configured — cannot log in.")
        if not PEACH_ALLOW_DEMO:
            return False
        logger.warning(f"[{self.site_name}] PEACH_ALLOW_DEMO=1 — logging into the DEMO account. "
                       f"Odds will NOT be from your real account.")
        return await self._demo_login(page)

    async def _real_login(self, page: Page, username: str, password: str) -> bool:
        """Fill credentials and submit; behaves like a human user."""
        try:
            await page.wait_for_selector("input[type='password']", timeout=8_000)

            # Locate fields
            u_field = None
            for sel in ["input[placeholder*='sername' i]", "input[name*='user' i]",
                        "input[type='text']", "input[id*='user' i]"]:
                loc = page.locator(sel)
                if await loc.count() > 0:
                    u_field = loc.first
                    break

            p_field = page.locator("input[type='password']").first

            if not u_field:
                logger.warning(f"[{self.site_name}] Username field not found")
                return False

            # Human-like pause before typing
            await page.wait_for_timeout(random.randint(800, 1800))

            # Chrome's password manager AUTOFILLS this form — the profile has the credentials
            # saved from an earlier successful login, so both fields already contain text when
            # we arrive. Typing then APPENDED to it: the username became "darsh2608darsh2608"
            # and the password 16 characters, and Peach rejected the login. Clear first.
            # (This is why login worked once and failed on every attempt afterwards.)
            try:
                await u_field.fill("")
                await p_field.fill("")
            except Exception as _clr:
                logger.debug(f"[{self.site_name}] could not clear autofilled fields: {_clr!r}")

            await self._human_click(page, u_field)
            await page.wait_for_timeout(random.randint(300, 700))
            await self._human_type(page, username)
            await page.wait_for_timeout(random.randint(400, 900))

            # Tab or click to password
            if random.random() < 0.5:
                await page.keyboard.press("Tab")
                await page.wait_for_timeout(random.randint(200, 500))
            await self._human_click(page, p_field)
            await page.wait_for_timeout(random.randint(250, 600))
            await self._human_type(page, password)
            await page.wait_for_timeout(random.randint(500, 1200))

            # Verify what is actually IN the fields before submitting. Autofill, a dropped
            # keystroke or a stolen focus all end the same way — the site sees credentials we
            # never meant to send, and the only symptom is a login that "just fails". Repair
            # with fill() rather than submitting garbage.
            try:
                got_u = await u_field.input_value()
                got_p = await p_field.input_value()
                if got_u != username or got_p != password:
                    logger.warning(
                        f"[{self.site_name}] login fields wrong before submit "
                        f"(user {got_u!r} vs {username!r}, password {len(got_p)} vs "
                        f"{len(password)} chars) — repairing with fill()"
                    )
                    await u_field.fill(username)
                    await p_field.fill(password)
            except Exception as _vfy:
                logger.debug(f"[{self.site_name}] could not verify login fields: {_vfy!r}")

            # Find submit button — prefer exact "Login", exclude "Demo"
            login_btn = None
            for sel in ["button[type='submit']", "input[type='submit']"]:
                loc = page.locator(sel)
                if await loc.count() > 0:
                    login_btn = loc.first
                    break
            if not login_btn:
                for text in ["Login", "Sign In", "Log In"]:
                    loc = page.locator("button").filter(has_text=text)
                    for i in range(await loc.count()):
                        btn = loc.nth(i)
                        if "demo" not in (await btn.text_content() or "").lower():
                            login_btn = btn
                            break
                    if login_btn:
                        break

            if login_btn:
                await self._human_click(page, login_btn)
            else:
                await p_field.press("Enter")

            await page.wait_for_timeout(random.randint(4000, 7000))
            logger.info(f"[{self.site_name}] Real login submitted | url={page.url}")

            # Poll for the outcome instead of sampling once: the SPA may take a few seconds to
            # route to /home. Success = we reached an authenticated URL, or the VISIBLE login
            # form went away. (Presence of a hidden password input means nothing here.)
            for _ in range(15):
                if any(x in page.url for x in ("/home", "/sport", "/game")):
                    logger.info(f"[{self.site_name}] Real login OK for {username!r} | url={page.url}")
                    return True
                if not await page.evaluate(_LOGIN_FORM_JS):
                    logger.info(f"[{self.site_name}] Real login OK for {username!r} "
                                f"(login form dismissed) | url={page.url}")
                    return True
                await page.wait_for_timeout(1000)

            if await page.evaluate(_RECAPTCHA_JS):
                logger.warning(f"[{self.site_name}] Login blocked by reCAPTCHA — solve it in the "
                               f"Chrome window (profile state/peach_profile, CDP 9222)")
            else:
                logger.warning(f"[{self.site_name}] Login form still visible 15s after submit — "
                               f"credentials for {username!r} may be wrong | url={page.url}")
            return False

        except Exception as exc:
            logger.warning(f"[{self.site_name}] Real login error: {exc}")
            return False

    async def _demo_login(self, page: Page) -> bool:
        """Click a demo-login button with human-like mouse movement."""
        demo_loc = None
        for text in ["Login with demo ID", "Demo Login", "Login With Demo ID",
                     "Demo ID Login", "Login with Demo", "Play Demo"]:
            loc = page.get_by_text(text, exact=False)
            if await loc.count() > 0:
                demo_loc = loc.first
                logger.info(f"[{self.site_name}] Demo button: {text!r}")
                break

        if demo_loc is None:
            for sel in ["[class*='demo']", "button[class*='demo']", "a[class*='demo']"]:
                try:
                    loc = page.locator(sel)
                    if await loc.count() > 0:
                        demo_loc = loc.first
                        break
                except Exception:
                    continue

        if demo_loc is None:
            logger.warning(f"[{self.site_name}] No demo button found")
            return False

        try:
            await demo_loc.scroll_into_view_if_needed()
            await page.wait_for_timeout(random.randint(500, 1200))
            await self._human_click(page, demo_loc)
        except Exception:
            await demo_loc.click()

        await page.wait_for_timeout(random.randint(2500, 4500))
        logger.info(f"[{self.site_name}] Demo login clicked")
        return True

    # ── Navigation ────────────────────────────────────────────────────────────

    @staticmethod
    def _match_score(link_text: str, match_name: str) -> int:
        lt = link_text.lower()
        mn = re.sub(r'v([A-Z])', r' \1', match_name)
        mn = mn.lower().replace(" v ", " ").replace(" vs ", " ")
        words = [w for w in re.split(r'[\W_]+', mn) if len(w) >= 4]
        return sum(1 for w in words if w in lt)

    def _best_link(self, game_links: list[dict], match_name: str,
                   open_date: str = "") -> Optional[str]:
        """Return best-matching game link, breaking ties by scheduled time.

        When multiple links have the same name-match score (e.g. men's vs women's
        fixture with identical team names), parse HH:MM from each link's text and
        pick the one whose time is closest to open_date (ISO format from discovery).
        """
        best_score = 0
        tied: list[dict] = []
        for g in game_links:
            # Same fixture-compatibility guard as the cache path: a link that
            # shares a country but is a different fixture (women's/A-team/U19, or
            # only one team in common) must not win, even with word overlap.
            if not _names_compatible(match_name, g["text"]):
                continue
            s = self._match_score(g["text"], match_name)
            if s > best_score:
                best_score = s
                tied = [g]
            elif s == best_score and s > 0:
                tied.append(g)

        if best_score < 1:
            return None
        if len(tied) == 1:
            return tied[0]["href"]

        # Tie-break: prefer the link whose time is closest to open_date
        if open_date:
            try:
                match_dt = datetime.fromisoformat(open_date.replace("Z", "+00:00"))
                if match_dt.tzinfo is None:
                    match_dt = match_dt.replace(tzinfo=timezone.utc)

                def _time_delta(link: dict) -> float:
                    m = re.search(r'\b(\d{1,2}):(\d{2})\b', link["text"])
                    if not m:
                        return float("inf")
                    h, mi = int(m.group(1)), int(m.group(2))
                    # Build a candidate datetime on the same calendar day as open_date
                    try:
                        cand = match_dt.replace(hour=h, minute=mi, second=0, microsecond=0)
                    except Exception:
                        return float("inf")
                    return abs((cand - match_dt).total_seconds())

                tied.sort(key=_time_delta)
                logger.info(
                    f"[{self.site_name}] Timing tie-break for {match_name!r}: "
                    + ", ".join(
                        f"{g['text'][:30]}→Δ{_time_delta(g):.0f}s" for g in tied[:4]
                    )
                )
            except Exception as exc:
                logger.debug(f"[{self.site_name}] Timing tie-break error: {exc}")

        return tied[0]["href"]

    async def _setup_page(self, page: Page, url: str, match_name: str,
                          open_date: str = "") -> None:
        """Full setup: go home → login → wait for game links → navigate to match."""
        self._cached_eid        = None
        self._cached_match_name = None
        _open_date = open_date

        direct_eid = None
        if url and "/game-details/4/" in url:
            direct_eid = url.rstrip("/").split("/")[-1]
        # Fall back to game links cache written by login_peach.py.
        # This lets us use the direct-EID path (skips game-list XHR) even when
        # no explicit EID was passed, avoiding the WAF-blocked game list request.
        if not direct_eid and match_name:
            direct_eid = _eid_from_cache(match_name)

        logger.info(f"[{self.site_name}] Loading home | eid={direct_eid}")

        # Step 1: open home — Cloudflare allows first nav from fresh context
        await page.goto(BASE_URL, timeout=60_000, wait_until="domcontentloaded")
        await self._wait_cf_clear(page)
        # If home itself 403s, the cookie session has been WAF-flagged (usually by
        # an earlier document request to /game-details/*). Do NOT clear cookies to
        # recover: auth lives in the g_token cookie, so clearing it logs Peach out
        # and re-login needs a reCAPTCHA no automation can pass. Instead raise a
        # WAF-tagged error so _run_site backs off 10 min; the flag is transient and
        # the SPA-navigation path below never trips it again. Re-warm with
        # login_peach.py if the flag outlives the backoff.
        try:
            _body0 = await page.evaluate("() => document.body?.innerText?.slice(0, 200) || ''")
        except Exception:
            _body0 = ""
        if "WAF BLOCK" in _body0:
            logger.warning(
                f"[{self.site_name}] Home WAF-flagged (403) — backing off; "
                "run login_peach.py to re-warm if it persists"
            )
            raise MatchNotOnPlatform("Peach home WAF-blocked (403) — session flagged, backing off")
        try:
            await page.wait_for_url(
                lambda u: any(x in u for x in ("home", "sport", "game")),
                timeout=5_000,
            )
        except Exception:
            pass
        logger.info(f"[{self.site_name}] Home loaded: {page.url}")

        # Step 2: login if needed
        login_visible = "/home" not in page.url and await page.evaluate(_LOGIN_FORM_JS)
        if login_visible:
            logger.info(f"[{self.site_name}] Login form visible — submitting credentials")
            pre_url = page.url
            await self._login(page)
            # Step 3: wait for redirect — give 90 s for manual reCAPTCHA solve
            logger.info(
                f"[{self.site_name}] Waiting for login redirect (90 s) — "
                "solve reCAPTCHA in the browser window if needed"
            )
            try:
                await page.wait_for_url(
                    lambda u: u.rstrip("/") != pre_url.rstrip("/") and "game-details" not in u,
                    timeout=90_000,
                )
                logger.info(f"[{self.site_name}] Login confirmed — url={page.url}")
            except Exception:
                logger.warning(f"[{self.site_name}] URL unchanged after login | url={page.url}")
                await page.screenshot(path="debug_peach_login.png")
            # Dismiss any post-login modal
            close = page.locator(".modal.show .btn-close, .modal.show [data-bs-dismiss='modal']")
            if await close.count() > 0:
                await close.first.click()
                await page.wait_for_timeout(400)
        else:
            logger.info(f"[{self.site_name}] Already authenticated — no login form")

        # Brief warmup after home load — gives CF bot-scoring JS time to settle
        await page.wait_for_timeout(random.randint(2500, 4000))
        try:
            await page.mouse.move(
                random.randint(200, 900), random.randint(150, 500),
                steps=random.randint(5, 10),
            )
            await page.wait_for_timeout(random.randint(400, 800))
            await page.evaluate("window.scrollBy(0, 100)")
            await page.wait_for_timeout(random.randint(500, 1000))
            await page.evaluate("window.scrollBy(0, -100)")
        except Exception:
            pass

        # Step 4a: direct EID fast-path — skip game list (WAF blocks home-page XHR)
        if direct_eid:
            target_href = f"{BASE_URL}/game-details/4/{direct_eid}"
            logger.info(
                f"[{self.site_name}] Direct EID fast-path (eid={direct_eid}) — "
                "skipping game list to avoid WAF"
            )
            # Retry the wait via IN-PLACE SPA navigation, never by reloading home. A slow or empty
            # first render is transient (proven: this same eid rendered 9 markets minutes earlier),
            # but the OLD behaviour raised on the first miss, and _run_site's retry then ran a full
            # _setup_page whose page.goto(home) is a DOCUMENT GET — precisely the request Cloudflare
            # rate-limits and the whole reason SPA nav exists. So a transient empty render was being
            # converted into a WAF block. Observed 2026-07-10 16:27 on England W v India W. Re-issue
            # the pushState nav (client-side, WAF-safe) a few times before giving up.
            _market_ready = False
            for _attempt in range(3):
                await self._spa_goto(page, target_href)
                await page.wait_for_timeout(3000)
                try:
                    await page.wait_for_function(_MARKET_READY_JS, timeout=20_000)
                    logger.info(f"[{self.site_name}] Market ready at {page.url}"
                                + (f" (attempt {_attempt + 1})" if _attempt else ""))
                    _market_ready = True
                    break
                except Exception:
                    visible = await page.evaluate(
                        "() => document.body?.innerText?.slice(0, 300) || ''"
                    )
                    # A real WAF page will not clear on retry — bail immediately so _run_site's
                    # 10-min backoff engages instead of us re-hitting it.
                    if "WAF BLOCK" in visible:
                        raise ValueError(
                            f"Peach WAF-blocked (403) on direct navigation to eid={direct_eid}"
                        )
                    logger.warning(
                        f"[{self.site_name}] Market DOM not ready (attempt {_attempt + 1}/3), "
                        f"re-navigating via SPA | url={page.url} | body={visible[:120]!r}"
                    )
            if not _market_ready:
                await page.screenshot(path="debug_peach_market.png")
                # DISTINGUISH "logged out" from "slow render". The auth check at step 1 ("Already
                # authenticated — no login form") can FALSE-POSITIVE: peachexch renders its login
                # form a beat after domcontentloaded, so the check passes, the SPA-goto lands on a
                # page that silently bounces to login, and markets never appear. That is not a
                # transient render — the session is dead, and on a reCAPTCHA-gated origin automation
                # cannot re-login. Treat it like a block so _run_site FAILS OVER to an origin that
                # IS authenticated, instead of backing off 120s on a dead session forever.
                # (Root cause of 2026-07-10 17:03: peachexch logged out, allpanelexch9 logged in.)
                _login_visible = await page.evaluate(_LOGIN_FORM_JS)
                if _login_visible:
                    # Under MANUAL_LOGIN the premise above ("automation cannot re-login") no
                    # longer holds — the reCAPTCHA that blocks automation is just another field
                    # to a human. Offer the window before failing over: the origin we are already
                    # warm on is worth more than a cold one, and failing over ALSO puts this
                    # origin on a cooldown you would then have to wait out.
                    if MANUAL_LOGIN and await self._login(page):
                        # Authenticated again, but this page is still the bounced one. Re-navigate
                        # via SPA (never a home document GET — that is what trips the WAF).
                        raise MarketDomNotReady(
                            f"Peach re-authenticated by hand on {BASE_URL} — "
                            f"re-navigating to eid={direct_eid}"
                        )
                    logger.warning(f"[{self.site_name}] session logged OUT on {BASE_URL} "
                                   f"(login form re-appeared) — needs manual reCAPTCHA login")
                    raise NotAuthenticated(
                        f"Peach not authenticated on {BASE_URL} — login form present"
                    )
                # Genuinely a plain empty render (still logged in, NOT a WAF page). Marker so
                # _run_site re-navigates via SPA rather than reloading home.
                raise MarketDomNotReady(
                    f"Market DOM not ready after 3 SPA attempts for eid={direct_eid}"
                )
            # Refresh the game-links cache from the match page's side menu (if
            # rendered) so the direct-EID path survives past the 4h stale guard
            # without ever needing the WAF-prone game-list XHR on home. Always
            # include the entry just verified (market DOM is ready right now).
            try:
                links = await page.evaluate(_GAME_LINKS_JS)
                if not any(g["href"].rstrip("/").endswith(f"/{direct_eid}") for g in links):
                    links.append({"text": match_name, "href": target_href})
                save_game_links(links)
            except Exception:
                pass
            self._cached_eid        = direct_eid
            self._cached_match_name = match_name
            return

        # Step 4b: wait for game links (general case — no EID provided)
        try:
            await page.wait_for_function(
                "() => document.querySelectorAll('a[href*=\"/game-details/4/\"]').length > 0",
                timeout=60_000,
            )
        except Exception:
            visible = await page.evaluate("() => document.body?.innerText?.slice(0, 300) || ''")
            logger.warning(f"[{self.site_name}] No game links after login | body={visible!r}")
            # WAF rule tripped on the game-list request — logging in again won't
            # help; only a fresh EID cache (direct navigation) bypasses this.
            if "WAF BLOCK" in visible:
                raise MatchNotOnPlatform(
                    "Peach game list WAF-blocked (403) — needs fresh EID cache "
                    "(state/peach_game_links.json) for the direct-navigation bypass"
                )
            # Login form still visible = session not established — try logging in again
            still_login = await page.evaluate(_LOGIN_FORM_JS)
            if still_login:
                logger.info(f"[{self.site_name}] Login form back — re-running login")
                await self._login(page)
                try:
                    await page.wait_for_function(
                        "() => document.querySelectorAll('a[href*=\"/game-details/4/\"]').length > 0",
                        timeout=60_000,
                    )
                except Exception:
                    raise MatchNotOnPlatform(
                        "Peach login failed — game links not visible after re-login"
                    )
            else:
                raise MatchNotOnPlatform("No game links visible after login on Peach")

        game_links = await page.evaluate(_GAME_LINKS_JS)
        logger.info(
            f"[{self.site_name}] Game links ({len(game_links)}): "
            + str([f"{g['text'][:30]} → {g['href'].split('/')[-1]}" for g in game_links[:10]])
        )
        # Persist while we have them — keeps the direct-EID cache warm so later
        # setups (tab reloads, restarts) can skip this WAF-prone game-list step.
        if game_links:
            save_game_links(game_links)

        # Step 5: find match link — exact eid first, then name-match
        target_href = None
        if direct_eid:
            for g in game_links:
                if g["href"].rstrip("/").endswith(f"/{direct_eid}"):
                    target_href = g["href"]
                    break
        if not target_href:
            target_href = self._best_link(game_links, match_name, open_date=_open_date)

        if not target_href:
            available = [g["text"] for g in game_links[:10]]
            # DEFINITIVE: we read the game list and this match is not in it. Remember it, so we
            # never load home to look for it again — repeated home GETs for a not-on-Peach match
            # (e.g. 'Namibia v Vidarbha') are what warm Cloudflare's rate rule until it 403s and
            # takes a WORKING origin down. See is_not_on_platform / the _run_site pre-check.
            mark_not_on_platform(match_name)
            raise MatchNotOnPlatform(
                f"Match {match_name!r} not found on Peach. Available: {available}"
            )

        eid = target_href.rstrip("/").split("/")[-1]
        self._cached_eid        = eid
        self._cached_match_name = match_name

        # Navigate inside the SPA — a document request to /game-details/* trips the WAF
        logger.info(f"[{self.site_name}] Navigating to match (eid={eid})")
        await self._spa_goto(page, target_href)
        await page.wait_for_timeout(2000)

        # Step 6: wait for market DOM
        try:
            await page.wait_for_function(_MARKET_READY_JS, timeout=30_000)
            logger.info(f"[{self.site_name}] Market ready at {page.url}")
        except Exception:
            await page.screenshot(path="debug_peach_market.png")
            visible = await page.evaluate("() => document.body?.innerText?.slice(0, 300) || ''")
            logger.warning(f"[{self.site_name}] Market DOM missing | url={page.url} | body={visible!r}")
            raise ValueError(f"Market DOM not found after navigation to eid={eid}")

    async def _navigate_to_match(self, page: Page, url: str, match_name: str) -> None:
        """Navigate to a (possibly new) match in the existing browser session."""
        if match_name != self._cached_match_name:
            self._cached_eid        = None
            self._cached_match_name = None

        # Fast path: use cached event ID (SPA navigation — direct goto trips the WAF)
        if self._cached_eid:
            direct = f"{BASE_URL}/game-details/4/{self._cached_eid}"
            logger.info(f"[{self.site_name}] Direct navigate (cached eid={self._cached_eid})")
            try:
                if "peachexch.com" not in page.url:
                    await page.goto(BASE_URL, timeout=45_000, wait_until="domcontentloaded")
                    await self._wait_cf_clear(page)
                await self._spa_goto(page, direct)
                await page.wait_for_function(_MARKET_READY_JS, timeout=25_000)
                return
            except MatchNotOnPlatform:
                raise
            except Exception as exc:
                logger.warning(f"[{self.site_name}] Cached eid failed: {exc} — re-scanning")
                self._cached_eid = None

        # Full path: go home, re-login if needed, find match
        await self._setup_page(page, url, match_name)

    # ── Extraction ────────────────────────────────────────────────────────────

    async def _extract_from_page(self, page: Page, match_name: str) -> SiteSnapshot:
        if "/home" in page.url:
            raise ValueError(f"[{self.site_name}] Page drifted to /home — re-navigation needed")

        result      = await page.evaluate(_EXTRACT_JS)
        raw_markets = result.get("markets", [])

        markets: list[MarketOdds] = []
        for m in raw_markets:
            runners = [
                RunnerOdds(name=r["name"], back=r["back"], lay=r["lay"],
                           back_size=r.get("back_size"), lay_size=r.get("lay_size"))
                for r in m.get("runners", [])
                if "draw" not in r["name"].lower()
            ]
            if runners:
                markets.append(MarketOdds(market_name=m["market_name"], runners=runners))

        if not markets:
            info = await page.evaluate("""() => ({
                title: document.title, url: window.location.href,
                game_market: document.querySelectorAll('.game-market').length,
                market_odd:  document.querySelectorAll('.market-odd').length,
            })""")
            logger.warning(
                f"[{self.site_name}] 0 markets | title={info['title']!r} "
                f"game_market={info['game_market']} market_odd={info['market_odd']}"
            )

        logger.info(
            f"[{self.site_name}] Extracted {len(markets)} markets: "
            + ", ".join(f"{m.market_name}({len(m.runners)}r)" for m in markets)
        )
        return SiteSnapshot(site=self.site_name, match_name=match_name, markets=markets)

    # ── One-shot scrape (compare_runs.py / manual testing) ───────────────────

    async def _scrape_page(self, page: Page, url: str, match_name: str) -> SiteSnapshot:
        await self._setup_page(page, url, match_name)
        result = await self._extract_from_page(page, match_name)
        if not result.markets:
            raise ValueError("No markets found in DOM.")
        return result
