"""
TomExch scraper — www.tomexch.com
==================================
TomExch is a React SPA (NOT a SkyExchange white-label).
No login required — data is publicly accessible.

DOM structure confirmed by live inspection:
  Fancy rows : .line-market.fancy-bookmaker-market.is-fancy-market
    Name     : .runner-name-display  (inside .fancy-market-name-row)
    Prices   : .price divs (first = NO/lay line, second = YES/back line)
    Rate     : .size divs  (rate, 100 = evens)
  Match Odds : ._runner_name_1yh01_10  /  ._back_odds_1yh01_135  ._price_1yh01_82
"""

from __future__ import annotations

import re
from pathlib import Path

from loguru import logger
from playwright.async_api import Page

from config import SESSION_PATHS
from models import MarketOdds, RunnerOdds, SiteSnapshot
from .base import BaseScraper

# ── JS extractor — TomExch React DOM ─────────────────────────────────────────
_EXTRACT_JS = r"""
() => {
    const result = { markets: [] };

    // ── 1. FANCY / SESSION MARKETS ───────────────────────────────────────────
    //   .line-market.fancy-bookmaker-market.is-fancy-market  → one row per market
    //   .runner-name-display  → market name
    //   .price (first)        → NO  / lay  line
    //   .price (second)       → YES / back line
    //   .size                 → rate (100 = evens, 90 = YES fav, 110 = NO fav)
    const fancyRunners = [];

    const fancyRows = document.querySelectorAll(
        '.line-market.fancy-bookmaker-market.is-fancy-market'
    );

    for (const row of fancyRows) {
        // Skip suspended / hidden rows
        const style = window.getComputedStyle(row);
        if (style.display === 'none' || style.visibility === 'hidden') continue;
        // A suspended market usually keeps its LAST numbers in the DOM and just greys them
        // out (a class, an overlay, or an aria/disabled attribute) rather than hiding the
        // row. Reading those as live prices exports a frozen quote while the other books
        // move — the classic fake-arb window during a ball in progress.
        // Only explicitly-semantic markers here: a speculative selector (.status-label,
        // .market-status) could match every row and silently drop the whole book. Verify
        // against the live DOM before widening this.
        if (row.matches('[class*="suspend"], [class*="Suspend"], [class*="disabled"], [disabled], [aria-disabled="true"]')) continue;
        if (row.querySelector('[class*="suspend"], [class*="Suspend"]')) continue;

        // Market name
        const nameEl = row.querySelector('.runner-name-display');
        if (!nameEl) continue;
        const title = nameEl.textContent.trim();
        if (!title || title.length > 120) continue;

        // Collect all .price elements (leaf text divs)
        const priceEls = [...row.querySelectorAll('.price')];
        const sizeEls  = [...row.querySelectorAll('.size')];

        if (priceEls.length < 2) continue;

        const noLine  = parseFloat(priceEls[0].textContent.trim());   // NO / lay
        const yesLine = parseFloat(priceEls[1].textContent.trim());   // YES / back
        const noRate  = sizeEls[0] ? parseFloat(sizeEls[0].textContent.trim()) : null;
        const yesRate = sizeEls[1] ? parseFloat(sizeEls[1].textContent.trim()) : null;

        const hasY = !isNaN(yesLine) && yesLine >= 0;
        const hasN = !isNaN(noLine)  && noLine  >= 0;
        if (!hasY && !hasN) continue;

        // Append rate to name when non-trivial
        let displayName = title;
        const ry = (yesRate !== null && !isNaN(yesRate)) ? yesRate : null;
        const rn = (noRate  !== null && !isNaN(noRate))  ? noRate  : null;
        if ((ry !== null && ry !== 100) || (rn !== null && rn !== 100)) {
            displayName = title + ' [y:' + (ry ?? '?') + '/n:' + (rn ?? '?') + ']';
        }

        fancyRunners.push({
            name: displayName,
            back: hasY ? yesLine : null,   // YES = back
            lay:  hasN ? noLine  : null,   // NO  = lay
            rateYes: ry,
            rateNo:  rn,
        });
    }

    if (fancyRunners.length > 0) {
        result.markets.push({ market_name: 'Normal', runners: fancyRunners });
    }

    // ── 2. MATCH ODDS (exchange market) ─────────────────────────────────────
    //   ._runner_name_1yh01_10  → runner name
    //   ._back_odds_1yh01_135 ._price_1yh01_82  → best back price (first)
    //   ._lay_odds_1yh01_141  ._price_1yh01_82  → best lay  price (first)
    //
    //   Class names are hashed (1yh01) — match on partial suffix to be resilient.
    const runnerNameEls = document.querySelectorAll('[class*="_runner_name_"]');
    if (runnerNameEls.length >= 2) {
        const runners = [];
        for (const nameEl of runnerNameEls) {
            const row = nameEl.closest('[class*="_runner_"]') ||
                        nameEl.closest('div[class*="runner"]');
            if (!row) continue;
            const name = nameEl.textContent.trim();
            if (!name || name.length < 2 || name.length > 80) continue;
            if (/draw|tied/i.test(name)) continue;

            // Best back price = first ._price inside ._back_odds
            const backBox = row.querySelector('[class*="_back_odds_"]');
            const layBox  = row.querySelector('[class*="_lay_odds_"]');
            const backPriceEl = backBox ? backBox.querySelector('[class*="_price_"]') : null;
            const layPriceEl  = layBox  ? layBox.querySelector('[class*="_price_"]')  : null;

            const back = backPriceEl ? parseFloat(backPriceEl.textContent.trim()) : null;
            const lay  = layPriceEl  ? parseFloat(layPriceEl.textContent.trim())  : null;
            const hasB = back !== null && !isNaN(back) && back > 0;
            const hasL = lay  !== null && !isNaN(lay)  && lay  > 0;
            if (!hasB && !hasL) continue;

            runners.push({ name, back: hasB ? back : null, lay: hasL ? lay : null });
        }
        if (runners.length > 0) {
            result.markets.push({ market_name: 'Match Odds', runners });
        }
    }

    return result;
}
"""


