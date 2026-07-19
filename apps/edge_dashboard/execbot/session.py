"""SkyExchLiveSession — one authenticated SkyExch page that does BOTH jobs the live engine needs:
resolve the premium selectionId from the rendered DOM, and POST placements through its own cookies.

Why a background-loop + sync facade: Playwright is async but the engine loop is sync. Rather than
make the whole engine async, this runs the page in an asyncio loop on a background thread and
exposes plain sync methods (resolve_premium / post / confirm) that submit a coroutine and block for
the result. The engine stays simple; the browser stays in one place.

It is ONLY constructed on the LIVE path (see engine). Dry-run never builds one, so nothing here can
run without an explicit live arm. It PLACES nothing itself — it just carries requests the placer
builds; the placer decides what to send.
"""
from __future__ import annotations

import asyncio
import json
import sys
import threading
import time
import urllib.parse
from pathlib import Path

from . import resolve

_BASE = "https://bxawscf.skyexchange.club"


class SkyExchLiveSession:
    def __init__(self, betfair_event_id: str, match_name: str, market_id_1x: str | None = None):
        self.eid = str(betfair_event_id)
        self.mid = str(market_id_1x) if market_id_1x else None   # 1.xxx exchange marketId (URL needs it)
        self.match = match_name
        self.url = None                       # resolved fullMarket URL, for diagnostics
        self._loop = None
        self._page = None
        self._browser = None
        self._pw = None
        self._ready = threading.Event()
        self._err = None
        self._thread = threading.Thread(target=self._thread_main, daemon=True, name="execbot-sky")
        self._thread.start()
        if not self._ready.wait(timeout=120):     # timed out => _open hung; do NOT return a half-built session
            raise RuntimeError("SkyExch live session timed out starting (open hung)")
        if self._err:
            raise RuntimeError(f"SkyExch live session failed to start: {self._err}")

    # ── background asyncio loop hosting the authenticated premium page ────────
    def _thread_main(self):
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
        from scrapers.skyexch import SkyExchPremScraper
        try:
            await self._open_inner(SkyExchPremScraper, async_playwright)
        except Exception:
            # clean up a partially-launched driver/browser so a failed construction doesn't leak them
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

    async def _open_inner(self, SkyExchPremScraper, async_playwright):
        self._pw = await async_playwright().start()
        # HEADED REAL CHROME, not headless Chromium. Sky's exposure/bet server rejects a headless/bot
        # session ("can't find this user on exposure server") even when the page shows logged-in —
        # Cloudflare blocks headless (the scraper runs headed for the same reason). Real Chrome + headed
        # + the anti-automation flag is what lets the bet server accept the session. Set SKY_PLACE_HEADLESS=1
        # to force the old headless behaviour (e.g. a server with no display).
        import os as _os
        _headless = _os.environ.get("SKY_PLACE_HEADLESS", "") in ("1", "true", "True")
        self._browser = await self._pw.chromium.launch(
            channel="chrome", headless=_headless,
            args=["--disable-blink-features=AutomationControlled"])
        sc = SkyExchPremScraper()
        ctx = await sc._build_context(self._browser)       # loads sessions/skyexch.json (auth cookies)
        self._page = await ctx.new_page()
        if not self.mid:
            self.mid = await self._discover_market_id(sc)  # the 1.xxx match-odds id, from the eid
        # If we have the marketId, go direct (fast, unambiguous). Else let the scraper discover the
        # fullMarket URL by match name (navigates the lobby — slower, keyword-matched).
        url = (f"{_BASE}/exchange/member/fullMarket?eventType=4&eventId={self.eid}&marketId={self.mid}"
               if self.mid else "")           # "" => _setup_page discovers the URL by match name
        self.url = url or f"(discover by name: {self.match})"
        try:
            await sc._setup_page(self._page, url, self.match)     # login + nav + open premium tab
        except Exception:
            pass                                # a slow/prematch market is tolerated; the auth check below is the real gate
        # AUTH GATE: _setup_page swallows failures; a visible login/password form means we are NOT
        # authenticated and any placement would be unauthenticated. Fail construction rather than
        # hand the money path a logged-out session (a no-markets/prematch page has no password field).
        try:
            logged_out = await self._page.evaluate(
                "() => { const p=document.querySelector('input[type=password]'); "
                "return !!(p && p.getBoundingClientRect().width>0); }")
        except Exception:
            logged_out = False
        if logged_out:
            raise RuntimeError("SkyExch session not authenticated after setup (login form present)")
        # make sure the sportsbook tab + tables are up (retry the tab button, expand)
        for _ in range(4):
            await self._page.evaluate(
                "()=>{const b=document.getElementById('showSportsBookBtn')||"
                "document.getElementById('showGeniusSportsBtn'); if(b)b.click();}")
            await self._page.wait_for_timeout(2500)
            if await self._page.evaluate(
                    "()=>document.querySelectorAll('table[id^=\"sportsBookMarket_\"]').length"):
                break
        await self._page.evaluate(
            "()=>{const w=document.getElementById('sportsBookWrap'); if(w) for(const t of "
            "w.querySelectorAll('table[id^=\"sportsBookMarket_\"]')){ if(t.rows.length>2)continue; "
            "const a=t.querySelector('#marketName,a.to-expand'); if(a)try{a.click()}catch(e){} }}")

    async def _discover_market_id(self, sc) -> str | None:
        """Read the 1.xxx match-odds marketId straight off the cricket event page (keyed on the eid,
        so no keyword ambiguity). The exchange DOM carries it as a `marketid="1.xxxxxxxxx"` attribute.
        Returns None if the page didn't render it (caller then falls back to name discovery)."""
        try:
            await self._page.goto(f"{_BASE}/exchange/member/cricket?eventId={self.eid}&eventType=4",
                                  timeout=40_000, wait_until="domcontentloaded")
            await self._page.wait_for_timeout(3000)
            mid = await self._page.evaluate(
                r"""() => { for (const el of document.querySelectorAll('[marketid]')) {
                        const v = el.getAttribute('marketid') || '';
                        if (/^1\.\d{6,}$/.test(v)) return v; } return null; }""")
            return mid
        except Exception:
            return None

    def _run(self, coro, timeout=20):
        """Submit a coroutine to the page's loop and block for the result (sync facade). On a
        timeout/error, CANCEL the future so the coroutine doesn't keep running on the background loop
        — a leaked in-flight placement POST could interleave with the next call."""
        fut = asyncio.run_coroutine_threadsafe(coro, self._loop)
        try:
            return fut.result(timeout=timeout)
        except Exception:
            fut.cancel()
            raise

    # ── the three things the engine needs, all sync ──────────────────────────
    def resolve_premium(self, line: float, side: str) -> dict | None:
        """{sb_event_id, market_id, selection_id, odds} for a premium leg, from the live DOM."""
        return self._run(resolve.resolve_sportsbook_selection(self._page, self.eid, line, side))

    def post(self, url: str, data: str):
        """POST a placement through the page's authenticated request context. Returns a small object
        exposing .json() (the same shape the placer's _send expects).

        HEADERS MATTER: Sky's bet endpoints silently reject a non-XHR request with an EMPTY 200 (a
        bot/CSRF guard). The captured working browser request sends X-Requested-With: XMLHttpRequest
        plus Origin/Referer for the exchange host — page.request does NOT add these automatically, so
        without them every bet came back {'_text':'', '_status':200} = not placed. (Diagnosed 2026-07-12.)"""
        origin = "https://bxawscf.skyexchange.club"
        # Sky's bet endpoint returns "…fancyBet is not supported" unless the request looks like it came
        # from the MARKET page — prefer the resolved fullMarket URL as Referer, not whatever page the
        # session happens to be showing (it can drift to the member index, which the endpoint rejects).
        page_url = (self._page.url or "") if self._page else ""
        referer = self.url if (self.url and "fullMarket" in self.url) else (page_url or origin)
        async def _do():
            resp = await self._page.request.post(
                url, data=data,
                headers={"Content-Type": "application/x-www-form-urlencoded; charset=UTF-8",
                         "X-Requested-With": "XMLHttpRequest",
                         "Origin": origin, "Referer": referer})
            try:
                body = await resp.json()
            except Exception:
                body = {"_text": (await resp.text())[:300], "_status": resp.status}
            return body
        # 30s, not the default 20s: a premium sportsBookBet POST BLOCKS ~9s server-side (measured),
        # and can run longer under load — the timeout must clear it with margin.
        body = self._run(_do(), timeout=30)
        return _Resp(body)

    # Terminal vs pending statuses of a Sky fancy temp txn, MEASURED live 2026-07-12: a bet sits in
    # `WAITING` (the matching queue) for ~5s, then flips to `SUCCESS` (or a reject). Treating WAITING/
    # PENDING as terminal (the old bug) falsely reported a bet done while still queued; polling only
    # ~2.4s (the old bug) timed out BEFORE the ~5s queue resolved. Both fixed here.
    _PENDING = {"", "0", "PENDING", "WAITING"}
    _TERMINAL = {"SUCCESS", "MATCHED", "ACCEPTED", "FAIL", "FAILED", "REJECTED", "CANCELLED", "VOID"}

    def confirm(self, temp_id: str, timeout_s: float = 12.0) -> dict:
        """Poll queryFancyBetTempTxn until the temp bet leaves the WAITING queue (SUCCESS/reject).
        The only way to KNOW a bet was accepted vs merely submitted. Sky's queue is ~5s, so this
        polls up to ~12s."""
        async def _do():
            deadline = timeout_s * 1000
            waited = 0.0
            while waited < deadline:
                resp = await self._page.request.post(
                    f"{_BASE}/exchange/member/playerService/queryFancyBetTempTxn",
                    data=urllib.parse.urlencode({"tempId": temp_id, "isOverTime": "false"}),
                    headers={"Content-Type": "application/x-www-form-urlencoded"})
                try:
                    b = await resp.json()
                except Exception:
                    b = {}
                st = str(b.get("status") or b.get("txnStatus") or "").upper()
                if st and st not in self._PENDING:
                    return b
                await self._page.wait_for_timeout(300)
                waited += 300
            return {"status": "TIMEOUT"}
        return self._run(_do(), timeout=timeout_s + 4)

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


class _Resp:
    def __init__(self, body):
        self._b = body
    def json(self):
        return self._b
