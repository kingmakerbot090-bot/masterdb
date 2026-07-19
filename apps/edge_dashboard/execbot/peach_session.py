"""PeachLiveSession — sync facade over the authenticated Peach page (the CDP Chrome on :9222).

Peach can't be opened by a fresh browser (Cloudflare blocks it) and its bet API is AES-encrypted, so
placement is UI-driven on the ALREADY-authenticated, WAF-cleared game-details tab. This ATTACHES to
that tab over CDP and runs coroutines on a background asyncio loop so the sync engine can drive
PeachUiPlacer (same sync-facade pattern as SkyExchLiveSession).

Two hard rules, both because the tab is the keep-alive invariant (see [[ops-peach-runbook]]):
  * NEVER navigate — navigation is what trips Peach's WAF. Placement is in-page clicks only (open
    slip, type stake, Submit), which do not navigate, so they're safe.
  * NEVER close the CDP browser on cleanup — detach only. Closing it would kill the keep-alive Chrome.
It can only place on the match that tab currently shows (match_slug reports it).
"""
from __future__ import annotations

import asyncio
import socket
import threading

_CDP = "http://127.0.0.1:9222"
_PORT = 9222


class PeachLiveSession:
    def __init__(self, target_eid: str | None = None):
        # target_eid: attach to the game-details tab for THIS Peach eid (multi-match — one tab per
        # match). None = the first/only game-details tab (the single-match keep-alive default).
        self._target_eid = str(target_eid) if target_eid else None
        self._loop = None
        self._page = None
        self._browser = None
        self._pw = None
        self._ready = threading.Event()
        self._err = None
        self._thread = threading.Thread(target=self._main, daemon=True, name="execbot-peach")
        self._thread.start()
        if not self._ready.wait(timeout=30):        # timed out => open hung; don't return a half-built session
            raise RuntimeError("Peach live session timed out starting")
        if self._err:
            raise RuntimeError(f"Peach live session failed: {self._err}")

    @staticmethod
    def cdp_up() -> bool:
        try:
            with socket.create_connection(("127.0.0.1", _PORT), timeout=1.5):
                return True
        except Exception:
            return False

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
        from playwright.async_api import async_playwright
        try:
            self._pw = await async_playwright().start()
            self._browser = await self._pw.chromium.connect_over_cdp(_CDP)
            if not self._browser.contexts:
                raise RuntimeError("no Peach browser context on CDP :9222")
            ctx = self._browser.contexts[0]
            # Use an already-loaded game-details tab — NO navigation. Do NOT fall back to an
            # arbitrary tab or open a new one on the protected keep-alive Chrome (that could type a
            # bet into the wrong tab, or add a stray tab). If it's not on a match, fail construction —
            # the engine then skips the Peach leg rather than placing against the wrong page.
            # With target_eid set (multi-match), attach ONLY to that match's tab; else the first
            # game-details tab (single-match keep-alive default).
            def _match(p):
                u = p.url or ""
                if "game-details" not in u:
                    return False
                return (f"/game-details/4/{self._target_eid}" in u) if self._target_eid else True
            self._page = next((p for p in ctx.pages if _match(p)), None)
            if self._page is None:
                what = (f"no game-details tab for eid {self._target_eid}" if self._target_eid
                        else "no game-details tab on the CDP Chrome (keep-alive not on a match)")
                raise RuntimeError(f"Peach: {what}")
        except Exception:
            # NEVER close the CDP browser (keep-alive Chrome); only stop the Playwright driver we started.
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

    # ── what PeachUiPlacer needs ─────────────────────────────────────────────
    def page(self):
        return self._page

    def run(self, coro, timeout=30):
        return self._run(coro, timeout)

    def match_slug(self) -> str:
        """The game-details slug the tab is on (e.g. '4/820884733') — placement only works on this
        match. The engine checks it before routing a Peach leg here."""
        url = (self._page.url if self._page else "") or ""
        return url.split("/game-details/", 1)[1] if "/game-details/" in url else ""

    def close(self):
        # DETACH only — never close the CDP browser (it is the keep-alive Chrome).
        try:
            self._loop.call_soon_threadsafe(self._loop.stop)
        except Exception:
            pass
