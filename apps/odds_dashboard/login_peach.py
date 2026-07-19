"""
login_peach.py — Stable Peach Cloudflare warmup
================================================
Run this BEFORE the dashboard whenever Peach is getting WAF-blocked.

What it does:
  1. Opens Chrome with the persistent peach_profile/ (same profile the dashboard uses)
  2. If the session has expired: waits for YOU to log in in that window (MANUAL_LOGIN=True,
     the default). Set MANUAL_LOGIN=False in config.py to fill PEACH_CREDS automatically.
  3. Does human-like behaviour (mouse moves, scrolling, waiting) to pass CF bot scoring
  4. Waits up to 3 minutes for game links to appear — if they do, the profile is warm
  5. Closes Chrome cleanly so the dashboard can open the same profile

Usage:
    python login_peach.py

Run this, wait for "READY" message, then start the dashboard normally.
If it times out, try again — Cloudflare bot scores are not deterministic.
"""

import asyncio
import random
import sys
import time

from loguru import logger
from playwright.async_api import async_playwright

from config import MANUAL_LOGIN, MANUAL_LOGIN_TIMEOUT_S, PEACH_CREDS
from scrapers.peach import (
    PEACH_PROFILE,
    BASE_URL,
    CDP_PORT as _CDP_PORT,
    _LOGIN_FORM_JS,
    _GAME_LINKS_JS,
    spawn_cdp_chrome,
    save_game_links,     # shared cache writer — keeps warm-up and dashboard in sync
    _PID_FILE,
)


logger.remove()
logger.add(sys.stdout, level="INFO", format="{time:HH:mm:ss} | {level} | {message}")


async def _human_mouse(page, n: int = 5) -> None:
    """Random mouse wanders across the viewport."""
    try:
        size = page.viewport_size or {"width": 1366, "height": 768}
        for _ in range(n):
            x = random.randint(80, size["width"] - 80)
            y = random.randint(80, size["height"] - 80)
            await page.mouse.move(x, y, steps=random.randint(5, 12))
            await page.wait_for_timeout(random.randint(300, 900))
    except Exception:
        pass


async def _human_scroll(page) -> None:
    """Gentle scroll down then back up."""
    try:
        for dy in [120, 100, 80]:
            await page.evaluate(f"window.scrollBy(0, {dy})")
            await page.wait_for_timeout(random.randint(400, 800))
        await page.wait_for_timeout(random.randint(600, 1200))
        for dy in [100, 100, 100]:
            await page.evaluate(f"window.scrollBy(0, -{dy})")
            await page.wait_for_timeout(random.randint(300, 700))
    except Exception:
        pass


