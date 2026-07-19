"""
ALLExchange scraper — peachexch.com
======================================
Uses page.evaluate() to read the already-decrypted, React-rendered DOM.

DOM structure confirmed from live site inspection:
  div.game-market  (one block per market — MATCH_ODDS, Bookmaker, Tied Match, …)
    div.market-title > span           → market name text
    div.market-body > div.market-row  → one per runner
      .market-nation-name             → runner name
      .market-odd-box.back  .market-odd → BEST back price (innermost)
      .market-odd-box.lay   .market-odd → BEST lay  price (innermost)

Architecture (stable):
  • ONE browser per session, never restarted for match changes.
  • ALLExchange has its own event IDs (different from Betfair/SkyExch).
    The home page game list is scanned to find the correct ALLExchange event ID,
    then cached for fast direct navigation on subsequent re-navigations.
  • Robust home page wait: uses wait_for_function instead of fixed timeouts,
    so game list loading races are avoided.
  • MatchNotOnPlatform exception: raised when the match isn't on ALLExchange,
    triggering a long backoff in _run_site instead of rapid retry spam.
"""

import re
import random
from typing import Optional
from pathlib import Path

from loguru import logger
from playwright.async_api import Page

from config import SESSION_PATHS, ALLEXCH_CREDS
from models import MarketOdds, RunnerOdds, SiteSnapshot
from .base import BaseScraper


class MatchNotOnPlatform(ValueError):
    """Raised when the current match is not listed on ALLExchange's game menu."""
    pass


# ── JavaScript snippets ───────────────────────────────────────────────────────

# Extract all cricket game links from the home page game list
_GAME_LINKS_JS = """
() => {
    const out = [];
    document.querySelectorAll('a[href*="/game-details/4/"]').forEach(a => {
        const href = a.href || '';
        const text = (a.textContent || '').trim().replace(/\\s+/g, ' ');
        if (href && text) out.push({ href, text });
    });
    return out;
}
"""

# True once either the game list OR the demo-login button is visible
_HOME_READY_JS = """() => (
    document.querySelectorAll('a[href*="/game-details/4/"]').length > 0 ||
    [...document.querySelectorAll('button, a, [role="button"]')]
        .some(el => (el.textContent || '').toLowerCase().includes('demo')
               && window.getComputedStyle(el).display !== 'none'
               && window.getComputedStyle(el).visibility !== 'hidden')
)"""

# True once market DOM OR login form is visible (catches inline login on game-details pages)
_PAGE_READY_JS = """() => (
    document.querySelectorAll('.market-odd').length > 0 ||
    document.querySelectorAll('.market-row').length > 0 ||
    document.querySelectorAll('.game-market').length > 0 ||
    document.querySelectorAll('input[type="password"]').length > 0
)"""

# True if the login form is currently visible
_LOGIN_FORM_JS = """() => document.querySelectorAll('input[type="password"]').length > 0"""

# True once market rows are rendered on the game-details page
_MARKET_READY_JS = """() => (
    document.querySelectorAll('.market-odd').length > 0 ||
    document.querySelectorAll('.market-row').length > 0 ||
    document.querySelectorAll('.game-market').length > 0
)"""

