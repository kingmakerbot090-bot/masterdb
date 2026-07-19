"""
Cricket Live Odds Dashboard — Configuration
==========================================
Edit this file before each match.

Steps:
  1. Set MATCHES — name + event URLs. Leave SkyExch/TomExch/LuckyExch blank to
     auto-fill via discovery. ALLExchange needs its own event ID (found on their
     home page — different from Betfair IDs).
  2. Set ALLEXCH_CREDS if you have a real ALLExchange account (bypasses reCAPTCHA).
"""

from pathlib import Path

from cricketlib.paths import SESSIONS as SESSIONS_DIR  # shared state/sessions/

# ── SkyExch credentials ───────────────────────────────────────────────────────
SKYEXCH_CREDS = {
    "username": "botn1",
    "password": "Nokia123",
    "base_url": "https://bxawscf.skyexchange.club",
}

# ── ALLExchange credentials (optional) ────────────────────────────────────────
# Set username/password if you have a real account.
# Demo login works at off-peak hours; at peak (IPL time) reCAPTCHA blocks it.
ALLEXCH_CREDS = {
    "username": "darsh2608",
    "password": "Nokia234",
}

# ── Peach ─────────────────────────────────────────────────────────────────────
# allpanelexch9.co is a WHITE LABEL of peachexch.com: same SPA, same DOM, same backend event IDs.
# Switching origin is a config change, not a fork -- but the CREDENTIALS are per-origin.
#
# THE WAF BLOCK IS PER-ORIGIN, NOT PER-IP. Measured 2026-07-10 15:56 through the SAME real Chrome,
# seconds apart:
#     https://allpanelexch9.co  -> HTTP 403, title "403 | WAF Block"
#     https://peachexch.com     -> HTTP 200, login form present
# (On 2026-07-10 ~01:00 both 403'd at once, which made it LOOK IP-wide. That was a coincidence.)
# So when one origin is blocked, switch to the other rather than waiting the cooldown out.
# TWO INTERCHANGEABLE ORIGINS, each with its own account. The scraper AUTO-FAILS-OVER: when one
# origin's WAF cooldown is active it uses the other, so a block on one never takes Peach down (they
# are independent — proven above). Order = preference; the first with a clear cooldown wins.
# Order = preference. allpanelexch9 is FIRST because it is the origin currently logged in (manual
# login 2026-07-10). peachexch is reCAPTCHA-gated and its session had expired — automation cannot
# re-login there, so it needs a manual reCAPTCHA login before it is usable again. Once peachexch is
# re-warmed you can move it back to the front; failover will use whichever is authenticated.
PEACH_ORIGINS = [
    {"url": "https://allpanelexch9.co", "username": "bbbb00123",  "password": "Nokia234"},
    {"url": "https://peachexch.com",    "username": "darsh2608",  "password": "Nokia234"},
]

# Back-compat: some call sites still import these. They point at the FIRST origin; the live
# selection (peach.BASE_URL / active creds) is chosen at runtime from PEACH_ORIGINS.
PEACH_BASE_URL = PEACH_ORIGINS[0]["url"]
PEACH_CREDS = {k: PEACH_ORIGINS[0][k] for k in ("username", "password")}

# ── TomExch credentials (optional) ─────────────────────────────────────────────
# Used by save_session.py to auto-login when saving a TomExch browser session.
TOMEXCH_CREDS = {
    "username": "tesbot01",
    "password": "Nokia@234",
}

# ── Today's match ─────────────────────────────────────────────────────────────
# Discovery auto-fills SkyExch/TomExch/LuckyExch once the match goes live.
# If discovery misses the event, set MATCHES manually.
# Each entry may include:
#   name, eventId, marketId, allEventId, and/or explicit per-site urls.
# Example:
# MATCHES = [
#     {
#         "name": "Gujarat Titans v Rajasthan Royals",
#         "eventId": "1234567",
#         "marketId": "1234567.789",
#         "allEventId": "9876543",
#     }
# ]
# If ALLExchange uses a different ID, set allEventId for that site only.
MATCHES = []   # populated at runtime by discovery — no hardcoded default

# ── Session files ─────────────────────────────────────────────────────────────
# SESSIONS_DIR now comes from cricketlib.paths (shared state/sessions/) — see import above.
SESSION_PATHS = {
    "ALLExchange": SESSIONS_DIR / "allexchange.json",
    "Peach":       SESSIONS_DIR / "peach.json",
    "TomExch":     SESSIONS_DIR / "tomexch.json",
    "SkyExch":     SESSIONS_DIR / "skyexch.json",
    "LuckyExch":   SESSIONS_DIR / "luckyexch.json",
}

# ── Team → player keyword mapping ────────────────────────────────────────────
# Used by the "Batting First" selector to filter players in p1-p4 slots.
TEAM_PLAYERS: dict[str, list[str]] = {
    "srh":  ["head", "abhishek", "klaasen", "nitish", "markram"],
    "rr":   ["samson", "jaiswal", "parag", "buttler", "hetmyer", "sooryavanshi"],
    "rcb":  ["kohli", "salt"],
    "gt":   ["gill", "sudharsan"],
    "mi":   ["rohit", "pandya", "kishan"],
    "csk":  ["dhoni", "jadeja"],
    "dc":   ["pant", "brook", "iyer", "nair", "jurel"],
    "kkr":  ["iyer", "rashid", "rabada"],
    "pbks": ["ashwin"],
    "lsg":  [],
}

# ── Playwright settings ───────────────────────────────────────────────────────
HEADLESS   = False     # Cloudflare blocks headless
TIMEOUT_MS = 30_000

# ── Manual login ──────────────────────────────────────────────────────────────
# When True (the default), NO scraper ever types credentials. On finding a logged-out
# session it brings the browser window to the front and waits for YOU to log in by hand,
# then saves the session and carries on — no restart needed.
#
# Why this is the default: every automated path here is a liability. SkyExch's is captcha
# OCR that mis-reads; Peach's is reCAPTCHA-gated and cannot be automated at all; and a
# failed auto-login on Peach's SHARED Chrome profile can clobber a good hand-made session.
# A human at the keyboard beats all three, and the credentials below then go unused.
#
# Set MANUAL_LOGIN = False to restore the old credential-filling behaviour exactly.
MANUAL_LOGIN = True

# How long a scraper waits for you before giving up on that site (seconds). It does NOT
# fall back to credentials on timeout — it fails loudly and the site is skipped until the
# next attempt, which will wait for you again.
MANUAL_LOGIN_TIMEOUT_S = 300


# ── Local overrides (untracked) ───────────────────────────────────────────────
# config.local.py is gitignored and was clearly meant to hold real credentials, but
# nothing ever loaded it. Anything defined there wins over the defaults above, so you
# can keep working credentials out of the tracked file:
#
#     # config.local.py
#     PEACH_CREDS = {"username": "...", "password": "..."}
#
# It runs LAST, so it can override any name in this module.
_local = Path(__file__).with_name("config.local.py")
if _local.exists():
    exec(compile(_local.read_text(encoding="utf-8"), str(_local), "exec"), globals())

