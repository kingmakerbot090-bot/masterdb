"""Bet-placement capture — run ONCE per book while you place a single small manual bet.

It opens (or attaches to) an AUTHENTICATED browser for the chosen book, watches the network, and
logs every request that looks like a bet placement (a POST whose URL or body mentions bet/order/
stake/place). When you place your manual bet by hand, the matching request — endpoint, method,
headers, and the exact JSON/form payload — is written to state/<book>_place_capture.json. That
payload is what fills the book's Placer so the bot places byte-for-byte what the site does, NOT a
guess. (This is the same discipline that built the Sky placer and caught the points-vs-rupees bug.)

It PLACES NOTHING itself — YOU place the small manual bet; it only records.

    cd apps/edge_dashboard                       # execbot lives here; it adds odds_dashboard itself
    python -m execbot.capture --book sky        # SkyExch  (scraper login + saved session)
    python -m execbot.capture --book tom        # TomExch  (visible browser; log in by hand)
    python -m execbot.capture --book peach       # Peach    (attaches to the running CDP Chrome)

For sky/tom place ONE premium (sportsbook) bet AND one fancy/session bet if the book has both —
their endpoints differ and an arb uses one of each. Leave it running until captured, then close.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import sys
import time
from pathlib import Path

try:
    from cricketlib.paths import STATE
except Exception:                                  # pragma: no cover
    STATE = Path(__file__).resolve().parents[4] / "state"

# A request is a candidate placement if its URL or body contains any of these.
_HINTS = ("placebet", "saveorder", "placeorder", "savebet", "betrequest", "/bet", "fancybet",
          "sportsbook", "confirmbet", "submitbet", "placefancy", "savefancy", "dabba", "order",
          "placedabba", "matchbet")


def _out(book: str) -> Path:
    return STATE / f"{book}_place_capture.json"


def _looks_like_placement(url: str, body: str) -> bool:
    u = (url or "").lower(); b = (body or "").lower()
    if not any(h in u for h in _HINTS) and not any(h in b for h in _HINTS):
        return False
    # must plausibly carry a stake/odds to be a real placement, not a query
    return any(t in b for t in ("stake", "amount", "price", "odds", "rate", "size", "bet")) or "bet" in u


def _save(captured, out, rec, label):
    captured.append(rec)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(captured, indent=2), encoding="utf-8")
    print(f"\n*** CAPTURED {label} -> {rec.get('url', '(ws)')}\n{str(rec.get('body'))[:400]}\n", flush=True)


def _attach(context, captured: list, out: Path):
    """Listen at CONTEXT level so any page's requests are seen — POSTs AND WebSocket frames (a
    Betfair-clone exchange like Tom places over a socket, which a POST-only listener misses). Cookies
    are never logged."""
    async def on_request(req):
        try:
            if req.method != "POST":
                return
            body = req.post_data or ""
            if not _looks_like_placement(req.url, body):
                return
            _save(captured, out, {"kind": "http", "at": time.strftime("%H:%M:%S"), "url": req.url,
                                  "method": req.method,
                                  "headers": {k: v for k, v in (await req.all_headers()).items()
                                              if k.lower() not in ("cookie",)},
                                  "body": body}, "HTTP placement")
        except Exception as exc:
            print("capture error:", exc, flush=True)

    def on_ws(ws):
        def on_frame(payload):
            try:
                s = payload if isinstance(payload, str) else ""
                if s and _looks_like_placement(ws.url, s):
                    _save(captured, out, {"kind": "ws", "at": time.strftime("%H:%M:%S"),
                                          "url": ws.url, "body": s[:2000]}, "WS frame")
            except Exception as exc:
                print("ws capture error:", exc, flush=True)
        ws.on("framesent", on_frame)                 # outgoing frames = what WE send (the bet)

    context.on("request", lambda r: asyncio.create_task(on_request(r)))
    context.on("page", lambda p: p.on("websocket", on_ws))
    for p in context.pages:                          # already-open pages (e.g. Peach CDP tab)
        p.on("websocket", on_ws)


async def _idle_until_closed(page):
    try:
        while True:
            await asyncio.sleep(2)
            if page.is_closed():
                break
    except (KeyboardInterrupt, Exception):
        pass


async def _run_sky(captured, out):
    sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "odds_dashboard"))
    from playwright.async_api import async_playwright
    from scrapers.skyexch import SkyExchScraper
    async with async_playwright() as pw:
        browser = await pw.chromium.launch(channel="chrome", headless=False)
        scraper = SkyExchScraper()
        ctx = await scraper._build_context(browser)      # loads sessions/skyexch.json if present
        _attach(ctx, captured, out)
        page = await ctx.new_page()
        try:
            await scraper._login(page)
        except Exception as exc:
            print("login note:", exc, "-- if the session is warm you may already be in.")
        print("=" * 68)
        print("SkyExch open + logged in. BY HAND: open a match, place ONE small premium (sportsbook)")
        print("bet and ONE small fancy/session bet. Each is captured to", out)
        print("=" * 68, flush=True)
        await _idle_until_closed(page)


async def _tom_login(page) -> bool:
    """Log into tomexch.com. Its username/password inputs are hidden until the login MODAL is
    opened, and there are two 'Login' buttons (a hidden one + the visible trigger). So: click the
    VISIBLE Login to open the modal, fill name=username/password from config.TOMEXCH_CREDS, then
    submit the form that contains the password field. Returns True on a completed submit."""
    from config import TOMEXCH_CREDS
    user = (TOMEXCH_CREDS.get("username") or "").strip()
    pwd = (TOMEXCH_CREDS.get("password") or "").strip()
    if not user or not pwd:
        return False

    async def _click_first_visible(selector) -> bool:
        loc = page.locator(selector)
        for i in range(await loc.count()):
            b = loc.nth(i)
            try:
                if await b.is_visible():
                    await b.click(timeout=4000)
                    return True
            except Exception:
                continue
        return False

    await _click_first_visible("button:has-text('Login'), a:has-text('Login')")   # open the modal
    try:
        await page.wait_for_selector("input[name='username']", state="visible", timeout=8000)
    except Exception:
        return False
    await page.fill("input[name='username']", user)
    await page.fill("input[name='password']", pwd)
    await page.wait_for_timeout(200)
    # submit the LOGIN form specifically (the one holding the password field), not the search box
    form = page.locator("form:has(input[name='password'])")
    try:
        if await form.count():
            await form.locator("button[type='submit'], button:has-text('Login')").first.click(timeout=5000)
        else:
            await page.press("input[name='password']", "Enter")
    except Exception:
        await page.press("input[name='password']", "Enter")
    await page.wait_for_timeout(3500)
    # logged in if the username field is gone / modal closed
    try:
        return not await page.locator("input[name='username']").first.is_visible()
    except Exception:
        return True


async def _run_tom(captured, out):
    # Tom's scraper reads the PUBLIC site (no saved auth session), so we open the site visible and
    # AUTO-LOG-IN with config.TOMEXCH_CREDS (reusing save_session._auto_login_tomexch — the same
    # flow that saves Tom sessions). If auto-login can't complete (e.g. a captcha), the headed
    # window lets you finish by hand. Then place ONE small bet.
    sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "odds_dashboard"))
    from playwright.async_api import async_playwright
    async with async_playwright() as pw:
        browser = await pw.chromium.launch(channel="chrome", headless=False)
        ctx = await browser.new_context(viewport={"width": 1366, "height": 768})
        _attach(ctx, captured, out)
        page = await ctx.new_page()
        await page.goto("https://www.tomexch.com/", wait_until="domcontentloaded")
        await page.wait_for_timeout(2000)
        try:
            ok = await _tom_login(page)
            print(f"TomExch auto-login: {'OK' if ok else 'could NOT complete — log in by hand'}",
                  flush=True)
        except Exception as exc:
            print(f"TomExch auto-login error ({exc!r}) — log in by hand", flush=True)
        print("=" * 68)
        print("TomExch open (logged in if auto-login worked). BY HAND: open a live match, place")
        print("ONE small bet. Captured to", out)
        print("=" * 68, flush=True)
        await _idle_until_closed(page)


async def _run_peach(captured, out):
    # Peach runs a persistent real-Chrome profile serving CDP on 9222 (Cloudflare blocks normal
    # launches). We ATTACH to that already-logged-in, WAF-cleared Chrome read-only — no new
    # navigation, so zero WAF risk — and you place the bet in that same window.
    sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "odds_dashboard"))
    from playwright.async_api import async_playwright
    from scrapers.peach import CDP_PORT, _cdp_port_open
    if not _cdp_port_open():
        print(f"Peach CDP Chrome is not up on :{CDP_PORT}. Start the stack / Peach keep-alive first "
              "(the persistent Chrome must be running and logged in), then re-run.", flush=True)
        return
    async with async_playwright() as pw:
        browser = await pw.chromium.connect_over_cdp(f"http://127.0.0.1:{CDP_PORT}")
        if not browser.contexts:
            print("No Peach browser context found on CDP.", flush=True)
            return
        ctx = browser.contexts[0]
        _attach(ctx, captured, out)
        page = ctx.pages[0] if ctx.pages else await ctx.new_page()
        print("=" * 68)
        print("Attached to the running Peach Chrome (read-only). BY HAND, in that window: open a")
        print("match and place ONE small bet. Captured to", out)
        print("Do NOT navigate to new pages unnecessarily (WAF). Just place the bet.")
        print("=" * 68, flush=True)
        await _idle_until_closed(page)


_RUNNERS = {"sky": _run_sky, "tom": _run_tom, "peach": _run_peach}


def main():
    ap = argparse.ArgumentParser(description="Capture a book's real bet-placement request.")
    ap.add_argument("--book", required=True, choices=sorted(_RUNNERS), help="which book to capture")
    args = ap.parse_args()
    out = _out(args.book)
    captured: list = []
    print(f"[capture] book={args.book}  ->  {out}", flush=True)
    asyncio.run(_RUNNERS[args.book](captured, out))
    print(f"\nDone. {len(captured)} request(s) captured -> {out}", flush=True)


if __name__ == "__main__":
    main()