# Main extractor — reads all rendered markets from React DOM
_EXTRACT_JS = """
() => {
    const markets = [];

    for (const gm of document.querySelectorAll('.game-market')) {
        const titleEl = gm.querySelector('.market-title span');
        const marketName = titleEl ? titleEl.textContent.trim() : null;
        if (!marketName) continue;

        // Per-market MAX BET cap (see peach.py): the "Max: N" limit row is the largest
        // stake this book accepts on the market — the only liquidity signal available —
        // captured and attached to every runner as back_size/lay_size. Absent -> null.
        let gmMax = null;
        for (const lrow of gm.querySelectorAll('.market-row')) {
            const lnm = lrow.querySelector('.market-nation-name');
            const lt  = lnm ? lnm.textContent.trim() : '';
            const mm  = lt.match(/max[:\\s]*([\\d,]+(?:\\.\\d+)?)/i);
            if (mm) {
                const v = parseFloat(mm[1].replace(/,/g, ''));
                if (!isNaN(v) && v > 0) { gmMax = v; break; }
            }
        }

        const runners = [];
        for (const row of gm.querySelectorAll('.market-row')) {
            if (row.classList.contains('suspended') || row.classList.contains('disabled') || row.classList.contains('market-suspend')) continue;
            const nameEl = row.querySelector('.market-nation-name');
            if (!nameEl) continue;

            const name = nameEl.textContent.trim();
            if (!name || /max:|min:|ball\\s+running/i.test(name)) continue;

            const getValRate = (box) => {
                if (!box) return { val: null, rate: 100 };
                if (box.classList.contains('suspended') || box.classList.contains('disabled') || 
                    box.classList.contains('suspend') || box.querySelector('.lock') || 
                    box.querySelector('i.fa-lock') || box.textContent.includes('SUSPENDED')) {
                    return { val: null, rate: 100 };
                }
                const nums = [];
                const walker = document.createTreeWalker(box, NodeFilter.SHOW_TEXT);
                let node;
                while ((node = walker.nextNode())) {
                    const t = node.textContent.trim();
                    if (!t || t === '-') continue;
                    const n = parseFloat(t);
                    if (!isNaN(n) && isFinite(n)) nums.push(n);
                }
                if (nums.length === 0) return { val: null, rate: 100 };
                const val  = nums[0];
                const last = nums[nums.length - 1];
                const rate = (nums.length > 1 && last !== val && last >= 5 && last <= 300)
                             ? last : 100;
                return { val, rate };
            };

            const backBox = row.querySelector('.market-odd-box.back');
            const layBox  = row.querySelector('.market-odd-box.lay');
            const { val: back, rate: backRate } = getValRate(backBox);
            const { val: lay,  rate: layRate  } = getValRate(layBox);

            const hasBack = back !== null && !isNaN(back);
            const hasLay  = lay  !== null && !isNaN(lay);
            if (!hasBack && !hasLay) continue;

            const rateTag = (backRate !== 100 || layRate !== 100)
                            ? `(${backRate}/${layRate})` : '';
            runners.push({
                name: name + rateTag,
                back: hasBack ? back : null,
                lay:  hasLay  ? lay  : null,
                back_size: gmMax,
                lay_size:  gmMax,
            });
        }

        if (runners.length > 0) {
            markets.push({ market_name: marketName, runners: runners });
        }
    }

    return { markets: markets };
}
"""


# Dedicated Chrome profile directory — session stored natively by Chrome,
# survives restarts indefinitely without JSON export/import.
# Shared across the monorepo via state/peach_profile (see cricketlib.paths).
from cricketlib.paths import PEACH_PROFILE  # noqa: E402


