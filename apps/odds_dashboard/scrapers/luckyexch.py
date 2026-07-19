"""
LuckyExch scraper — www.luckyexch.io
=====================================
Angular SPA, NO login required.

Match discovery:
  Navigate to /sport/4 (cricket listing) → find the match link by name →
  click through to the event page.  The event ID changes every match so we
  never hard-code it; the URL passed in is used as a fast-path hint only.

DOM structure (confirmed by live inspection):
  Fancy rows : market.list-item  (Angular component)
    Name     : span.runner-name.ng-star-inserted
    Container: div.market-odds__container.line-market
      Back/YES: div.back.bet-button:not(.disabled)  → .price × 2 = [line, rate]
      Lay/NO  : div.bet-button.lay:not(.disabled)   → .price × 2 = [line, rate]
  Prices have commas for large numbers (e.g. "3,300") — strip before parsing.
  During live ball delivery, buttons get .disabled → skip those markets.
"""

from __future__ import annotations

import re
from pathlib import Path

from loguru import logger
from playwright.async_api import Page

from models import MarketOdds, RunnerOdds, SiteSnapshot
from .base import BaseScraper

# ── JS: find match event links on a listing page ──────────────────────────────
_MATCH_LINKS_JS = """
(keywords) => {
    const kw = keywords.map(k => k.toLowerCase());
    const results = [];
    for (const a of document.querySelectorAll('a[href*="/sport/4/e/"]')) {
        const txt = (a.textContent || '').trim().toLowerCase().replace(/\\s+/g, ' ');
        const href = a.href;
        if (!href || results.some(r => r.href === href)) continue;
        const score = kw.filter(k => txt.includes(k)).length;
        if (score > 0) results.push({ text: a.textContent.trim().slice(0, 80), href, score });
    }
    results.sort((a, b) => b.score - a.score);
    return results.slice(0, 10);
}
"""

# ── JS extractor — LuckyExch Angular DOM ─────────────────────────────────────
_EXTRACT_JS = r"""
() => {
    const result = { runners: [] };
    const cleanNum = s => parseFloat(String(s).replace(/,/g, ''));

    // Container-agnostic. LuckyExch periodically reshuffles its market wrappers (it moved
    // fancy markets out of `market.list-item > .line-market` into `.market-group`/
    // `.market-wrapper`), which stranded the old container selector on a single row. The
    // per-runner leaf classes (span.runner-name, .bet-button, .price) are stable, so we
    // anchor on span.runner-name and find its OWN row instead of a named container.
    const names = document.querySelectorAll('span.runner-name');
    const seenRows = new Set();

    for (const nameEl of names) {
        const name = (nameEl.textContent || '').trim();
        if (!name || name.length > 150) continue;

        // Ascend to the nearest ancestor that holds bet-buttons AND exactly ONE runner-name.
        // Requiring a single runner-name guarantees the buttons belong to THIS runner — so a
        // reshuffled DOM can never mis-pair a name with a neighbour's odds (which would
        // fabricate a false arb). Rows we can't disambiguate are skipped, not guessed.
        let row = nameEl.parentElement, hops = 0, found = null;
        while (row && hops < 7) {
            if (row.querySelector('.bet-button')) { found = row; break; }
            row = row.parentElement; hops++;
        }
        if (!found) continue;
        if (found.querySelectorAll('span.runner-name').length !== 1) continue;  // ambiguous -> skip
        if (seenRows.has(found)) continue;
        seenRows.add(found);

        // Suspended (mid-ball) markets grey their buttons out -> no active buttons -> skip.
        const activeBack = found.querySelector('div.back.bet-button:not(.disabled), .back.bet-button:not(.disabled)');
        const activeLay  = found.querySelector('div.bet-button.lay:not(.disabled), div.lay.bet-button:not(.disabled), .lay.bet-button:not(.disabled)');
        if (!activeBack && !activeLay) continue;

        const backPrices = activeBack ? [...activeBack.querySelectorAll('.price')].map(p => p.textContent.trim()) : [];
        const layPrices  = activeLay  ? [...activeLay.querySelectorAll('.price')].map(p => p.textContent.trim())  : [];

        const yesLine = backPrices[0] !== undefined ? cleanNum(backPrices[0]) : null;
        const yesRate = backPrices[1] !== undefined ? cleanNum(backPrices[1]) : 100;
        const noLine  = layPrices[0]  !== undefined ? cleanNum(layPrices[0])  : null;
        const noRate  = layPrices[1]  !== undefined ? cleanNum(layPrices[1])  : 100;

        const hasY = yesLine !== null && !isNaN(yesLine) && yesLine >= 0;
        const hasN = noLine  !== null && !isNaN(noLine)  && noLine  >= 0;
        if (!hasY && !hasN) continue;

        // Encode rates in name (same convention as SkyExch/TomExch)
        const ry = (!isNaN(yesRate) ? yesRate : 100);
        const rn = (!isNaN(noRate)  ? noRate  : 100);
        let displayName = name;
        if (ry !== 100 || rn !== 100) {
            displayName = name + ' [y:' + ry + '/n:' + rn + ']';
        }

        result.runners.push({
            name:    displayName,
            back:    hasY ? yesLine : null,   // YES = back
            lay:     hasN ? noLine  : null,   // NO  = lay
            rateYes: ry,
            rateNo:  rn,
        });
    }

    return result;
}
"""

