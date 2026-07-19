"""TomLiveSession — an authenticated TomExch browser page that POSTs to betapi.tomexch.me.

Tom's placement is a clean HTTP API, but betapi.tomexch.me is Cloudflare-protected (403 error 1010 to
plain urllib), so requests must go through a REAL browser request context. This holds a logged-in Tom
page in a background asyncio loop (same sync-facade pattern as SkyExchLiveSession) and exposes
post_json / poll_order for TomExchPlacer. The JWT bearer is read from the page's localStorage.token.
"""
from __future__ import annotations

import asyncio
import json
import sys
import threading
from pathlib import Path

_BASE = "https://betapi.tomexch.me"


class TomLiveSession:
    def __init__(self):
        self._loop = None
        self._page = None
        self._browser = None
        self._pw = None
        self.token = None
        self._ready = threading.Event()
        self._err = None
        self._thread = threading.Thread(target=self._main, daemon=True, name="execbot-tom")
        self._thread.start()
        if not self._ready.wait(timeout=60):        # timed out => open hung; don't return a half-built session
            raise RuntimeError("Tom live session timed out starting")
        if self._err:
            raise RuntimeError(f"Tom live session failed: {self._err}")

    def _main(self):
        self._loop = asyncio.new_event_loop()
        asyncio.set_event_loop(self._loop)
        try:
            self._loop.run_until_complete(self._open())
        except Exception as exc:
            self._err = repr(exc)
            self._ready.set()
            return
        self._ready.set()
        self._loop.run_forever()

    async def _open(self):
        sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "odds_dashboard"))
        from playwright.async_api import async_playwright
        from .capture import _tom_login
        try:
            self._pw = await async_playwright().start()
            self._browser = await self._pw.chromium.launch(channel="chrome", headless=True)
            self._page = await (await self._browser.new_context()).new_page()
            await self._page.goto("https://www.tomexch.com/", wait_until="domcontentloaded", timeout=30_000)
            await self._page.wait_for_timeout(1500)
            await _tom_login(self._page)
            await self._page.wait_for_timeout(2500)
            self.token = await self._page.evaluate("() => localStorage.getItem('token')")
            if not self.token:
                raise RuntimeError("Tom login did not yield a token")
        except Exception:
            try:
                if self._browser is not None:
                    await self._browser.close()
            except Exception:
                pass
            try:
                if self._pw is not None:
                    await self._pw.stop()
            except Exception:
                pass
            raise

    def _run(self, coro, timeout=30):
        fut = asyncio.run_coroutine_threadsafe(coro, self._loop)
        try:
            return fut.result(timeout=timeout)
        except Exception:
            fut.cancel()                 # don't leak the coroutine on the bg loop after a timeout
            raise

    # ── what TomExchPlacer needs (sync) ──────────────────────────────────────
    def post_json(self, endpoint: str, body, token: str) -> dict:
        async def _do():
            resp = await self._page.request.post(
                _BASE + endpoint, data=json.dumps(body),
                headers={"Authorization": f"bearer {token}", "Content-Type": "application/json"})
            try:
                return await resp.json()
            except Exception:
                return {"_text": (await resp.text())[:300], "_status": resp.status}
        return self._run(_do())

    def poll_order(self, market_id: str, selection_id, token: str, event_id: str = "") -> dict | None:
        """Find our just-placed order in /api/orders to read its match status."""
        async def _do():
            body = {"eventId": str(event_id), "page": 1, "limit": 50,
                    "bettingType": ["ODDS", "LINE", "BOOKMAKER", "FANCY", "FANCY-BOOKMAKER"]}
            resp = await self._page.request.post(
                _BASE + "/api/orders", data=json.dumps(body),
                headers={"Authorization": f"bearer {token}", "Content-Type": "application/json"})
            try:
                data = await resp.json()
            except Exception:
                return None
            best = None
            for o in data.get("orders", []):
                if str(o.get("marketId")) == str(market_id) and str(o.get("selectionId")) == str(selection_id):
                    best = o                          # latest matching order (orders come newest-first)
                    break
            return best
        return self._run(_do())

    def close(self):
        try:
            if self._browser is not None:
                self._run(self._browser.close(), timeout=8)
        except Exception:
            pass
        try:
            if self._pw is not None:                 # stop the Playwright driver subprocess (was leaking)
                self._run(self._pw.stop(), timeout=5)
        except Exception:
            pass
        try:
            self._loop.call_soon_threadsafe(self._loop.stop)
        except Exception:
            pass