class ALLExchangeScraper(BaseScraper):
    site_name              = "ALLExchange"
    session_path           = SESSION_PATHS["ALLExchange"]
    selectors              = {}
    use_persistent_context = True   # signals _run_site to use launch_persistent_context

    # Per-instance event-ID cache — avoids re-scanning home page on every re-navigation
    _cached_eid:        Optional[str] = None
    _cached_match_name: Optional[str] = None

    async def _build_context(self, browser):
        """Fallback — not used when use_persistent_context=True."""
        ctx = await browser.new_context(viewport={"width": 1366, "height": 768})
        await ctx.add_init_script(
            "Object.defineProperty(navigator,'webdriver',{get:()=>undefined});"
        )
        return ctx

    # ── Internal helpers ──────────────────────────────────────────────────────

    async def _login(self, page: Page) -> bool:
        """Login to peachexch.com — real login button has no reCAPTCHA."""
        creds = ALLEXCH_CREDS or {}
        username = creds.get("username", "").strip()
        password = creds.get("password", "").strip()
        if not username or not password:
            return await self._demo_login(page)

        try:
            await page.wait_for_selector("input[type='password']", timeout=8_000)
            pre_url = page.url

            # Clear + type — select-all then type so retries don't append
            u_field = page.locator(
                "input[placeholder*='sername' i], input[name*='user' i], input[type='text']"
            ).first
            await u_field.click()
            await u_field.select_text()
            await u_field.press_sequentially(username, delay=50)

            p_field = page.locator("input[type='password']").first
            await p_field.click()
            await p_field.select_text()
            await p_field.press_sequentially(password, delay=50)
            await page.wait_for_timeout(300)

            # Click the Login button — use exact text to avoid matching demo button
            login_btn = page.get_by_role("button", name="Login", exact=True).first
            if await login_btn.count() == 0:
                login_btn = page.locator("button").filter(has_text="Login").first
            await login_btn.click()

            # Wait for URL to change away from login page
            try:
                await page.wait_for_url(
                    lambda u: u.rstrip("/") != pre_url.rstrip("/"),
                    timeout=8_000,
                )
                logger.info(f"[{self.site_name}] Login successful — url={page.url}")
                return True
            except Exception:
                pass

            still_login = await page.evaluate(_LOGIN_FORM_JS)
            if not still_login:
                logger.info(f"[{self.site_name}] Login successful")
                return True

            body = await page.evaluate("() => document.body.innerText.slice(0,100)")
            logger.warning(f"[{self.site_name}] Credentials rejected | body={body!r}")
        except Exception as exc:
            logger.warning(f"[{self.site_name}] Login error: {exc}")
        return await self._demo_login(page)

    async def _human_mouse_to(self, page: Page, tx: float, ty: float) -> None:
        """Move mouse to (tx, ty) via a curved multi-point path, like a human."""
        # Current position unknown — start from a random offset
        sx = tx + random.randint(-300, 300)
        sy = ty + random.randint(-200, 200)
        await page.mouse.move(sx, sy)
        # 2-4 intermediate waypoints on a slightly curved path
        steps = random.randint(2, 4)
        for i in range(1, steps + 1):
            frac = i / (steps + 1)
            # Add perpendicular wobble that fades out near target
            wobble_x = random.randint(-20, 20) * (1 - frac)
            wobble_y = random.randint(-10, 10) * (1 - frac)
            mx = sx + (tx - sx) * frac + wobble_x
            my = sy + (ty - sy) * frac + wobble_y
            await page.mouse.move(mx, my)
            await page.wait_for_timeout(random.randint(30, 80))
        # Final approach — land near centre with tiny jitter
        await page.mouse.move(tx + random.uniform(-2, 2), ty + random.uniform(-2, 2))
        await page.wait_for_timeout(random.randint(60, 120))

    async def _human_click(self, page: Page, locator) -> None:
        """Move to element centre along a human-like path, then click."""
        box = await locator.bounding_box()
        if not box:
            await locator.click()
            return
        cx = box["x"] + box["width"]  * random.uniform(0.35, 0.65)
        cy = box["y"] + box["height"] * random.uniform(0.35, 0.65)
        await self._human_mouse_to(page, cx, cy)
        await page.mouse.click(cx, cy)

    async def _human_type(self, page: Page, text: str) -> None:
        """Type text character-by-character with random per-key delays."""
        for ch in text:
            await page.keyboard.type(ch, delay=random.randint(60, 180))
            # Occasional brief pause (like a human hesitating)
            if random.random() < 0.08:
                await page.wait_for_timeout(random.randint(200, 500))

    async def _real_login(self, page: Page, username: str, password: str) -> bool:
        """Login with real credentials, behaving like a human user."""
        try:
            await page.screenshot(path="debug_allexchange_prelogin.png")

            # ── Find fields ───────────────────────────────────────────────────
            u_field = None
            for sel in ["input[placeholder*='sername' i]", "input[name*='user' i]",
                        "input[type='text']", "input[id*='user' i]"]:
                loc = page.locator(sel)
                if await loc.count() > 0:
                    u_field = loc.first
                    logger.info(f"[{self.site_name}] Username field: {sel}")
                    break

            p_field = None
            for sel in ["input[type='password']", "input[name*='pass' i]",
                        "input[placeholder*='assword' i]"]:
                loc = page.locator(sel)
                if await loc.count() > 0:
                    p_field = loc.first
                    logger.info(f"[{self.site_name}] Password field found")
                    break

            if not u_field or not p_field:
                logger.warning(f"[{self.site_name}] Login fields not found")
                return False

            # ── Human pause — "reading the page" ─────────────────────────────
            await page.wait_for_timeout(random.randint(800, 1800))

            # ── Click username, type slowly ───────────────────────────────────
            await self._human_click(page, u_field)
            await page.wait_for_timeout(random.randint(300, 700))
            await self._human_type(page, username)
            await page.wait_for_timeout(random.randint(400, 900))

            # ── Tab or click to password field ────────────────────────────────
            if random.random() < 0.5:
                await page.keyboard.press("Tab")
                await page.wait_for_timeout(random.randint(200, 500))
            await self._human_click(page, p_field)
            await page.wait_for_timeout(random.randint(250, 600))
            await self._human_type(page, password)
            await page.wait_for_timeout(random.randint(500, 1200))

            # ── Find login button (exclude demo) ──────────────────────────────
            login_btn = None
            for sel in ["button[type='submit']", "input[type='submit']"]:
                loc = page.locator(sel)
                if await loc.count() > 0:
                    login_btn = loc.first
                    break
            if not login_btn:
                for btn_text in ["Login", "Sign In", "Log In"]:
                    loc = page.locator("button").filter(has_text=btn_text)
                    count = await loc.count()
                    for i in range(count):
                        btn = loc.nth(i)
                        txt = (await btn.text_content() or "").strip().lower()
                        if "demo" not in txt:
                            login_btn = btn
                            break
                    if login_btn:
                        break

            if login_btn:
                await self._human_click(page, login_btn)
            else:
                await p_field.press("Enter")

            await page.wait_for_timeout(random.randint(4000, 7000))
            await page.screenshot(path="debug_allexchange_postlogin.png")
            logger.info(f"[{self.site_name}] Real login submitted | url={page.url}")

            still_login = await page.evaluate(_LOGIN_FORM_JS)
            if still_login:
                logger.warning(f"[{self.site_name}] Real login appears to still show login form")
                return False
            return True
        except Exception as exc:
            logger.warning(f"[{self.site_name}] Real login error: {exc}")
            return False

    async def _demo_login(self, page: Page) -> bool:
        """Click the demo-login button with a human-like mouse path."""
        demo_loc = None
        for text in ["Login with demo ID", "Demo Login", "Login With Demo ID",
                     "Demo ID Login", "Login with Demo", "Play Demo"]:
            loc = page.get_by_text(text, exact=False)
            if await loc.count() > 0:
                demo_loc = loc.first
                logger.info(f"[{self.site_name}] Demo button: {text!r}")
                break

        if demo_loc is None:
            for sel in ["[class*='demo']", "button[class*='demo']", "a[class*='demo']"]:
                try:
                    loc = page.locator(sel)
                    if await loc.count() > 0:
                        demo_loc = loc.first
                        break
                except Exception:
                    continue

        if demo_loc is None:
            return False

        # Scroll button into view, pause like a human noticing it, then click
        try:
            await demo_loc.scroll_into_view_if_needed()
            await page.wait_for_timeout(random.randint(500, 1200))
            await self._human_click(page, demo_loc)
        except Exception:
            await demo_loc.click()

        await page.wait_for_timeout(random.randint(2500, 4500))
        return True

    async def _save_session(self, page: Page) -> None:
        """Persist the current session cookies/localStorage for future use."""
        try:
            sp = Path(self.session_path)
            sp.parent.mkdir(parents=True, exist_ok=True)
            await page.context.storage_state(path=str(sp))
            logger.info(f"[{self.site_name}] Session saved → {sp}")
        except Exception as exc:
            logger.warning(f"[{self.site_name}] Session save failed: {exc}")

    async def _load_home_and_get_links(self, page: Page) -> list[dict]:
        """Navigate to home, wait for the SPA to render, return game links.

        Waits for EITHER the game list OR the demo-login button, then handles
        the login case automatically. Returns empty list only on timeout.
        """
        base = "https://peachexch.com"
        await page.goto(base, timeout=30_000, wait_until="load")

        # Diagnose what we actually got
        page_title = await page.title()
        page_url   = page.url
        logger.info(f"[{self.site_name}] Home loaded: title={page_title!r} url={page_url}")

        # Wait for either game links or login button (up to 15s)
        try:
            await page.wait_for_function(_HOME_READY_JS, timeout=15_000)
        except Exception:
            # Log visible text to help diagnose (Cloudflare challenge? blank page?)
            visible = await page.evaluate(
                "() => document.body?.innerText?.slice(0, 200) || ''"
            )
            logger.warning(
                f"[{self.site_name}] Home page: no game links or login button in 15s "
                f"| body_snippet={visible!r}"
            )

        # Get current game links
        game_links = await page.evaluate(_GAME_LINKS_JS)
        if game_links:
            return game_links

        # No game links → login needed
        logger.info(f"[{self.site_name}] No game links — attempting login")
        clicked = await self._login(page)
        if clicked:
            # Login may trigger a page transition — wait for it to settle
            try:
                await page.wait_for_load_state("load", timeout=8_000)
            except Exception:
                pass
            # Dismiss any post-login modal
            close = page.locator(".modal.show .btn-close, .modal.show [data-bs-dismiss='modal']")
            if await close.count() > 0:
                await close.first.click()
                await page.wait_for_timeout(400)
            # Wait up to 20s for game list to render (React SPA can be slow)
            try:
                await page.wait_for_function(
                    "() => document.querySelectorAll('a[href*=\"/game-details/4/\"]').length > 0",
                    timeout=20_000,
                )
            except Exception:
                # Take screenshot to diagnose what the page shows
                await page.screenshot(path=f"debug_{self.site_name}_post_login.png")
                # Log visible text
                visible = await page.evaluate(
                    "() => document.body?.innerText?.slice(0, 300) || ''"
                )
                logger.warning(
                    f"[{self.site_name}] Game list not visible 20s after login "
                    f"| url={page.url} | body={visible!r}"
                )
                # Try navigating explicitly to home (fresh load)
                await page.goto("https://peachexch.com", timeout=20_000, wait_until="load")
                await page.wait_for_timeout(5000)
            game_links = await page.evaluate(_GAME_LINKS_JS)

        logger.info(
            f"[{self.site_name}] Home links ({len(game_links)}): "
            + str([f"{g['text']} → {g['href'].split('/')[-1]}" for g in game_links[:15]])
        )
        return game_links

    @staticmethod
    def _match_score(link_text: str, match_name: str) -> int:
        """Score match_name words against link_text (handles CamelCase and spaced names)."""
        lt = link_text.lower()
        mn = re.sub(r'v([A-Z])', r' \1', match_name)
        mn = mn.lower().replace(" v ", " ").replace(" vs ", " ")
        words = [w for w in re.split(r'[\W_]+', mn) if len(w) >= 4]
        return sum(1 for w in words if w in lt)

    def _best_link(self, game_links: list[dict], match_name: str) -> Optional[str]:
        """Return the best-matching href, or None if no link scores ≥ 1."""
        best_href, best_score = None, 0
        for g in game_links:
            s = self._match_score(g["text"], match_name)
            if s > best_score:
                best_score, best_href = s, g["href"]
        return best_href if best_score >= 1 else None

    async def _navigate_to_event(self, page: Page, href: str, match_name: str) -> None:
        """Navigate to a specific game-details URL and wait for market DOM.

        Handles both hard redirects (/home) and soft/inline login forms.
        Raises MatchNotOnPlatform if the match is not accessible.
        """
        await page.goto(href, timeout=45_000, wait_until="load")
        cur = page.url
        logger.info(f"[{self.site_name}] → {cur}")

        if "/home" in cur:
            raise MatchNotOnPlatform(
                f"SPA redirected to /home — {match_name!r} not accessible"
            )

        # Wait for market DOM or inline login form
        try:
            await page.wait_for_function(_PAGE_READY_JS, timeout=25_000)
        except Exception:
            if "/home" in page.url:
                raise MatchNotOnPlatform(f"SPA redirected to /home while waiting")
            await page.screenshot(path="debug_allexchange_market.png")
            visible = await page.evaluate("() => document.body?.innerText?.slice(0, 300) || ''")
            logger.warning(f"[{self.site_name}] Market DOM missing | body={visible!r}")
            raise ValueError(f"Market DOM not found at {page.url} for {match_name!r}")

        # Handle inline login form (soft redirect — URL stays at game-details)
        login_visible = await page.evaluate(_LOGIN_FORM_JS)
        if login_visible:
            logger.info(f"[{self.site_name}] Inline login form — logging in")
            await self._login(page)
            try:
                await page.wait_for_function(_MARKET_READY_JS, timeout=25_000)
            except Exception:
                raise MatchNotOnPlatform(
                    f"Market DOM not found after inline login for {match_name!r}"
                )

        await page.wait_for_timeout(800)

    # ── Public interface (called by _run_site in fast_dashboard.py) ───────────

    async def _setup_page(self, page: Page, url: str, match_name: str) -> None:
        """Full setup: login from HOME then click match link (R24.py pattern).

        Approach (avoids WAF):
          1. Go to HOME (first nav from fresh context — Cloudflare allows this)
          2. If login form shown → fill real credentials + submit
          3. Wait for URL change (confirms login succeeded)
          4. Wait for game links to appear in SPA
          5. CLICK the match link (SPA nav — no goto() which triggers WAF)
          6. Wait for market DOM

        If a direct event ID is known (from url), use it to find and click the
        correct link. Otherwise scan all game links and score-match by name.
        """
        self._cached_eid        = None
        self._cached_match_name = None

        # Extract direct event ID from URL if provided
        direct_eid = None
        if url and "/game-details/4/" in url:
            direct_eid = url.rstrip("/").split("/")[-1]

        base = "https://peachexch.com"
        logger.info(f"[{self.site_name}] Loading home for login (R24 pattern) | eid={direct_eid}")

        # Step 1: go to HOME — if session is valid, SPA redirects to /home automatically
        await page.goto(base, timeout=60_000, wait_until="domcontentloaded")
        # Wait up to 5s for SPA to re-hydrate auth state before checking login form
        try:
            await page.wait_for_url(
                lambda u: "home" in u or "sport" in u or "game" in u,
                timeout=5_000,
            )
        except Exception:
            pass
        logger.info(f"[{self.site_name}] Home loaded: {page.url}")

        # Step 2: only login if SPA did NOT auto-redirect (session invalid/missing)
        login_visible = "/home" not in page.url and await page.evaluate(_LOGIN_FORM_JS)
        if login_visible:
            logger.info(f"[{self.site_name}] Login form on home — submitting real credentials")
            pre_url = page.url
            await self._login(page)
            # Step 3: wait for URL to change — give 90 s so a human can solve reCAPTCHA
            # in the visible browser window if the automated click doesn't pass the check.
            logger.info(f"[{self.site_name}] Waiting for login redirect (90 s) — "
                        f"solve reCAPTCHA in the browser window if needed")
            try:
                await page.wait_for_url(
                    lambda u: u.rstrip("/") != pre_url.rstrip("/") and "game-details" not in u,
                    timeout=90_000,
                )
                logger.info(f"[{self.site_name}] Login confirmed — URL changed to: {page.url}")
            except Exception:
                logger.warning(f"[{self.site_name}] URL did not change after login | url={page.url}")
                await page.screenshot(path="debug_allexchange_login.png")
            # Dismiss any post-login modal
            close = page.locator(".modal.show .btn-close, .modal.show [data-bs-dismiss='modal']")
            if await close.count() > 0:
                await close.first.click()
                await page.wait_for_timeout(400)
        else:
            logger.info(f"[{self.site_name}] No login form — already authenticated or game list visible")

        # Step 4: wait for game links to render in the SPA
        try:
            await page.wait_for_function(
                "() => document.querySelectorAll('a[href*=\"/game-details/4/\"]').length > 0",
                timeout=20_000,
            )
        except Exception:
            await page.screenshot(path="debug_allexchange_home.png")
            visible = await page.evaluate("() => document.body?.innerText?.slice(0, 300) || ''")
            logger.warning(f"[{self.site_name}] No game links after login | body={visible!r}")
            # Distinguish login block (reCAPTCHA / credentials rejected) from match-not-listed.
            # Login block needs a longer backoff so we don't hammer and extend the lockout.
            if "recaptcha" in visible.lower() or "login" in visible.lower():
                raise MatchNotOnPlatform(
                    f"ALLExchange login blocked (reCAPTCHA/credentials) — backing off 10 min"
                )
            raise MatchNotOnPlatform(f"No game links visible after login on ALLExchange")

        game_links = await page.evaluate(_GAME_LINKS_JS)
        logger.info(
            f"[{self.site_name}] Home links ({len(game_links)}): "
            + str([f"{g['text'][:30]} → {g['href'].split('/')[-1]}" for g in game_links[:10]])
        )

        # Step 5: find the right link and CLICK it (SPA navigation — avoids WAF)
        target_href = None
        if direct_eid:
            # Fast path: exact ALLExchange event ID match (only when allEventId is set in config)
            for g in game_links:
                if g["href"].rstrip("/").endswith(f"/{direct_eid}"):
                    target_href = g["href"]
                    break
        if not target_href:
            # Primary path: discover by match name — handles all cases where the
            # event ID is unknown or differs from the Betfair ID (which is typical)
            target_href = self._best_link(game_links, match_name)

        if not target_href:
            # Include event IDs so dashboard can build TomExch/LuckyExch URLs
            available = [
                {"name": g["text"], "eid": g["href"].rstrip("/").split("/")[-1]}
                for g in game_links[:15]
            ]
            raise MatchNotOnPlatform(
                f"Match {match_name!r} not found on ALLExchange. Available: {available}"
            )

        eid = target_href.rstrip("/").split("/")[-1]
        self._cached_eid        = eid
        self._cached_match_name = match_name

        # Navigate via JS — more reliable than Playwright click on React SPAs
        # where overlays, scroll position, or animation can block .click().
        logger.info(f"[{self.site_name}] Navigating to match (eid={eid})")
        await page.evaluate(f"() => {{ window.location.href = '{target_href}'; }}")
        await page.wait_for_timeout(2000)   # let SPA router start rendering

        # Step 6: wait for market DOM
        try:
            await page.wait_for_function(_MARKET_READY_JS, timeout=30_000)
            logger.info(f"[{self.site_name}] Ready at {page.url}")
        except Exception:
            await page.screenshot(path="debug_allexchange_market.png")
            visible = await page.evaluate("() => document.body?.innerText?.slice(0, 300) || ''")
            logger.warning(f"[{self.site_name}] Market DOM missing after nav | url={page.url} | body={visible!r}")
            raise ValueError(f"Market DOM not found after navigation to eid={eid}")

    async def _navigate_to_match(self, page: Page, url: str, match_name: str) -> None:
        """Navigate to a (possibly new) match in the existing browser session.

        Fast path: if we already have a cached event ID for this match, navigate
        directly without re-scanning the home page. Falls back to a full home-page
        scan if the cache is stale or the direct navigation fails.
        """
        # Reset cache when match changes
        if match_name != self._cached_match_name:
            self._cached_eid        = None
            self._cached_match_name = None

        # ── Fast path: use cached event ID ───────────────────────────────────
        if self._cached_eid:
            direct = f"https://peachexch.com/game-details/4/{self._cached_eid}"
            logger.info(f"[{self.site_name}] Direct navigate (cached eid={self._cached_eid})")
            try:
                await self._navigate_to_event(page, direct, match_name)
                return
            except MatchNotOnPlatform:
                raise   # propagate — match really isn't available
            except Exception as exc:
                logger.warning(f"[{self.site_name}] Cached eid failed: {exc} — re-scanning")
                self._cached_eid = None

        # ── Full path: scan home page ─────────────────────────────────────────
        game_links = await self._load_home_and_get_links(page)

        href = self._best_link(game_links, match_name)
        if not href:
            available = [g["text"] for g in game_links[:10]]
            raise MatchNotOnPlatform(
                f"Match {match_name!r} not on ALLExchange. Available: {available}"
            )

        eid = href.rstrip("/").split("/")[-1]
        self._cached_eid        = eid
        self._cached_match_name = match_name
        logger.info(f"[{self.site_name}] Navigate to match (eid={eid})")
        await self._navigate_to_event(page, href, match_name)

    async def _extract_from_page(self, page: Page, match_name: str) -> SiteSnapshot:
        """Extract odds from the already-loaded game page."""
        # Guard: if the SPA drifted back to root or /home, trigger re-navigation
        cur_url = page.url.rstrip("/")
        if cur_url == "https://peachexch.com" or "/home" in page.url:
            raise ValueError(f"[{self.site_name}] Page drifted to home ({page.url}) — re-navigation needed")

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

        if not markets:
            debug_info = await page.evaluate("""() => ({
                title: document.title,
                url:   window.location.href,
                game_market:  document.querySelectorAll('.game-market').length,
                market_odd:   document.querySelectorAll('.market-odd').length,
            })""")
            logger.warning(
                f"[{self.site_name}] 0 markets | "
                f"title={debug_info['title']!r} url={debug_info['url']!r} "
                f"game_market={debug_info['game_market']} market_odd={debug_info['market_odd']}"
            )

        logger.info(
            f"[{self.site_name}] Extracted {len(markets)} markets: "
            + ", ".join(f"{m.market_name}({len(m.runners)}r)" for m in markets)
        )
        for m in markets:
            if m.market_name in ("Normal", "Fancy", "fancy1"):
                interesting = [r for r in m.runners if '(' in r.name and '/' in r.name]
                sample = [f"{r.name!r}(b={r.back},l={r.lay})"
                          for r in (interesting[:5] if interesting else m.runners[:5])]
                logger.debug(f"[{self.site_name}] {m.market_name}({len(m.runners)}r) sample: {sample}")

        return SiteSnapshot(site=self.site_name, match_name=match_name, markets=markets)

    # ── Standard one-shot scrape (used by compare_runs.py) ───────────────────

    async def _scrape_page(self, page: Page, url: str, match_name: str) -> SiteSnapshot:
        await self._setup_page(page, url, match_name)
        result = await self._extract_from_page(page, match_name)
        if not result.markets:
            raise ValueError("No markets found in DOM.")
        return result