async def warmup() -> bool:
    """
    Returns True if game links became visible (profile is warm),
    False if timed out (Cloudflare still blocking).

    Strategy: launch real Chrome as a normal subprocess (no Playwright automation
    markers), then connect Playwright to it via CDP.  A real Chrome process passes
    Cloudflare bot scoring that blocks Playwright's launch_persistent_context.
    Chrome stays alive afterwards so the dashboard can reconnect via CDP.
    """
    PEACH_PROFILE.mkdir(exist_ok=True)
    creds = PEACH_CREDS or {}
    username = creds.get("username", "").strip()
    password = creds.get("password", "").strip()

    # ── Kill any stale Chrome on port 9222 ────────────────────────────────────
    pid_file = _PID_FILE
    if pid_file.exists():
        try:
            import psutil
            old_pid = int(pid_file.read_text().strip())
            old_proc = psutil.Process(old_pid)
            old_proc.terminate()
            await asyncio.sleep(1)
            logger.info(f"Terminated stale Chrome PID {old_pid}")
        except Exception:
            pass

    # ── Launch real Chrome with CDP — no Playwright wrapper ──────────────────
    if not spawn_cdp_chrome():
        logger.error("Chrome not found — cannot proceed.")
        return False
    logger.info("Chrome launched — connecting via CDP in 3 s ...")
    await asyncio.sleep(3)

    async with async_playwright() as pw:
        # Connect to the real Chrome we just launched — Playwright is a remote
        # controller only; the Chrome process itself has no automation fingerprint.
        for attempt in range(6):
            try:
                cdp_browser = await pw.chromium.connect_over_cdp(
                    f"http://localhost:{_CDP_PORT}", timeout=5000
                )
                break
            except Exception:
                if attempt == 5:
                    logger.error("Could not connect to Chrome CDP after 6 attempts.")
                    return False
                await asyncio.sleep(2)

        ctx  = cdp_browser.contexts[0] if cdp_browser.contexts else await cdp_browser.new_context()
        page = ctx.pages[0] if ctx.pages else await ctx.new_page()

        # Wait for the initial page load
        try:
            await page.wait_for_load_state("domcontentloaded", timeout=30_000)
        except Exception:
            pass
        logger.info(f"Page loaded: {page.url}")

        # ── Login if needed ───────────────────────────────────────────────────
        login_visible = "/home" not in page.url and await page.evaluate(_LOGIN_FORM_JS)
        if login_visible:
            if MANUAL_LOGIN:
                logger.warning(
                    f">>> MANUAL LOGIN — log in to {BASE_URL} in the Chrome window that just "
                    f"opened (solve the reCAPTCHA if shown). Waiting up to "
                    f"{MANUAL_LOGIN_TIMEOUT_S}s; warm-up continues the moment you are in."
                )
                _deadline = time.monotonic() + MANUAL_LOGIN_TIMEOUT_S
                while time.monotonic() < _deadline:
                    try:
                        if not await page.evaluate(_LOGIN_FORM_JS):
                            logger.success("OK - manual login detected, continuing warm-up")
                            break
                    except Exception:
                        pass          # navigation in flight — keep waiting
                    await page.wait_for_timeout(2_000)
                else:
                    logger.error(
                        f"No manual login within {MANUAL_LOGIN_TIMEOUT_S}s — the profile will "
                        f"not be warm. Re-run login_peach.py when you are ready to log in."
                    )
            elif not username or not password:
                logger.warning("No credentials in config.py PEACH_CREDS — log in manually in the browser window")
            else:
                logger.info(f"Login form detected — filling credentials for {username!r} ...")
                await page.wait_for_timeout(random.randint(800, 1500))

                u_field = None
                for sel in ["input[placeholder*='sername' i]", "input[name*='user' i]", "input[type='text']"]:
                    loc = page.locator(sel)
                    if await loc.count() > 0:
                        u_field = loc.first
                        break
                p_field = page.locator("input[type='password']").first

                # Chrome's password manager autofills this form from the saved profile, so the
                # fields are NOT empty. Typing would append to them and submit a doubled
                # username and password. Clear before typing. See scrapers/peach.py::_real_login.
                try:
                    if u_field:
                        await u_field.fill("")
                    await p_field.fill("")
                except Exception:
                    pass

                if u_field:
                    await u_field.click()
                    await page.wait_for_timeout(random.randint(200, 500))
                    for ch in username:
                        await page.keyboard.type(ch, delay=random.randint(60, 160))
                        if random.random() < 0.08:
                            await page.wait_for_timeout(random.randint(150, 400))

                await page.wait_for_timeout(random.randint(300, 700))
                await p_field.click()
                for ch in password:
                    await page.keyboard.type(ch, delay=random.randint(60, 160))
                    if random.random() < 0.08:
                        await page.wait_for_timeout(random.randint(150, 400))

                await page.wait_for_timeout(random.randint(500, 1000))
                # Submit only what we meant to submit.
                try:
                    if u_field and await u_field.input_value() != username:
                        await u_field.fill(username)
                    if await p_field.input_value() != password:
                        await p_field.fill(password)
                except Exception:
                    pass

                # Click Login button (not demo)
                clicked = False
                for sel in ["button[type='submit']", "input[type='submit']"]:
                    loc = page.locator(sel)
                    if await loc.count() > 0:
                        await loc.first.click()
                        clicked = True
                        break
                if not clicked:
                    for text in ["Login", "Sign In"]:
                        loc = page.locator("button").filter(has_text=text)
                        for i in range(await loc.count()):
                            btn = loc.nth(i)
                            if "demo" not in (await btn.text_content() or "").lower():
                                await btn.click()
                                clicked = True
                                break
                        if clicked:
                            break
                if not clicked:
                    await p_field.press("Enter")

                logger.info("Credentials submitted — waiting for redirect (up to 90 s) ...")
                try:
                    await page.wait_for_url(
                        lambda u: any(x in u for x in ("home", "sport", "game")),
                        timeout=90_000,
                    )
                    logger.info(f"Login confirmed: {page.url}")
                except Exception:
                    logger.warning("URL did not redirect — may need manual captcha in browser window")
        else:
            logger.info("Already authenticated — no login form")

        # ── Human-like warmup ─────────────────────────────────────────────────
        logger.info("Warming up Cloudflare session (mouse + scroll) ...")
        await page.wait_for_timeout(random.randint(2000, 3500))
        await _human_mouse(page, n=6)
        await _human_scroll(page)
        await _human_mouse(page, n=4)
        await page.wait_for_timeout(random.randint(1500, 3000))

        # ── Wait for game links ───────────────────────────────────────────────
        logger.info("Waiting for game links (up to 3 min) ...")
        game_links_visible = False
        try:
            await page.wait_for_function(
                "() => document.querySelectorAll('a[href*=\"/game-details/4/\"]').length > 0",
                timeout=180_000,
            )
            game_links_visible = True
        except Exception:
            body = await page.evaluate("() => document.body?.innerText?.slice(0, 200) || ''")
            logger.warning(f"Game links NOT visible after 3 min. Body: {body!r}")

        if game_links_visible:
            links = await page.evaluate(_GAME_LINKS_JS)
            lines = "\n".join(
                f"  - {g['text'][:60]}  EID={g['href'].split('/')[-1]}"
                for g in links[:10]
            )
            logger.success(f"READY - {len(links)} game link(s) visible:\n{lines}")
            save_game_links(links)
        else:
            logger.error("FAILED — Cloudflare is still blocking. Try again in a few minutes.")

        # Additional warmup: extra mouse moves while waiting for profile to settle
        if game_links_visible:
            await _human_mouse(page, n=3)
            await page.wait_for_timeout(random.randint(1500, 2500))

        # Disconnect Playwright — Chrome stays alive on CDP 9222 with Peach loaded.
        # The dashboard will reconnect to this same Chrome instance.
        await cdp_browser.close()  # disconnects Playwright, does NOT kill Chrome

    return game_links_visible


def main() -> None:
    success = asyncio.run(warmup())
    if success:
        print(
            "\nOK  Peach profile is warm.\n"
            "    Chrome is running in the background on CDP port 9222.\n"
            "    Start the dashboard — it will reconnect without a new CF challenge.\n"
            "    If you restart the dashboard later, Chrome stays alive automatically.\n"
        )
        sys.exit(0)
    else:
        print("\nFAILED - Cloudflare still blocking. Try again.\n")
        sys.exit(1)


if __name__ == "__main__":
    main()
