"""SkyCdpSession — sync facade over a KEEP-ALIVE Sky Chrome on CDP :9223, mirroring PeachLiveSession.

Sky's exposure/bet server only accepts a bet from a LIVE, registered SPA session — a cold
"load cookies + POST" is rejected ("can't find this user on exposure server"). So we keep a real
Chrome alive (the logged-in state/sky_profile, Cloudflare-cleared) and place via an IN-PAGE fetch from
it, exactly the way the Peach keep-alive tab works. Spawns the Chrome if it isn't already serving CDP;
NEVER closes it on cleanup (detach only) so its session + CF clearance persist.

Drop-in for the SkyExchPlacer's session interface: exposes .post(url, data) and .confirm(temp_id).
Call .ensure_market(eid) before placing so the SPA has the match open (registers the exposure session).
"""
from __future__ import annotations

import asyncio
import socket
import subprocess
import threading

try:
    from cricketlib.paths import STATE
except Exception:                                  # pragma: no cover
    from pathlib import Path
    STATE = Path(__file__).resolve().parents[4] / "state"

_PORT = 9223
_CDP = f"http://127.0.0.1:{_PORT}"
_BASE = "https://bxawscf.skyexchange.club"
_PROFILE = STATE / "sky_profile"
_CONFIRM = "/exchange/member/playerService/queryFancyBetTempTxn"

_FETCH_JS = r"""async (a) => {
  const r = await fetch(a.url, {method:'POST', credentials:'include',
    headers:{'Content-Type':'application/x-www-form-urlencoded; charset=UTF-8','X-Requested-With':'XMLHttpRequest'},
    body:a.body});
  const t = await r.text();
  try { return JSON.parse(t); } catch(e) { return {_text: t.slice(0,300), _status: r.status}; }
}"""


def _port_open(p: int = _PORT) -> bool:
    try:
        with socket.create_connection(("127.0.0.1", p), timeout=1.5):
            return True
    except Exception:
        return False


def spawn_sky_cdp() -> bool:
    """Ensure a real Chrome on the logged-in sky_profile is serving CDP on :9223. Never double-spawns."""
    if _port_open():
        return True
    try:
        from scrapers.peach import find_chrome_exe
        chrome = find_chrome_exe()
    except Exception:
        chrome = None
    if not chrome:
        return False
    _PROFILE.mkdir(parents=True, exist_ok=True)
    subprocess.Popen(
        [chrome, f"--remote-debugging-port={_PORT}", f"--user-data-dir={_PROFILE.absolute()}",
         "--no-first-run", "--no-default-browser-check", "--disable-blink-features=AutomationControlled",
         "--disable-background-timer-throttling", "--disable-backgrounding-occluded-windows",
         "--disable-renderer-backgrounding", _BASE],
        creationflags=getattr(subprocess, "DETACHED_PROCESS", 0) | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0))
    for _ in range(30):
        import time as _t; _t.sleep(1)
        if _port_open():
            return True
    return False


class _Resp:
    def __init__(self, body): self._b = body
    def json(self): return self._b


