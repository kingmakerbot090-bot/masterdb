"""Abstract base scraper — handles Playwright lifecycle, stealth, and session."""

from __future__ import annotations

import time
from pathlib import Path
from typing import Awaitable, Callable

from loguru import logger
from playwright.async_api import Browser, BrowserContext, Page, async_playwright
from playwright_stealth import Stealth

_stealth = Stealth()

from config import HEADLESS, MANUAL_LOGIN_TIMEOUT_S, TIMEOUT_MS
from models import SiteSnapshot

_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/124.0.0.0 Safari/537.36"
)


class BaseScraper:
    """
    Subclass this for each exchange site.

    Class-level attributes to set:
        site_name   : str            — display name used in logs & DB
        session_path: Path           — path to the storage_state JSON
        selectors   : dict[str, str] — CSS selectors (used by default _scrape_page)
    """

    site_name:    str
    session_path: Path
    selectors:    dict[str, str]

    # ── Public entry point ────────────────────────────────────────────────────

    async def scrape(self, url: str, match_name: str) -> SiteSnapshot:
        """Launch browser, scrape `url`, return structured snapshot."""
        async with async_playwright() as pw:
            browser = await pw.chromium.launch(channel="chrome", headless=HEADLESS, args=["--disable-blink-features=AutomationControlled"])
            ctx     = await self._build_context(browser)
            page    = await ctx.new_page()
            await _stealth.apply_stealth_async(page)
            try:
                return await self._scrape_page(page, url, match_name)
            except Exception as exc:
                logger.error(f"[{self.site_name}] Scrape failed: {exc}")
                return self._error_result(match_name, str(exc))
            finally:
                await browser.close()

    # ── Browser context ───────────────────────────────────────────────────────

    async def _build_context(self, browser: Browser) -> BrowserContext:
        kwargs: dict = {
            "viewport":   {"width": 1366, "height": 768},
            "user_agent": _UA,
        }
        sp = Path(self.session_path)
        if sp.exists():
            kwargs["storage_state"] = str(sp)
            logger.info(f"[{self.site_name}] Session loaded <- {sp}")
        else:
            logger.warning(
                f"[{self.site_name}] No session at {sp} — "
                "scraping unauthenticated (run save_session.py first)"
            )
        return await browser.new_context(**kwargs)

    # ── Manual login — wait for a human instead of typing credentials ─────────

    async def _await_manual_login(
        self,
        page: Page,
        is_logged_in: Callable[[Page], Awaitable[bool]],
        *,
        timeout_s: int | None = None,
        hint: str = "",
    ) -> bool:
        """Bring the window forward and block until a HUMAN completes the login.

        `is_logged_in` is polled every 2 s and decides when we are done — each site
        defines its own signal (SkyExch: account/balance UI; Peach: login form gone).
        Returns True the moment it goes true, False on timeout.

        This never touches the form. That is the whole point: SkyExch's captcha OCR
        misreads, Peach's reCAPTCHA cannot be automated, and a bad auto-login on
        Peach's shared profile overwrites a good hand-made session.

        The poll must survive its own errors: a page mid-navigation (the redirect that
        FOLLOWS your login) makes evaluate() throw, and treating that as a failure
        would abandon a login that is in fact succeeding. Errors mean "not yet".
        """
        limit    = MANUAL_LOGIN_TIMEOUT_S if timeout_s is None else timeout_s
        deadline = time.monotonic() + limit

        try:
            await page.bring_to_front()
        except Exception:
            pass

        # ASCII markers only: these lines are read in ops/logs and on a Windows console,
        # which renders emoji as literal ⏳-style escapes — noise in the one message
        # you need to be able to spot at a glance.
        logger.warning(
            f"[{self.site_name}] >>> MANUAL LOGIN NEEDED — log in by hand in the "
            f"{self.site_name} browser window. Waiting up to {limit}s; scraping resumes "
            f"the moment you are in." + (f" ({hint})" if hint else "")
        )

        nudge = 0
        while time.monotonic() < deadline:
            try:
                if await is_logged_in(page):
                    logger.success(f"[{self.site_name}] OK - manual login detected, resuming")
                    return True
            except Exception:
                pass                      # navigation in flight — keep waiting
            await page.wait_for_timeout(2_000)

            nudge += 2
            if nudge >= 30:               # a quiet 5-min wait looks like a hang
                nudge = 0
                left = int(deadline - time.monotonic())
                logger.info(f"[{self.site_name}] still waiting for manual login … {left}s left")

        logger.error(
            f"[{self.site_name}] FAILED - no manual login within {limit}s, skipping this site. "
            f"It will wait for you again on the next attempt."
        )
        return False

    # ── Page scraping — override in subclass ──────────────────────────────────

    async def _scrape_page(self, page: Page, url: str, match_name: str) -> SiteSnapshot:
        raise NotImplementedError(
            f"{self.__class__.__name__} must implement _scrape_page()"
        )

    # ── Persistent-mode navigation (used by live dashboard) ──────────────────

    async def _navigate_to_match(self, page: Page, url: str, match_name: str) -> None:
        """Navigate an EXISTING logged-in page to a new match URL.

        Called when the match changes in the dashboard — the browser stays alive,
        only the URL changes.  Default: goto + wait for market elements.
        Override in subclasses that need special navigation logic (e.g. SPAs).
        """
        if not url:
            raise ValueError("No URL provided for navigation")
        await page.goto(url, timeout=45_000, wait_until="domcontentloaded")
        await page.wait_for_timeout(2000)
        try:
            await page.wait_for_function(
                "() => document.querySelectorAll('.market-odd, .market-row, .runner-name-display').length > 0",
                timeout=30_000,
            )
        except Exception:
            raise ValueError(f"Market elements not found after navigation at {page.url}")

    # ── Error helper ──────────────────────────────────────────────────────────

    def _error_result(self, match_name: str, msg: str) -> SiteSnapshot:
        return SiteSnapshot(
            site=self.site_name,
            match_name=match_name,
            markets=[],
            error=msg,
        )
