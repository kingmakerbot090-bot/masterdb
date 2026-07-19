"""Page-driven placement — for books whose bet API can't be safely replayed (Peach encrypts its
payload; Tom's isn't a simple POST). Instead of forging the request, we drive the REAL bet in the
authenticated browser page: find the selection, type the stake, click Place Bet. The site's own code
builds and (for Peach) encrypts the request, so nothing is reverse-engineered.

SAFETY MODEL (mirrors the Sky placer): a dry-run walks the whole flow and FILLS the slip but stops
BEFORE the final Place Bet — it screenshots the filled slip for eyeballing and submits nothing. Only
a LIVE run (armed) clicks Place. A book stays ready=False until a guarded fill-don't-submit has been
validated live, so an armed engine can't click a not-yet-calibrated Place button.

The per-site DOM (how to reach a market, locate a selection by side+line, find the stake box and the
Place button, read the confirmation) is CALIBRATED against a live open market — those are the four
hooks each subclass fills. Until then they raise, and the placer refuses.

Stakes are in each book's POINTS (points.points_for_inr); the engine passes INR.
"""
from __future__ import annotations

from dataclasses import asdict

from .placer import Placer, PlaceIntent, PlaceResult
from .points import points_for_inr


class PageUiPlacer(Placer):
    """Base for a book placed by driving its authenticated page. `page_provider()` returns a live
    Playwright page for this book (Peach: a new tab in the CDP Chrome, NOT the keep-alive tab; Tom:
    the logged-in tomexch page). `runner(coro)` runs a coroutine on that page's loop and blocks —
    the same sync-facade pattern SkyExchLiveSession uses, so the sync engine can call place()."""

    ready = False                       # flip True only after a guarded live fill-don't-submit passes

    def __init__(self, dry_run: bool = True, page_provider=None, runner=None, screenshot_dir=None):
        super().__init__(dry_run=dry_run)
        self._page_provider = page_provider
        self._runner = runner
        self._shot_dir = screenshot_dir

    # ── per-site hooks, calibrated against a live open market ─────────────────
    async def _goto_market(self, page, intent: PlaceIntent) -> bool:
        raise NotImplementedError("calibrate _goto_market on a live market")

    async def _select(self, page, intent: PlaceIntent) -> bool:
        """Click the selection matching intent.side + intent.line so the bet slip opens."""
        raise NotImplementedError("calibrate _select on a live market")

    async def _enter_stake(self, page, stake_points: float) -> bool:
        """Type the stake (in this book's POINTS) into the slip's stake box."""
        raise NotImplementedError("calibrate _enter_stake on a live market")

    async def _submit(self, page) -> dict:
        """Click Place Bet and read the confirmation. LIVE only."""
        raise NotImplementedError("calibrate _submit on a live market")

    # ── the flow, shared ─────────────────────────────────────────────────────
    async def _flow(self, intent: PlaceIntent, stake_points: float, do_submit: bool) -> PlaceResult:
        page = self._page_provider()
        if page is None:
            return PlaceResult(False, False, f"{self.book}: no authenticated page available")
        if not await self._goto_market(page, intent):
            return PlaceResult(False, False, f"{self.book}: could not reach the market")
        if not await self._select(page, intent):
            return PlaceResult(False, False, f"{self.book}: selection {intent.side} {intent.line:g} not found")
        if not await self._enter_stake(page, stake_points):
            return PlaceResult(False, False, f"{self.book}: could not enter stake")
        shot = None
        if self._shot_dir:
            try:
                shot = f"{self._shot_dir}/{self.book}_slip_{intent.side}_{intent.line:g}.png"
                await page.screenshot(path=shot)
            except Exception:
                shot = None
        if not do_submit:
            # dry-run / guarded: slip is FILLED, nothing submitted
            return PlaceResult(True, False,
                               f"DRY-RUN {self.book}: filled {intent.side} {intent.line:g} "
                               f"stake={stake_points:g} pts (₹{intent.stake:.2f}) — NOT submitted",
                               raw={"intent": asdict(intent), "stake_points": stake_points,
                                    "screenshot": shot, "submitted": False})
        result = await self._submit(page)
        ok = bool(result.get("ok"))
        return PlaceResult(ok=ok, placed=ok, matched=result.get("matched"),
                           reason=("accepted" if ok else f"rejected: {result}"),
                           raw={"intent": asdict(intent), "stake_points": stake_points,
                                "screenshot": shot, "result": result})

    def place(self, intent: PlaceIntent) -> PlaceResult:
        stake_points = points_for_inr(intent.book, intent.stake)
        if stake_points is None:
            return PlaceResult(False, False, f"unknown points scale for {intent.book!r}")
        if self._runner is None or self._page_provider is None:
            # no live page wired (e.g. plain dry-run in the engine): just describe
            return PlaceResult(True, False,
                               f"DRY-RUN {self.book}: {intent.side} {intent.market_type} "
                               f"line={intent.line:g} stake=₹{intent.stake:.2f} "
                               f"({stake_points:g} pts) — page-driven, not wired here",
                               raw={"intent": asdict(intent), "stake_points": stake_points})
        do_submit = (not self.dry_run) and self.ready
        return self._runner(self._flow(intent, stake_points, do_submit))

    def hedge_exit(self, intent: PlaceIntent) -> PlaceResult:
        return self.place(intent)