class TomExchScraper(BaseScraper):
    site_name    = "TomExch"
    session_path = SESSION_PATHS.get("TomExch", Path("sessions/tomexch.json"))
    selectors    = {}

    BASE = "https://www.tomexch.com"

    async def _build_context(self, browser):
        """Public site — usable logged-out, but load a saved session when there is one.

        This used to hard-discard the session, which made a TomExch login pointless: you could
        save one with save_session.py and the scraper would still browse as an anonymous user.
        Markets that only render for a logged-in account were therefore invisible. Loading is
        additive — with no session file the context is exactly what it was before.
        """
        kwargs: dict = {"viewport": {"width": 1366, "height": 768}}
        sp = Path(self.session_path)
        if sp.exists():
            kwargs["storage_state"] = str(sp)
            logger.info(f"[{self.site_name}] Session loaded <- {sp}")
        else:
            logger.info(f"[{self.site_name}] No session at {sp} — browsing as a public user")
        return await browser.new_context(**kwargs)

    # ── Persistent-mode helpers (used by live_compare.py) ────────────────────

    async def _navigate_to_match(self, page: Page, url: str, match_name: str) -> None:
        """Navigate existing session to a new match URL (no browser restart)."""
        await self._setup_page(page, url, match_name)

    async def _setup_page(self, page: Page, url: str, match_name: str) -> None:
        """Navigate ONCE and wait for DOM to be ready. Called once per session."""
        logger.info(f"[{self.site_name}] Navigating to: {url}")
        await page.goto(url, timeout=40_000, wait_until="domcontentloaded")
        await page.wait_for_timeout(3000)
        logger.info(f"[{self.site_name}] Actual URL: {page.url}")

        try:
            await page.wait_for_function(
                r"""() => {
                    const rows = document.querySelectorAll(
                        '.line-market.fancy-bookmaker-market.is-fancy-market'
                    );
                    if (rows.length > 0) {
                        return [...rows].some(r => {
                            const p = r.querySelector('.price');
                            return p && /^\d+$/.test(p.textContent.trim());
                        });
                    }
                    return false;
                }""",
                timeout=30_000,
            )
        except Exception:
            # No fancy markets yet — could be prematch. Accept if page loaded correctly.
            title = await page.title()
            body_len = await page.evaluate("() => document.body?.innerText?.length || 0")
            if body_len > 200:
                logger.info(f"[{self.site_name}] No markets yet (prematch?) — page loaded, will extract when live")
            else:
                await page.screenshot(path=f"debug_{self.site_name}_match.png")
                raise ValueError(
                    f"[{self.site_name}] No fancy rows with prices after 30 s at {page.url}."
                )
        await page.wait_for_timeout(1500)
        logger.info(f"[{self.site_name}] Page ready for extraction")

    async def _extract_from_page(self, page: Page, match_name: str) -> SiteSnapshot:
        """Re-run JS extractor on the already-loaded live page (no navigation)."""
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

        logger.info(
            f"[{self.site_name}] Extracted {len(markets)} markets: "
            + ", ".join(f"{m.market_name}({len(m.runners)}r)" for m in markets)
        )
        return SiteSnapshot(site=self.site_name, match_name=match_name, markets=markets)

    # ── Standard one-shot scrape (used by compare_runs.py) ───────────────────

    async def _scrape_page(self, page: Page, url: str, match_name: str) -> SiteSnapshot:
        """Navigate directly to match page (no login) then extract markets."""
        await self._setup_page(page, url, match_name)
        result = await self._extract_from_page(page, match_name)
        if not result.markets:
            raise ValueError(
                f"[{self.site_name}] JS extractor returned 0 markets — "
                "DOM structure may have changed."
            )
        return result
