"""One-time login helper — saves Playwright storage state for a site.

Usage (run once per site, with a real browser window):

    python save_session.py satfair
    python save_session.py allexchange
    python save_session.py tomexch

The script opens a headed browser, navigates to the site's login page, and
waits. Log in manually, then press Enter here — the session is saved to
sessions/<site>.json and reused by the scrapers.
"""

import asyncio
import sys
from pathlib import Path

from loguru import logger
from playwright.async_api import async_playwright

from config import MANUAL_LOGIN, TOMEXCH_CREDS

# ── Adjust login URLs if the site redirects to a different path ──────────────
LOGIN_URLS: dict[str, str] = {
    "satfair":     "https://www.satfair.com/login",        # ← verify/adjust
    "allexchange": "https://peachexch.com/",                 # real login, no reCAPTCHA
    "tomexch":     "https://www.tomexch.com/login",        # ← verify/adjust
    "skyexch":     "https://bxawscf.skyexchange.club/",    # captcha login — do manually once
}

# Sites that have a "demo login" button — no credentials needed.
DEMO_LOGIN_SITES = {"allexchange"}

from cricketlib.paths import SESSIONS as SESSIONS_DIR  # shared state/sessions/


async def _auto_login_tomexch(page) -> bool:
    """Best-effort auto-login. Returns False (never raises) on any failure so the
    caller can fall back to manual login."""
    username = TOMEXCH_CREDS.get("username", "").strip()
    password = TOMEXCH_CREDS.get("password", "").strip()
    if not username or not password:
        return False

    try:
        # TomExch hides its login form behind a "Login" button/modal — the input
        # exists in the DOM but is not visible until the modal is opened. Click a
        # login trigger first so the real (visible) fields appear.
        for sel in ["button:has-text('Login')", "a:has-text('Login')",
                    "[class*='login' i]:has-text('Login')",
                    "button:has-text('Log In')", "a:has-text('Sign In')"]:
            trig = page.locator(sel)
            if await trig.count() > 0:
                try:
                    await trig.first.click(timeout=4_000)
                    await page.wait_for_timeout(800)
                    break
                except Exception:
                    continue

        # Grab the first VISIBLE username + password field (skip hidden duplicates).
        async def _first_visible(selectors):
            for sel in selectors:
                loc = page.locator(sel)
                for i in range(min(await loc.count(), 5)):
                    f = loc.nth(i)
                    try:
                        if await f.is_visible():
                            return f
                    except Exception:
                        continue
            return None

        user_field = await _first_visible(
            ["input[name*='user' i]", "input[placeholder*='user' i]", "input[type='text']"]
        )
        pass_field = await _first_visible(
            ["input[type='password']", "input[name*='pass' i]", "input[placeholder*='assword' i]"]
        )
        if not user_field or not pass_field:
            return False

        await user_field.fill(username)
        await page.wait_for_timeout(200)
        await pass_field.fill(password)
        await page.wait_for_timeout(200)

        for sel in ["button[type='submit']", "button:has-text('Login')",
                    "button:has-text('Sign In')", "button:has-text('Log In')"]:
            btn = page.locator(sel)
            if await btn.count() > 0:
                try:
                    await btn.first.click(timeout=5_000)
                    await page.wait_for_timeout(3000)
                    return True
                except Exception:
                    continue
        # No submit button found — try Enter on the password field
        await pass_field.press("Enter")
        await page.wait_for_timeout(3000)
        return True
    except Exception as exc:
        logger.warning(f"TomExch auto-login error: {exc!s:.80}")
        return False


_CHROME_PROFILE = (
    r"C:\Users\Kanav Chopra\AppData\Local\Google\Chrome\User Data"
)