class PeachUiPlacer(PageUiPlacer):
    """Peach placement, calibrated live 2026-07-12 (validated with a real matched Rs.25 bet on
    'Y Bhatia run 2'). The page is the authenticated CDP Chrome (:9222) on the match's game-details.
    Session markets render as rows with a `.market-odd-box.lay` (No) and `.market-odd-box.back` (Yes)
    price cell; clicking one opens the slip (`.place-bet-container`): odds prefilled in the text
    input, stake goes in the `input[type=number]`, `button` 'Submit' places it. Confirmation is a new
    row in the My-Bet/Matched list — Peach matches INSTANTLY (bookmaker book, no exchange queue).

    NOTE: markets are matched by tokens shared with intent.event + the line; calibrate the mapping as
    more arb events are seen."""
    book = "Peach"
    ready = True                # validated live 2026-07-12 (real matched bets via this exact code)

    async def _goto_market(self, page, intent) -> bool:
        return "game-details" in (page.url or "")   # provider positions the page on the match

    async def _select(self, page, intent) -> bool:
        # reset any open slip, then click the target session row's back(Yes)/lay(No) price cell.
        # CRITICAL: the row's LINE must actually match intent.line — the price cell shows 'line\nrate'
        # (e.g. '165\n90'), so we verify its number is within 1.0 of intent.line. Name tokens EXCLUDE
        # pure numbers so a line like '3.5' can't substring-collide with a '13.5' row.
        await page.evaluate(r"""() => { for(const b of document.querySelectorAll('button')){ if(/reset/i.test(b.innerText||'')){try{b.click()}catch(e){}} } }""")
        await page.wait_for_timeout(300)
        side = "back" if intent.side in ("yes", "back", "over") else "lay"
        toks = [t for t in (intent.event or "").lower().split()
                if len(t) >= 3 and not t.replace(".", "", 1).isdigit()]
        if not toks:
            # No discriminating market-name words -> name matching would be disabled and selection
            # would fall to the line-near check alone, which could click the WRONG market's row.
            # Refuse rather than risk a real bet on the wrong market.
            return False
        ok = await page.evaluate(r"""(a) => {
          const near=(x,l)=>Math.abs(parseFloat(x)-l)<=0.5001;  // exact integer/half line only — a
          // full-run drift is a DIFFERENT bet and would erode the arb edge (was 1.0, too loose)
          for(const row of document.querySelectorAll('*')){
            const t=(row.innerText||''); if(t.length>140) continue;
            const lt=t.toLowerCase();
            if(!a.toks.every(k=>lt.includes(k))) continue;
            const cell=row.querySelector('.market-odd-box.'+a.side); if(!cell) continue;
            const cm=(cell.innerText||'').trim().match(/(\d+(?:\.\d+)?)/);  // 'line\nrate' -> line
            if(!cm || !near(cm[1], a.line)) continue;    // the cell's LINE must match intent.line
            cell.click(); return true;
          }
          return false;
        }""", {"toks": toks, "side": side, "line": float(intent.line)})
        await page.wait_for_timeout(1000)
        return bool(ok)

    async def _enter_stake(self, page, stake_points) -> bool:
        return bool(await page.evaluate(r"""(stake) => {
          const box=[...document.querySelectorAll('.place-bet-container input, .sidebar-box input')].find(i=>i.type==='number');
          if(!box) return false;
          const set=Object.getOwnPropertyDescriptor(window.HTMLInputElement.prototype,'value').set;
          set.call(box, String(stake)); box.dispatchEvent(new Event('input',{bubbles:true}));
          box.dispatchEvent(new Event('change',{bubbles:true})); return box.value===String(stake);
        }""", stake_points))

    # Count the DATA rows in the "My Bet / Matched Bet" panel (a new one = our bet matched). Counting
    # <tr> rows is robust; the old number-regex under-counted and missed a bet that had actually
    # placed (validated live 2026-07-12: the bet was on the book, detection just didn't see it).
    _MYBET_ROWS_JS = r"""() => {
        const s=[...document.querySelectorAll('*')].find(e=>/my bet/i.test(e.innerText||'')&&e.innerText.length<900);
        if(!s) return 0;
        return [...s.querySelectorAll('tr')].filter(r=>{const t=(r.innerText||'').trim();
            return t && !/matched bet/i.test(t) && !/^\s*odds/i.test(t);}).length;
    }"""

    async def _submit(self, page) -> dict:
        n0 = await page.evaluate(self._MYBET_ROWS_JS)
        await page.evaluate(r"""() => { for(const b of document.querySelectorAll('button')){ if(/^\s*submit\s*$/i.test(b.innerText||'')){b.click(); return;} } }""")
        for _ in range(45):                      # poll the My-Bet list for a NEW matched row (~9s)
            await page.wait_for_timeout(200)
            if await page.evaluate(self._MYBET_ROWS_JS) > n0:
                return {"ok": True, "matched": True}
        return {"ok": False, "matched": False, "note": "no new My-Bet row within ~9s"}


class TomUiPlacer(PageUiPlacer):
    book = "TomExch"
    # Placement page: the logged-in tomexch.com tab (tesbot01). Selectors TBD via live recon.


# Register the Peach UI placer so book_ready()/make_placer() know it (import-time, no cycle — ui_placer
# imports placer, never the reverse). TomExch is NOT registered here: Tom placement is a clean HTTP API
# (TomExchPlacer in placer.py), not UI automation, so TomUiPlacer stays a fallback only.
from . import placer as _placer                     # noqa: E402
_placer._REGISTRY["Peach"] = PeachUiPlacer
