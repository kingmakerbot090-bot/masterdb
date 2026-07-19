"""TomExch auth — a cached JWT bearer for the betapi.tomexch.me placement API.

Tom's HTTP API authenticates with `Authorization: bearer <JWT>` (no cookie); the JWT lives in the
site's localStorage.token after login and lasts ~9h. Rather than drive a browser per placement, we
log in once (headless, via the same _tom_login the capture uses), read the token, and cache it to
state/tom_token.json with its expiry. get_token() returns a still-valid cached token or refreshes.
"""
from __future__ import annotations

import base64
import json
import time
from pathlib import Path

try:
    from cricketlib.paths import STATE
except Exception:                                  # pragma: no cover
    STATE = Path(__file__).resolve().parents[4] / "state"

_CACHE = STATE / "tom_token.json"
_SKEW = 300          # refresh this many seconds before the JWT actually expires


def _jwt_exp(token: str) -> float:
    """Expiry (unix seconds) from a JWT's payload, or 0 if unreadable."""
    try:
        payload = token.split(".")[1]
        payload += "=" * (-len(payload) % 4)                 # pad base64url
        return float(json.loads(base64.urlsafe_b64decode(payload)).get("exp", 0))
    except Exception:
        return 0.0


def _cached() -> str | None:
    try:
        d = json.loads(_CACHE.read_text(encoding="utf-8"))
        tok = d.get("token")
        if tok and _jwt_exp(tok) > time.time() + _SKEW:
            return tok
    except Exception:
        pass
    return None


async def _fetch_token_async() -> str | None:
    """Headless login -> read localStorage.token."""
    import sys
    sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "odds_dashboard"))
    from playwright.async_api import async_playwright
    from .capture import _tom_login
    async with async_playwright() as pw:
        b = await pw.chromium.launch(channel="chrome", headless=True)
        pg = await (await b.new_context()).new_page()
        try:
            await pg.goto("https://www.tomexch.com/", wait_until="domcontentloaded", timeout=30_000)
            await pg.wait_for_timeout(1500)
            await _tom_login(pg)
            await pg.wait_for_timeout(2500)
            tok = await pg.evaluate("() => localStorage.getItem('token')")
        finally:
            await b.close()
    return tok


def get_token(force: bool = False) -> str | None:
    """A valid Tom JWT bearer, from cache or a fresh headless login. None if login failed."""
    if not force:
        tok = _cached()
        if tok:
            return tok
    import asyncio
    try:
        tok = asyncio.run(_fetch_token_async())
    except RuntimeError:                                     # already in a loop — caller handles
        raise
    if tok:
        _CACHE.parent.mkdir(parents=True, exist_ok=True)
        _CACHE.write_text(json.dumps({"token": tok, "exp": _jwt_exp(tok)}), encoding="utf-8")
    return tok