async def save(site_key: str) -> None:
    url = LOGIN_URLS.get(site_key)
    if url is None:
        logger.error(
            f"Unknown site: {site_key!r}. "
            f"Choose from: {list(LOGIN_URLS)}"
        )
        sys.exit(1)

    SESSIONS_DIR.mkdir(exist_ok=True)
    out_path = SESSIONS_DIR / f"{site_key}.json"

    # peachexch.com: login once into a persistent Chrome profile.
    # Profile stored at peach_profile/ — Chrome manages the session natively.
    # Run this once; dashboard reuses the profile forever without re-logging in.
    if site_key in DEMO_LOGIN_SITES:
        from config import ALLEXCH_CREDS
        username = ALLEXCH_CREDS.get("username", "").strip()
        password = ALLEXCH_CREDS.get("password", "").strip()
        from scrapers.allexchange import PEACH_PROFILE
        PEACH_PROFILE.mkdir(exist_ok=True)
        async with async_playwright() as pw:
            ctx = await pw.chromium.launch_persistent_context(
                user_data_dir=str(PEACH_PROFILE),
                channel="chrome",
                headless=False,
                args=["--disable-blink-features=AutomationControlled"],
                viewport={"width": 1366, "height": 768},
            )
            await ctx.add_init_script(
                "Object.defineProperty(navigator,'webdriver',{get:()=>undefined});"
            )
            page = ctx.pages[0] if ctx.pages else await ctx.new_page()
            logger.info(f"Navigating to {url} ...")
            await page.goto(url, wait_until="domcontentloaded", timeout=30_000)
            await page.wait_for_timeout(2000)

            # NB: despite the "allexchange" key this drives peachexch.com into the SHARED
            # peach_profile — so MANUAL_LOGIN governs it, and a bad auto-login here would
            # clobber the same profile the dashboard's Peach scraper depends on.
            if username and password and not MANUAL_LOGIN:
                logger.info(f"Auto-filling credentials for {username} ...")
                try:
                    await page.wait_for_selector("input[type='password']", timeout=8_000)
                    u = page.locator("input[placeholder*='sername' i], input[type='text']").first
                    await u.click(); await u.select_text(); await u.press_sequentially(username, delay=60)
                    p = page.locator("input[type='password']").first
                    await p.click(); await p.select_text(); await p.press_sequentially(password, delay=60)
                    await page.wait_for_timeout(400)
                    # Click the first button that says exactly "Login" (not demo)
                    # Try multiple selectors in order
                    clicked = False
                    for sel in [
                        "//button[normalize-space(text())='Login']",
                        "//button[text()='Login']",
                    ]:
                        try:
                            btn = page.locator(f"xpath={sel}").first
                            if await btn.count() > 0:
                                await btn.click()
                                clicked = True
                                break
                        except Exception:
                            pass
                    if not clicked:
                        # Fallback: first button on the page
                        await page.locator("button").first.click()
                    await page.wait_for_url(
                        lambda u: "home" in u or "cricket" in u or "sport" in u,
                        timeout=10_000,
                    )
                    logger.success(f"Auto-login successful! URL: {page.url}")
                except Exception as e:
                    logger.warning(f"Auto-login failed ({e}) — log in manually in the browser window.")
                    input("  Log in manually then press Enter to save session... ")
            else:
                input("  Log in manually then press Enter to save session... ")

            logger.success(f"Profile saved at {PEACH_PROFILE} — dashboard will reuse it automatically.")
            await ctx.close()
        return

    async with async_playwright() as pw:
        browser = await pw.chromium.launch(channel="chrome", headless=False)
        ctx     = await browser.new_context()
        page    = await ctx.new_page()

        logger.info(f"Opening {url} ...")
        # SPA exchanges keep streaming resources and may never fire "load" within
        # the timeout — use domcontentloaded (matches the live scrapers) and give
        # it more headroom.
        await page.goto(url, wait_until="domcontentloaded", timeout=60_000)
        await page.wait_for_timeout(3000)

        if False:  # placeholder — allexchange handled above
            pass
        elif site_key == "tomexch" and MANUAL_LOGIN:
            # MANUAL_LOGIN is the default: you type it, we just save the result.
            print()
            print("  Browser is open -- log in to TOMEXCH now.")
            input("  Press Enter to save session... ")
        elif site_key == "tomexch":
            print()
            print(f"  Browser is open -- logging in to TOMEXCH now.")
            if await _auto_login_tomexch(page):
                logger.info("TomExch auto-login attempted.")
                await page.wait_for_timeout(3000)
            elif sys.stdin and sys.stdin.isatty():
                logger.warning("TomExch auto-login failed — log in manually.")
                input("  Log in manually then press Enter to save session... ")
            else:
                # Non-interactive (background) run: can't prompt. Bail so the
                # session is NOT saved logged-out. Re-run in a real terminal.
                logger.error(
                    "TomExch auto-login failed and no interactive terminal to "
                    "complete manual login. Run `python save_session.py tomexch` "
                    "in your own terminal, log in, then press Enter."
                )
                await browser.close()
                return
        else:
            print()
            print(f"  Browser is open -- log in to {site_key.upper()} now.")
            print("  Once the home/lobby page is visible, come back here.")
            input("  Press Enter to save session... ")

        await ctx.storage_state(path=str(out_path))
        logger.success(f"Session saved → {out_path}")
        await browser.close()


if __name__ == "__main__":
    if len(sys.argv) < 2:
        print(__doc__)
        sys.exit(0)

    asyncio.run(save(sys.argv[1].lower()))