class SkyCdpSession:
    # Terminal/pending statuses match SkyExchLiveSession (fancy sits ~5s in WAITING then flips).
    _PENDING = {"", "0", "PENDING", "WAITING"}

    def __init__(self):
        if not spawn_sky_cdp():
            raise RuntimeError("Sky CDP Chrome not available (spawn failed) on :9223")
        self._loop = None
        self._page = None
        self._browser = None
        self._pw = None
        self._eid = None                 # match currently open in the SPA (exposure registration)
        self._ready = threading.Event()
        self._err = None
        self._thread = threading.Thread(target=self._main, daemon=True, name="execbot-sky-cdp")
        self._thread.start()
        if not self._ready.wait(timeout=40):
            raise RuntimeError("Sky CDP session timed out attaching")
        if self._err:
            raise RuntimeError(f"Sky CDP session failed: {self._err}")

    @staticmethod
    def cdp_up() -> bool:
        return _port_open()

    def _main(self):
        self._loop = asyncio.new_event_loop()
        asyncio.set_event_loop(self._loop)
        try:
            self._loop.run_until_complete(self._open())
        except Exception as exc:
            self._err = repr(exc); self._ready.set(); return
        self._ready.set()
        self._loop.run_forever()

    async def _open(self):
        from playwright.async_api import async_playwright
        try:
            self._pw = await async_playwright().start()
            self._browser = await self._pw.chromium.connect_over_cdp(_CDP)
            if not self._browser.contexts:
                raise RuntimeError("no context on Sky CDP :9223")
            ctx = self._browser.contexts[0]
            # prefer a page already on a skyexchange member area (its SPA/exposure session is warm);
            # else fall back to the first page.
            self._page = next((p for p in ctx.pages if "skyexchange" in (p.url or "")),
                              ctx.pages[0] if ctx.pages else await ctx.new_page())
        except Exception:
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
            fut.cancel(); raise

    # ── exposure registration: load the SPA once so the session is registered ──
    def ensure_market(self, eid: str):
        # The exposure session is USER-level (established by the live SPA), and a bet targets its market
        # by marketId in the payload — so we register ONCE, not per match. Re-navigating per match would
        # add the ~30s readiness poll to every match switch. (Self-heals if a bet later 'expires'.)
        eid = str(eid)
        if self._eid is not None:
            return
        async def _nav():
            # bring the tab to the FOREGROUND first — a backgrounded tab throttles its websocket, which
            # drops the exposure-server session (the 'can't find user on exposure server' error even
            # while the page stays logged in). Foreground + fresh load reconnects it.
            try:
                await self._page.bring_to_front()
            except Exception:
                pass
            # Load the SPA ROOT (its exposure websocket registers the user session). Do NOT navigate to
            # /exchange/member/cricket — that path 404s and the error page KILLS the live SPA session
            # (the real cause of 'can't find user on exposure server'). The bet targets the market by
            # marketId in the payload, so the page only needs the SPA live, not a specific market route.
            await self._page.goto(_BASE, wait_until="domcontentloaded", timeout=30_000)
            # The SPA opens its exposure websocket ASYNCHRONOUSLY after load, so a fixed wait races it
            # (flaky 'not on exposure server'). POLL by probing the ACTUAL bet endpoint with a throwaway
            # invalid payload (marketId 1) — while the exposure session isn't ready it returns the
            # 'exposure server' error; once ready it returns a harmless validation error instead
            # (invalid market / stake). Placing nothing (the market is bogus). Poll until it flips.
            import json as _json, urllib.parse as _url
            probe_body = _url.urlencode({"fancyBets": _json.dumps([{
                "eventType": 4, "eventId": int(eid), "marketId": 1, "sideType": 1, "runs": 1,
                "odds": 100, "stake": 1, "marketType": 1}]), "isOneClickBet": "", "isAcceptAnyOdds": 1})
            for _ in range(20):                       # up to ~30s
                await self._page.wait_for_timeout(1500)
                try:
                    probe = await self._page.evaluate(_FETCH_JS,
                        {"url": _BASE + "/exchange/member/playerService/fancyBet", "body": probe_body})
                    if "exposure server" not in _json.dumps(probe):
                        return                        # exposure session ready
                except Exception:
                    pass
        try:
            self._run(_nav(), timeout=50)
            self._eid = eid
        except Exception:
            pass                          # a failed nav still lets the POST try; the session is live

    # ── SkyExchPlacer session interface ───────────────────────────────────────
    def post(self, url: str, data: str):
        async def _do():
            return await self._page.evaluate(_FETCH_JS, {"url": url, "body": data})
        return _Resp(self._run(_do(), timeout=30))

    def confirm(self, temp_id: str, timeout_s: float = 12.0) -> dict:
        """Poll queryFancyBetTempTxn (in-page) until the fancy bet leaves the WAITING queue."""
        import time as _t
        body = f"betId={temp_id}"
        deadline = _t.time() + timeout_s
        last = {}
        while _t.time() < deadline:
            async def _do():
                return await self._page.evaluate(_FETCH_JS, {"url": _BASE + _CONFIRM, "body": body})
            try:
                last = self._run(_do(), timeout=10) or {}
            except Exception:
                last = {}
            item = last.get("result") if isinstance(last, dict) else None
            st = ""
            if isinstance(item, list) and item:
                st = str(item[0].get("status") or item[0].get("txnStatus") or "").upper()
            elif isinstance(item, dict):
                st = str(item.get("status") or item.get("txnStatus") or "").upper()
            if st and st not in self._PENDING:
                return last
            _t.sleep(1.2)
        return last

    def close(self):
        # detach only — never close the keep-alive Sky Chrome
        try:
            self._loop.call_soon_threadsafe(self._loop.stop)
        except Exception:
            pass