_MARKETS_READY_JS = r"""
() => {
    // Container-agnostic (see _EXTRACT_JS): ready once any active back/lay button anywhere
    // shows a numeric price. Keyed off stable leaf classes, not the reshuffled containers.
    const btns = document.querySelectorAll(
        'div.back.bet-button:not(.disabled), div.bet-button.lay:not(.disabled), div.lay.bet-button:not(.disabled)'
    );
    for (const btn of btns) {
        const price = btn.querySelector('.price');
        if (price && /^[\d,]+$/.test(price.textContent.trim())) return true;
    }
    return false;
}
"""


class LuckyExchScraper(BaseScraper):
    site_name    = "LuckyExch"
    session_path = Path("sessions/luckyexch.json")   # unused (no login)
    selectors    = {}

    BASE        = "https://www.luckyexch.io"
    CRICKET_URL = "https://www.luckyexch.io/sport/4"

    async def _build_context(self, browser):
        """No login — public site."""
        ctx = await browser.new_context(viewport={"width": 1366, "height": 768})
        return ctx

    # ── Match discovery ───────────────────────────────────────────────────────

    async def _find_match_url(self, page: Page, match_name: str) -> str | None:
        """
        Navigate to the cricket listing page(s) and return the event URL
        that best matches match_name.  Returns None if not found.
        """
        keywords = [k for k in re.split(r"[\s/v]+", match_name.lower()) if len(k) >= 4]
        logger.info(f"[{self.site_name}] Searching listing for {match_name!r} | kw={keywords}")

        for listing_url in [self.CRICKET_URL, self.BASE]:
            try:
                await page.goto(listing_url, timeout=25_000, wait_until="domcontentloaded")
                await page.wait_for_timeout(3000)
            except Exception as exc:
                logger.warning(f"[{self.site_name}] Listing load failed ({listing_url}): {exc}")
                continue

            links = await page.evaluate(_MATCH_LINKS_JS, keywords)
            if links:
                chosen = links[0]
                logger.info(
                    f"[{self.site_name}] Match found: {chosen['text']!r} "
                    f"(score={chosen['score']}) → {chosen['href']}"
                )
                return chosen["href"]
            logger.info(f"[{self.site_name}] No match on {listing_url} — trying next")

        logger.warning(f"[{self.site_name}] Match {match_name!r} not found on LuckyExch listing")
        return None

    # ── Persistent-mode helpers ───────────────────────────────────────────────

    async def _navigate_to_match(self, page: Page, url: str, match_name: str) -> None:
        """Navigate existing session to a new match (no browser restart)."""
        await self._setup_page(page, url, match_name)

    async def _setup_page(self, page: Page, url: str, match_name: str) -> None:
        """
        Navigate to the match market page.

        Strategy:
          1. If a valid direct URL is provided (contains /sport/4/e/), try it first.
          2. If the direct URL fails to load markets, fall back to home-page discovery.
          3. If no URL provided, go straight to discovery.

        This ensures future matches work even when the event ID is unknown.
        """
        target_url = url if (url and "/sport/4/e/" in url) else None

        if target_url:
            logger.info(f"[{self.site_name}] Trying direct URL: {target_url}")
            try:
                await page.goto(target_url, timeout=40_000, wait_until="domcontentloaded")
                await page.wait_for_timeout(4000)
                logger.info(f"[{self.site_name}] Actual URL: {page.url}")
            except Exception as exc:
                logger.warning(f"[{self.site_name}] Direct URL failed: {exc} — falling back to discovery")
                target_url = None

        if not target_url:
            # Discover from listing page
            discovered = await self._find_match_url(page, match_name)
            if not discovered:
                raise ValueError(
                    f"[{self.site_name}] Match {match_name!r} not found on LuckyExch"
                )
            target_url = discovered
            logger.info(f"[{self.site_name}] Navigating to discovered URL: {target_url}")
            await page.goto(target_url, timeout=40_000, wait_until="domcontentloaded")
            await page.wait_for_timeout(4000)
            logger.info(f"[{self.site_name}] Actual URL: {page.url}")

        # Wait for Angular markets to render
        try:
            await page.wait_for_function(_MARKETS_READY_JS, timeout=30_000)
        except Exception:
            # If the direct URL loaded an empty/wrong page, retry with discovery
            if url and target_url == url:
                logger.info(f"[{self.site_name}] No markets on direct URL — retrying with discovery")
                discovered = await self._find_match_url(page, match_name)
                if discovered and discovered != url:
                    await page.goto(discovered, timeout=40_000, wait_until="domcontentloaded")
                    await page.wait_for_timeout(4000)
                    try:
                        await page.wait_for_function(_MARKETS_READY_JS, timeout=20_000)
                        logger.info(f"[{self.site_name}] Page ready after discovery fallback")
                        return
                    except Exception:
                        pass

            body_len = await page.evaluate("() => document.body?.innerText?.length || 0")
            if body_len > 200:
                logger.info(f"[{self.site_name}] No markets yet (prematch?) — will extract when live")
            else:
                await page.screenshot(path=f"debug_{self.site_name}_match.png")
                raise ValueError(
                    f"[{self.site_name}] No active markets after 30s at {page.url}."
                )
        await page.wait_for_timeout(1000)
        logger.info(f"[{self.site_name}] Page ready for extraction")

    async def _extract_from_page(self, page: Page, match_name: str) -> SiteSnapshot:
        """Re-run JS extractor on the already-loaded live page (no navigation)."""
        result  = await page.evaluate(_EXTRACT_JS)
        runners = result.get("runners", [])

        markets: list[MarketOdds] = []
        if runners:
            markets.append(MarketOdds(
                market_name="Normal",
                runners=[RunnerOdds(name=r["name"], back=r["back"], lay=r["lay"],
                                    back_size=r.get("back_size"), lay_size=r.get("lay_size"))
                         for r in runners],
            ))

        if len(runners) < 5:
            # DIAGNOSTIC (few/no runners): probe which selectors still match + sample the
            # actual market-row classes, so we can see how the SPA's DOM changed.
            try:
                dbg = await page.evaluate("""() => ({
                    url: location.href,
                    market_any: document.querySelectorAll('market').length,
                    list_items: document.querySelectorAll('market.list-item').length,
                    line_market: document.querySelectorAll('.line-market').length,
                    runner_name_span: document.querySelectorAll('span.runner-name').length,
                    runner_name_any: document.querySelectorAll('.runner-name').length,
                    bet_button: document.querySelectorAll('.bet-button').length,
                    back_btn: document.querySelectorAll('div.back.bet-button').length,
                    sample: [...document.querySelectorAll('market, [class*=\"market-\"], [class*=\"runner\"]')]
                              .slice(0, 6).map(e => e.tagName.toLowerCase() + '.' + (e.className||'').toString().slice(0,60)),
                    rows: [...document.querySelectorAll('span.runner-name')].slice(0,14).map(n => {
                        let r = n.parentElement, hops = 0;
                        while (r && hops < 8) { if (r.querySelector('.bet-button')) break; r = r.parentElement; hops++; }
                        const anyBtn  = r ? r.querySelector('.bet-button') : null;
                        const actBack = r ? r.querySelector('div.back.bet-button:not(.disabled), .back.bet-button:not(.disabled)') : null;
                        const actLay  = r ? r.querySelector('div.bet-button.lay:not(.disabled), .lay.bet-button:not(.disabled)') : null;
                        return { nm: (n.textContent||'').trim().slice(0,20), hops,
                                 cls: r ? (r.tagName.toLowerCase()+'.'+(r.className||'').toString().slice(0,40)) : null,
                                 names: r ? r.querySelectorAll('span.runner-name').length : -1,
                                 nbtn: r ? r.querySelectorAll('.bet-button').length : -1,
                                 actB: !!actBack, actL: !!actLay,
                                 bp: actBack ? [...actBack.querySelectorAll('.price')].map(p=>p.textContent.trim()) : [],
                                 lp: actLay ? [...actLay.querySelectorAll('.price')].map(p=>p.textContent.trim()) : [] };
                    })
                })""")
                logger.warning(f"[{self.site_name}] low-market DIAG: {dbg}")
            except Exception as _e:
                logger.warning(f"[{self.site_name}] low-market DIAG failed: {_e}")

        logger.info(
            f"[{self.site_name}] Extracted {len(markets)} markets: "
            + ", ".join(f"{m.market_name}({len(m.runners)}r)" for m in markets)
        )
        return SiteSnapshot(site=self.site_name, match_name=match_name, markets=markets)

    # ── Standard one-shot scrape (used by compare_runs.py) ───────────────────

    async def _scrape_page(self, page: Page, url: str, match_name: str) -> SiteSnapshot:
        """Navigate to match page (no login needed) and extract fancy markets."""
        await self._setup_page(page, url, match_name)
        result = await self._extract_from_page(page, match_name)
        if not result.markets:
            raise ValueError(
                f"[{self.site_name}] JS extractor returned 0 runners — "
                "DOM structure may have changed."
            )
        return result
