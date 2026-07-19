"""
SkyExch scraper — bxawscf.skyexchange.club (Sky Exchange white-label panel)
============================================================================
Reference: R24.py Selenium bot (user-provided) adapted for Playwright async.

Login flow (R24.py pattern, adapted for Playwright):
  1. Home page loads with login panel HIDDEN (CSS display:none).
  2. Click the visible "Login" toggle button in the header.
  3. Wait for the login panel to slide open.
  4. Fill #loginBoxLoginName / #loginBoxPassword via JS.
  5. Click #loginBoxLoginBtn — this triggers the captcha image to load.
  6. Wait for #authenticateImage / #loginBoxAuthenticateImage to load.
  7. Screenshot the captcha image element and OCR it with ddddocr.
  8. Fill #loginBoxValidCode with the recognised digits.
  9. Click submit again — logged in.
 10. Dismiss post-login popup.

Match URL pattern (confirmed from live inspection):
  /exchange/member/fullMarket?eventType=4&eventId={id}&marketId={id}
  Cricket lobby: /exchange/member/index.jsp?eventType=4

DOM extraction (R24.py selectors + live inspection):
  Fancy markets  → tr[id^="fancyBetMarket_{id}"]
    Title        → td p  (e.g. "V Kohli Runs")
    Odds         → a[id="runsInfo"] × 2  ([0]=NO/LAY  [1]=YES/BACK)
    Suspend check→ tr[id^="suspend_{id}"]  display != none → skip
  Exchange markets → classic Betfair-clone coupon tables
    Runner name  → .nation-name, .team-name
    Back / Lay   → .back-1, .lay-1  inner spans
"""

from __future__ import annotations

import asyncio
import io
import re
from pathlib import Path

from loguru import logger
from playwright.async_api import Page

from config import MANUAL_LOGIN, SESSION_PATHS, SKYEXCH_CREDS
from models import MarketOdds, RunnerOdds, SiteSnapshot
from .base import BaseScraper

# ── JS extractor — SkyExchange fancy + exchange markets ───────────────────────
# DOM confirmed by live inspection (2025):
#   Exchange: table#fullMarketBoard, table#bookMakerMarketList
#   Fancy:    table#fancyBetMarketList → tr[id^="fancyBetMarket_"]
#   Prices:   td.back-1 / td.lay-1  with   fullmarketodds="1.82" attribute
#   Runner:   td.back-1 has runner="Royal Challengers Bengaluru" attribute
_EXTRACT_JS = r"""
() => {
    const result = { markets: [] };

    // ── price helper ─────────────────────────────────────────────────────────
    // SkyExchange puts the exact decimal price in the 'fullmarketodds' attribute.
    // Fallback: first text node of the <a> inside the td (avoids mixing stake).
    function parseOdd(el) {
        if (!el) return null;
        // Best: fullmarketodds attribute (exact, no stake mixed in)
        const attr = el.getAttribute && el.getAttribute('fullmarketodds');
        if (attr) {
            const v = parseFloat(attr);
            if (!isNaN(v) && v > 0) return v;
        }
        // Fallback: first text node child of <a> inside el (skips <span>stake</span>)
        const a = el.tagName === 'A' ? el : el.querySelector('a');
        if (a) {
            for (const node of a.childNodes) {
                if (node.nodeType === 3 && node.textContent.trim()) {
                    const v = parseFloat(node.textContent.trim());
                    if (!isNaN(v) && v > 0) return v;
                }
            }
        }
        // Last resort: split on whitespace, take first token
        const t = el.textContent.trim().split(/\s+/)[0];
        const v = parseFloat(t);
        return (!isNaN(v) && v > 0) ? v : null;
    }

    // ════════════════════════════════════════════════════════════════════════
    // 1. FANCY / SESSION MARKETS
    //    table#fancyBetMarketList → tr[id^="fancyBetMarket_"]
    //    Prices via: a[id="runsInfo"] × 2  → [0]=NO/LAY  [1]=YES/BACK
    //    Text format: "34\n100"  → runs-line=34, rate=100
    // ════════════════════════════════════════════════════════════════════════
    const fancyRunners = [];

    // Use the VISIBLE fancyBetMarketList (there may be a hidden template copy)
    let fancyTbl = null;
    for (const t of document.querySelectorAll('#fancyBetMarketList, table[id="fancyBetMarketList"]')) {
        if (window.getComputedStyle(t).display !== 'none') { fancyTbl = t; break; }
    }
    const fancyRows = fancyTbl
        ? fancyTbl.querySelectorAll('tr[id^="fancyBetMarket_"]')
        : document.querySelectorAll('tr[id^="fancyBetMarket_"]');

    for (const row of fancyRows) {
        const idNum = row.id.replace(/^fancyBetMarket_/, '');

        // Skip suspended (display:block on the overlay means suspended)
        const suspEl = document.getElementById('suspend_' + idNum);
        if (suspEl) {
            const cs = window.getComputedStyle(suspEl);
            if (cs.display !== 'none') continue;
        }
        // Also skip if the fancy row itself has a suspend class
        if (row.classList.contains('suspended') || row.classList.contains('market-suspend')) continue;

        // Title: in <th> → <dl.fancy-th-layout> → <dt> → <p id="marketName">
        // (The row starts with <th>, NOT <td>, hence "td p" always fails)
        const titleEl = row.querySelector('p[id="marketName"], th p, td p, .game-name');
        const title   = titleEl ? titleEl.textContent.trim() : null;
        if (!title || title.length > 120) continue;

        // runsInfo DOM confirmed by live inspection:
        //   <a id="runsInfo">TEXT_NODE=LINE <span>RATE</span></a>
        //
        //   TEXT NODE directly in <a> = the RUNS LINE (e.g. 42 = score threshold)
        //   <span> inside <a>         = the RATE (100=evens, 90=YES fav, 110=NO fav)
        //
        //   runsInfo[0] = NO / LAY side:   line=NO threshold,  rate=NO  odds
        //   runsInfo[1] = YES / BACK side:  line=YES threshold, rate=YES odds
        //
        // We store:  back = YES LINE,  lay = NO LINE  (for cross-site comparison)
        // Rate appended to name for display: "Title [y:90/n:110]"
        const runsEls = row.querySelectorAll('a[id="runsInfo"]');
        let back = null, lay = null;
        let rateYes = null, rateNo = null;

        function parseRunsInfo(a) {
            if (!a) return { line: null, rate: null };
            // Line = first non-empty text node child of <a>
            let line = null;
            for (const node of a.childNodes) {
                if (node.nodeType === 3 && node.textContent.trim()) {
                    const v = parseFloat(node.textContent.trim());
                    if (!isNaN(v) && v >= 0) { line = v; break; }
                }
            }
            // Rate = <span> child
            const sp = a.querySelector('span');
            const rate = sp ? parseFloat(sp.textContent.trim()) : null;
            return { line, rate };
        }

        if (runsEls.length >= 2) {
            const noInfo  = parseRunsInfo(runsEls[0]);  // NO  / LAY side
            const yesInfo = parseRunsInfo(runsEls[1]);  // YES / BACK side
            lay     = noInfo.line;
            back    = yesInfo.line;
            rateNo  = noInfo.rate;
            rateYes = yesInfo.rate;
        } else {
            // Exactly one side rendered. DOM order is [0]=NO, [1]=YES, so a lone element is
            // the NO side — but it was being assigned to `back` (YES), publishing a lay line
            // as a back line and inverting every comparison the arb detector makes. We cannot
            // prove which side survived, so skip the row rather than guess a direction.
            continue;
        }

        const hasB = back !== null && !isNaN(back);
        const hasL = lay  !== null && !isNaN(lay);
        if (!hasB && !hasL) continue;

        // Append rates to name when non-trivial (helps cross-site value comparison)
        // Format: "Title [y:90/n:110]"
        let displayName = title;
        if (rateYes !== null || rateNo !== null) {
            const ry = rateYes !== null ? rateYes : '?';
            const rn = rateNo  !== null ? rateNo  : '?';
            if (ry !== 100 || rn !== 100) {
                displayName = title + ' [y:' + ry + '/n:' + rn + ']';
            }
        }

        fancyRunners.push({
            name: displayName,
            back: hasB ? back : null,
            lay:  hasL ? lay  : null,
        });
    }

    if (fancyRunners.length > 0) {
        result.markets.push({ market_name: 'Normal', runners: fancyRunners });
    }

    // ════════════════════════════════════════════════════════════════════════
    // 2. EXCHANGE MARKETS — confirmed table IDs from live inspection
    //    #fullMarketBoard    → Match Odds
    //    #bookMakerMarketList → Bookmaker
    //    Runner name: td.back-1 runner="..." attribute  (confirmed attribute)
    //    Price:       td.back-1 fullmarketodds="1.82"   (confirmed attribute)
    // ════════════════════════════════════════════════════════════════════════
    const EXCHANGE_TABLES = [
        ['fullMarketBoard',      'Match Odds'],
        ['bookMakerMarketList',  'Bookmaker'],
        ['tiedMatchMarketBoard', 'Tied Match'],
    ];

    for (const [tableId, marketName] of EXCHANGE_TABLES) {
        const table = document.getElementById(tableId);
        if (!table || window.getComputedStyle(table).display === 'none') continue;

        // Skip if the whole market is suspended (overlay visible inside the table)
        const suspOverlay = table.querySelector('[id*="suspend"],[class*="suspend"]');
        if (suspOverlay && window.getComputedStyle(suspOverlay).display !== 'none') continue;

        const runners = [];

        for (const row of table.querySelectorAll('tr')) {
            // SkyExchange runner rows have BOTH <th> (nation name) AND <td> (odds)
            // so we CANNOT use "if (th present) skip" — use runner attribute instead.
            const backTd = row.querySelector('td.back-1, td[id="back_1"]');
            if (!backTd) continue;   // Rows without a back-1 td are header/filler rows

            // Runner name: prefer 'runner' attribute on the back-1 td (confirmed in DOM)
            let name = backTd.getAttribute('runner');

            // Fallback: look for nation-name / th text in the same row
            if (!name) {
                const thEl = row.querySelector('th');
                if (thEl) name = thEl.textContent.trim().split('\n')[0].trim();
            }
            if (!name) {
                const nameEl = row.querySelector(
                    '.nation-name, .runner-name, .team-name, td.team-name'
                );
                name = nameEl ? nameEl.textContent.trim() : null;
            }

            if (!name || name.length < 2 || name.length > 80) continue;
            if (/draw|tied|tie|back|lay|min|max|suspend|%|back.all|lay.all/i.test(name)) continue;

            // Prices via fullmarketodds attribute (exact decimal, no stake mixed in)
            const layTd = row.querySelector('td.lay-1, td[id="lay_1"]');
            const back  = parseOdd(backTd);
            const lay   = parseOdd(layTd);

            if (back === null && lay === null) continue;
            runners.push({ name, back, lay });
        }

        if (runners.length > 0) {
            result.markets.push({ market_name: marketName, runners });
        }
    }

    return result;
}
"""


# ── JS extractor — SkyExch Premium Cricket (SportsBook) ─────────────────────
# Revealed by clicking #showSportsBookBtn. Container: #sportsBookWrap.
# Each market: table[id^="sportsBookMarket_"]
# Selections vary:
#   Over/Under style:  text contains "over LINE ODDS" / "under LINE ODDS"
#   Yes/No style:      text starts with "Yes ODDS" / "No ODDS"
#   Named selections:  individual cells [name] [line] [odds]
#
# Stored as:
#   name  = cleaned market name + " [o:LINE@ODDS/u:LINE@ODDS]"
#   back  = OVER/YES line-or-odds  (≈ YES/back threshold for fancy comparison)
#   lay   = UNDER/NO  line-or-odds (≈ NO/lay  threshold)
_PREMIUM_JS = r"""
() => {
    const sbWrap = document.getElementById('sportsBookWrap');
    if (!sbWrap || window.getComputedStyle(sbWrap).display === 'none')
        return { runners: [], _d: 'wrap_hidden' };

    const runners = [];
    const _d = [];

    for (const table of sbWrap.querySelectorAll('table[id^="sportsBookMarket_"]')) {
        if (window.getComputedStyle(table).display === 'none') continue;

        // ── Market name: #marketName link inside the special_bet header row ─
        const nameEl = table.querySelector('#marketName, a.to-expand');
        if (!nameEl) continue;
        const marketName = nameEl.textContent.trim().replace(/\s+/g, ' ');
        if (!marketName || marketName.length > 120) continue;

        // ── Pre-scan: look for a line value across ALL rows, including:
        //   • special_bet / colgroup-adjust rows (even if they have back-1 cells)
        //   • normal rows WITHOUT a back-1 td
        //   Player-total markets store the line (e.g. 24.5) in a header row that
        //   has class special_bet and may contain a back-1 styled td.
        let tableLineHint = null;
        const mktFirstWord = marketName.split(' ')[0].toLowerCase();
        for (const row of table.querySelectorAll('tr')) {
            if (window.getComputedStyle(row).display === 'none') continue;
            const isSpecial = row.classList.contains('special_bet') ||
                              row.classList.contains('colgroup-adjust');
            // For normal rows: only look at rows WITHOUT a back-1 (selection rows handled below)
            if (!isSpecial && row.querySelector('td.back-1')) continue;
            const rowTxt = [...row.querySelectorAll('td, th')]
                .map(el => el.textContent.trim().replace(/\s+/g, ' ')).join(' ');
            // Skip the market-name header row
            if (rowTxt.toLowerCase().includes(mktFirstWord)) continue;
            // Extract first plausible line value: decimal or integer 0.5-500
            const m = rowTxt.match(/\b(\d+(?:\.\d+)?)\b/);
            if (m) {
                const v = parseFloat(m[1]);
                if (v >= 0.5 && v <= 500) { tableLineHint = v; break; }
            }
        }

        // ── Selection rows: rows that contain td.back-1 ─────────────────────
        let overLine = null, overOdds = null;
        let underLine = null, underOdds = null;
        const selTexts = [];

        for (const row of table.querySelectorAll('tr')) {
            if (row.classList.contains('special_bet') ||
                row.classList.contains('colgroup-adjust')) continue;
            if (window.getComputedStyle(row).display === 'none') continue;

            const backTd = row.querySelector('td.back-1');
            if (!backTd) continue;

            // Odds from the <a id="info"> (or the td itself)
            const aEl  = backTd.querySelector('a[id="info"], a');
            const odds = parseFloat((aEl ? aEl : backTd).textContent.trim());
            if (isNaN(odds) || odds <= 1 || odds > 1000) continue;

            // Label: prefer the <p id="selectionName"> element (SkyExch sportsbook
            // puts "over 24.5" / "under 24.5" inside this element). Fall back to
            // scanning all non-back/lay tds so other market types still work.
            const selNameEl = row.querySelector('p[id="selectionName"]');
            const selNameTxt = selNameEl ? selNameEl.textContent.trim() : '';
            const labelTxt = selNameTxt || (
                [...row.querySelectorAll('td')]
                    .filter(td => !td.classList.contains('back-1') &&
                                  !td.classList.contains('lay-1'))
                    .map(td => td.textContent.trim())
                    .join(' ').replace(/\s+/g, ' ').trim()
            );
            selTexts.push(labelTxt.slice(0, 40) + ':' + odds);

            // Line extraction priority:
            //   1. Number in p#selectionName / label text (e.g. "over 24.5" → 24.5)
            //   2. Second number inside the back-1 cell itself (e.g. "24.5  1.85")
            //   3. Number after "over " in market name (e.g. "over 6 - SRH")
            //   4. Any plausible number in the full market name
            //   5. tableLineHint from header/special rows scanned above
            const lineFromLabel = labelTxt.match(/(\d+(?:\.\d+)?)/);
            // Check if back-1 cell contains a second number alongside the odds
            const backNums = (backTd.textContent.trim().match(/\d+(?:\.\d+)?/g) || [])
                .map(parseFloat).filter(v => !isNaN(v));
            const lineFromBackCell = backNums.find(v => v !== odds && v >= 0.5 && v <= 500);
            const lineFromMktOver = marketName.match(/over\s+(\d+(?:\.\d+)?)/i);
            const lineFromMktAny  = marketName.match(/\b(\d+(?:\.\d+)?)\b/);
            let line = null;
            if (lineFromLabel)        line = parseFloat(lineFromLabel[1]);
            else if (lineFromBackCell !== undefined) line = lineFromBackCell;
            else if (lineFromMktOver) line = parseFloat(lineFromMktOver[1]);
            else if (lineFromMktAny)  { const v = parseFloat(lineFromMktAny[1]); if (v >= 0.5 && v <= 500) line = v; }
            if (line === null && tableLineHint !== null) line = tableLineHint;

            const isOver  = /(over|yes|>)/i.test(labelTxt) ||
                            (labelTxt === '' && overOdds === null);
            const isUnder = /(under|no|<)/i.test(labelTxt) ||
                            (labelTxt === '' && overOdds !== null && underOdds === null);

            if      (isOver  && overOdds  === null) { overOdds  = odds; overLine  = line ?? 0; }
            else if (isUnder && underOdds === null) { underOdds = odds; underLine = line ?? 0; }
            else if (overOdds  === null)            { overOdds  = odds; overLine  = line ?? 0; }
            else if (underOdds === null)            { underOdds = odds; underLine = line ?? 0; }
        }

        // Debug: full market name + whether tableLineHint was used + sel summaries
        const lineNote = tableLineHint !== null ? `(hint:${tableLineHint})` : '';
        _d.push(marketName.slice(0, 40) + lineNote + ':' + selTexts.slice(0, 4).join('|'));

        if (overOdds === null && underOdds === null) continue;

        const op = overOdds  !== null ? `o:${overLine ?? '?'}@${overOdds}`   : null;
        const up = underOdds !== null ? `u:${underLine ?? '?'}@${underOdds}` : null;
        const suffix = [op, up].filter(Boolean).join('/');

        runners.push({
            name: suffix ? `${marketName} [${suffix}]` : marketName,
            back: overLine,
            lay:  underLine,
        });
    }

    return { runners, _d };
}
"""


def _ocr_captcha(png_bytes: bytes) -> str:
    """Use ddddocr to read the 4-digit numeric captcha."""
    try:
        import ddddocr  # type: ignore
        ocr = ddddocr.DdddOcr(show_ad=False)
        text = ocr.classification(png_bytes)
        logger.debug(f"[captcha] ddddocr raw: {text!r}")
        # Keep only digits
        return re.sub(r"\D", "", text)
    except Exception as exc:
        logger.warning(f"[captcha] ddddocr failed: {exc}")
        return ""


# The one definition of "this session is logged in". Was duplicated verbatim in three
# places (_login's strict check, _check_session, and a wait_for_function); the manual-login
# poll needs the same signal, and four copies of one predicate drift apart.
_LOGGED_IN_JS = r"""
() => {
    const body = (document.body && document.body.textContent || '').toLowerCase();
    return !!(
        document.querySelector(
            '.bal-amount, #accountBalance, .user-balance, '+
            '.my-account, .header-balance, #memberName'
        ) ||
        document.cookie.includes('wsid') ||
        document.cookie.includes('token') ||
        /member|lobby|cricket/i.test(location.pathname) ||
        /my account|main balance|exposure|balance\s*\d+\.\d{2}|logout/i.test(body)
    );
}
"""


class SkyExchScraper(BaseScraper):
    site_name    = "SkyExch"
    session_path = SESSION_PATHS.get("SkyExch", Path("sessions/skyexch.json"))
    selectors    = {}   # not used — we override _scrape_page

    BASE        = "https://bxawscf.skyexchange.club"
    CRICKET_URL = f"{BASE}/exchange/member/index.jsp?eventType=4"

    # _build_context() is inherited from BaseScraper — it loads sessions/skyexch.json
    # automatically if the file exists, giving us a warm session that skips login.

    # ── Login ─────────────────────────────────────────────────────────────────

    async def _login(self, page: Page) -> bool:
        """
        Log in — by hand (default) or with credentials + captcha OCR (MANUAL_LOGIN=False).

        Manual path (MANUAL_LOGIN=True)
        -------------------------------
        Load the home page, then wait for you to click Login and type your own
        credentials. Nothing below step 1 runs — no credentials, no OCR.

        Automated path (MANUAL_LOGIN=False) — the R24.py pattern adapted for Playwright
        -------------------------------------------------------------------------------
        1. Load home page and wait for it to settle.
        2. Force-show the login panel via JS + click any visible nav toggle.
        3. Fill credentials via JS nativeInput setter.
        4. Click #loginBoxLoginBtn → first submit triggers captcha image to load.
        5. Read captcha image URL from the (possibly hidden) img element,
           fetch it via browser fetch() (preserves cookies), OCR with ddddocr.
        6. Fill #loginBoxValidCode with OCR result.
        7. Click submit again → logged in.
        8. Dismiss any post-login popup.
        """
        creds = SKYEXCH_CREDS
        logger.info(f"[{self.site_name}] Loading home page ...")
        await page.goto(self.BASE, timeout=30_000, wait_until="domcontentloaded")
        await page.wait_for_timeout(3000)

        # ── Manual login: hand the keyboard to the human and stop here ─────────
        # The login panel starts hidden (CSS display:none) and opens on the nav "Login"
        # click — the same click a real user makes, so nothing needs revealing here.
        if MANUAL_LOGIN:
            ok = await self._await_manual_login(
                page,
                lambda p: p.evaluate(_LOGGED_IN_JS),
                hint="click Login in the top nav, then enter your account + captcha",
            )
            if ok:
                await self._save_session(page)   # persist it so the next start skips this
            return ok

        # ── Step 2: Show login panel ───────────────────────────────────────────
        # Strategy: try clicking a nav-level "Login" link first (not the submit
        # button), then force-show the panel as a fallback.
        await page.evaluate("""
        () => {
            // Prefer a nav/header anchor — exclude the submit button (#loginBoxLoginBtn)
            const exclude = ['loginboxloginbtn', 'loginbtnsubmit'];
            for (const el of document.querySelectorAll('a, li')) {
                const txt  = el.textContent.trim().toLowerCase();
                const id   = (el.id || '').toLowerCase();
                const disp = window.getComputedStyle(el).display;
                const vis  = window.getComputedStyle(el).visibility;
                if (txt === 'login' && disp !== 'none' && vis !== 'hidden'
                        && !exclude.some(x => id.includes(x))) {
                    el.click();
                    return 'clicked nav toggle: ' + el.tagName + '#' + el.id;
                }
            }
            // Fallback: force-show the panel
            document.querySelectorAll(
                '#loginBox,#loginForm,#topLoginBox,.login-panel,.login-wrap-box,#loginBtnForm'
            ).forEach(p => {
                p.style.display    = 'block';
                p.style.visibility = 'visible';
                p.style.opacity    = '1';
            });
            return 'force-show fallback';
        }
        """)
        await page.wait_for_timeout(1500)

        # ── Step 3: Fill credentials via JS nativeInput setter ────────────────
        filled = await page.evaluate("""
        (creds) => {
            const uEl = document.getElementById('loginBoxLoginName') ||
                        document.querySelector('input[name="username"]');
            const pEl = document.getElementById('loginBoxPassword') ||
                        document.querySelector('input[name="password"], input[type="password"]');
            if (!uEl || !pEl) return false;

            const nv = Object.getOwnPropertyDescriptor(
                window.HTMLInputElement.prototype, 'value'
            );
            nv.set.call(uEl, creds.username);
            uEl.dispatchEvent(new Event('input', { bubbles: true }));
            nv.set.call(pEl, creds.password);
            pEl.dispatchEvent(new Event('input', { bubbles: true }));
            return true;
        }
        """, {"username": creds["username"], "password": creds["password"]})

        if not filled:
            logger.warning(f"[{self.site_name}] Could not find login fields — screenshot saved")
            await page.screenshot(path=f"debug_{self.site_name}_login_no_fields.png")
            return False

        logger.info(f"[{self.site_name}] Credentials filled")

        # ── Step 4: First submit → triggers captcha image to be set up ────────
        submitted = await page.evaluate("""
        () => {
            for (const sel of [
                '#loginBoxLoginBtn', 'button.btn-login',
                'button[type="submit"]', '.login-btn', 'a.btn-submit', '#loginBtnSubmit',
            ]) {
                const el = document.querySelector(sel);
                if (el) { el.click(); return sel; }
            }
            const form = document.querySelector('#loginBoxForm, #loginForm, form.login-form');
            if (form) { form.submit(); return 'form.submit()'; }
            return null;
        }
        """)
        logger.info(f"[{self.site_name}] First submit via: {submitted}")
        await page.wait_for_timeout(3000)
        await page.screenshot(path=f"debug_{self.site_name}_after_submit1.png")

        # ── Step 5: Get captcha via browser fetch() (works even if img hidden) ─
        # The captcha img#loginBoxAuthenticateImage has its src set by JS
        # after the first submit, but the element may be display:none.
        # We fetch the image URL using browser fetch() (preserving session
        # cookies) and pass the bytes back to Python for OCR.
        captcha_found = False
        ocr_text      = ""

        cap_bytes_arr = await page.evaluate("""
        async () => {
            const img = document.getElementById('loginBoxAuthenticateImage') ||
                        document.getElementById('authenticateImage')          ||
                        document.querySelector('img[id*="auth" i][src*="verifycode"]') ||
                        document.querySelector('img[src*="verifycode"]');
            if (!img || !img.src || !img.src.includes('verifycode')) return null;

            try {
                const resp = await fetch(img.src, { credentials: 'include' });
                if (!resp.ok) return null;
                const buf  = await resp.arrayBuffer();
                return Array.from(new Uint8Array(buf));   // JSON-serialisable
            } catch (e) {
                return null;
            }
        }
        """)

        if cap_bytes_arr:
            captcha_found = True
            png_bytes = bytes(cap_bytes_arr)
            Path(f"debug_{self.site_name}_captcha.png").write_bytes(png_bytes)
            logger.info(
                f"[{self.site_name}] Captcha image fetched ({len(png_bytes)} bytes) — OCR ..."
            )
            ocr_text = _ocr_captcha(png_bytes)
            logger.info(f"[{self.site_name}] OCR result: {ocr_text!r}")
        else:
            logger.info(
                f"[{self.site_name}] No captcha image src found — "
                "may already be logged in or captcha not required"
            )

        # ── Step 6: Fill validation code ──────────────────────────────────────
        if captcha_found and ocr_text:
            filled_code = await page.evaluate("""
            (code) => {
                const inp = document.getElementById('loginBoxValidCode') ||
                            document.getElementById('validationCode')    ||
                            document.querySelector(
                                'input[name="validationCode"], input[id*="valid" i], '+
                                'input[placeholder*="code" i], input[id*="Captcha" i]'
                            );
                if (!inp) return false;
                const nv = Object.getOwnPropertyDescriptor(
                    window.HTMLInputElement.prototype, 'value'
                );
                nv.set.call(inp, code);
                inp.dispatchEvent(new Event('input', { bubbles: true }));
                return true;
            }
            """, ocr_text)
            logger.info(f"[{self.site_name}] Captcha code filled: {filled_code}")

            # ── Step 7: Second submit (with captcha code) ──────────────────────
            await page.evaluate("""
            () => {
                for (const sel of [
                    '#loginBoxLoginBtn', 'button.btn-login',
                    'button[type="submit"]', '.login-btn', 'a.btn-submit',
                ]) {
                    const el = document.querySelector(sel);
                    if (el) { el.click(); return; }
                }
            }
            """)
            logger.info(f"[{self.site_name}] Second submit (with captcha code)")
            await page.wait_for_timeout(4000)

        elif captcha_found and not ocr_text:
            logger.warning(
                f"[{self.site_name}] Captcha fetched but OCR returned empty — "
                f"check debug_{self.site_name}_captcha.png"
            )
            await page.screenshot(path=f"debug_{self.site_name}_captcha_fail.png")

        # No captcha → either already logged in, or error path
        await page.screenshot(path=f"debug_{self.site_name}_postlogin.png")
        logger.info(f"[{self.site_name}] Post-login URL: {page.url}")

        # ── Step 8: Dismiss post-login modals / news popups ───────────────────
        for close_sel in [
            ".close-btn", "[data-bs-dismiss='modal']",
            ".modal-dialog .close", "button.close",
            "#closeNews", ".news-close", ".popup-close",
            "a.close", ".modal .btn-close",
        ]:
            try:
                loc = page.locator(close_sel)
                if await loc.count() > 0:
                    await loc.first.click()
                    await page.wait_for_timeout(400)
            except Exception:
                pass
        # Aggressive cleanup: some white-labels keep a custom login overlay visible
        # even after authentication. Remove known login boxes and any element
        # that contains the prompt text to ensure the page is usable.
        try:
            await page.evaluate("""
            () => {
                const selectors = ['#loginBox', '#loginForm', '.login-panel', '.login-wrap-box', '#loginBtnForm', '.login-modal'];
                selectors.forEach(s => document.querySelectorAll(s).forEach(el => el.style.display = 'none'));
                const nodes = Array.from(document.querySelectorAll('div, section, aside'));
                for (const n of nodes) {
                    const t = (n.textContent || '').toLowerCase();
                    if (t.includes('please login to continue') || t.includes('validation code is empty') || t.includes('please login')) {
                        n.style.display = 'none';
                    }
                }
            }
            """)
        except Exception:
            pass

        # ── Check login state ─────────────────────────────────────────────────
        try:
            await page.wait_for_function(
                r"""() => !!(
                    document.querySelector('.bal-amount, #accountBalance, .user-balance, ' +
                                         '.my-account, .header-balance, #memberName') ||
                    document.cookie.includes('wsid') ||
                    document.cookie.includes('token') ||
                    /member|lobby|cricket/i.test(location.pathname) ||
                    /my account|main balance|exposure|balance\s*\d+\.\d{2}|logout/i.test(
                        (document.body && document.body.textContent || '').toLowerCase()
                    )
                )""",
                timeout=10000,
            )
        except Exception:
            pass

        # Primary (strict) check
        logged_in = await page.evaluate(_LOGGED_IN_JS)

        if not logged_in:
            # Fallback: if there is no visible login form and we're on a skyexchange
            # host, assume login likely succeeded when account UI text is present.
            fallback = await page.evaluate(r"""
            () => {
                const body = (document.body && document.body.textContent || '').toLowerCase();
                const hasLoginInputs = !!document.querySelector('input[type="password"], #loginBoxLoginName, #loginBoxPassword, #loginBoxLoginBtn');
                const cloudflare = /just a moment|non-interactive challenge|captcha/i.test(body);
                const is_sky_host = (location.hostname || '').toLowerCase().includes('skyexchange');
                const loggedInText = /my account|main balance|exposure|balance\s*\d+\.\d{2}|logout/i.test(body);
                return is_sky_host && loggedInText && !hasLoginInputs && !cloudflare;
            }
            """)
            if fallback:
                logger.success(f"[{self.site_name}] Login likely succeeded (fallback check)")
                logged_in = True

        if logged_in:
            logger.success(f"[{self.site_name}] Login confirmed")
        else:
            logger.warning(
                f"[{self.site_name}] Login state uncertain — "
                f"check debug_{self.site_name}_postlogin.png"
            )

        return logged_in

    # ── Match discovery ────────────────────────────────────────────────────────

    async def _find_match_url(self, page: Page, match_name: str) -> str | None:
        """
        Navigate to the cricket lobby and return the fullMarket URL
        for the match that best matches `match_name`.
        """
        logger.info(f"[{self.site_name}] Navigating to cricket lobby ...")
        await page.goto(self.CRICKET_URL, timeout=30_000, wait_until="domcontentloaded")
        await page.wait_for_timeout(3000)
        await page.screenshot(path=f"debug_{self.site_name}_cricket.png")

        # FIX: only use keywords ≥4 chars to avoid "rc" matching "Scorchers"
        raw_keywords = set(re.split(r"[\s/v]+", match_name.lower())) - {"v", "vs", ""}
        keywords = [k for k in raw_keywords if len(k) >= 4]
        logger.debug(f"[{self.site_name}] Match keywords: {keywords}")

        links = await page.evaluate("""
        (keywords) => {
            const kw = keywords.map(k => k.toLowerCase());
            const results = [];
            for (const a of document.querySelectorAll('a[href]')) {
                const txt  = (a.textContent || '').trim().toLowerCase();
                const href = a.href.toLowerCase();
                if (kw.some(k => txt.includes(k) || href.includes(k))) {
                    results.push({
                        text: a.textContent.trim().slice(0, 100),
                        href: a.href,
                    });
                }
            }
            return results.slice(0, 10);
        }
        """, keywords)

        if links:
            # Prefer fullMarket URLs over generic links
            full_market = [l for l in links if "fullMarket" in l["href"]]
            chosen = (full_market or links)[0]
            logger.info(
                f"[{self.site_name}] Match found: {chosen['text']!r} → {chosen['href']}"
            )
            return chosen["href"]

        logger.warning(
            f"[{self.site_name}] Match not found in cricket lobby. "
            "Provide a direct URL in config.py MATCHES['SkyExch']."
        )
        # Dump all fullMarket hrefs for debugging
        all_hrefs = await page.evaluate("""
        () => Array.from(document.querySelectorAll('a[href]'))
            .map(a => a.href).filter(h => h.includes('fullMarket') || h.includes('eventId'))
            .slice(0, 20)
        """)
        if all_hrefs:
            logger.info(f"[{self.site_name}] Available fullMarket URLs:")
            for h in all_hrefs:
                logger.info(f"  {h}")
        return None

    # ── Persistent-mode helpers (used by live_compare.py) ────────────────────

    async def _check_session(self, page: Page) -> bool:
        """
        Navigate to BASE and return True if a saved session is still valid
        (logged-in UI elements visible). Returns False if login is needed.
        """
        logger.info(f"[{self.site_name}] Checking saved session ...")
        await page.goto(self.BASE, timeout=30_000, wait_until="domcontentloaded")
        await page.wait_for_timeout(2500)
        return await page.evaluate(_LOGGED_IN_JS)

    async def _save_session(self, page: Page) -> None:
        """Persist current browser cookies/localStorage → sessions/skyexch.json."""
        sp = Path(self.session_path)
        sp.parent.mkdir(exist_ok=True)
        await page.context.storage_state(path=str(sp))
        logger.success(f"[{self.site_name}] Session saved → {sp}")

    async def _navigate_to_match(self, page: Page, url: str, match_name: str) -> None:
        """Navigate the existing logged-in session to a new match (no captcha login).

        Called when the match changes in the persistent-browser architecture.
        If the session has expired since last navigation, re-logs in automatically.
        """
        target_url = url
        if not url or url.rstrip("/") == self.BASE.rstrip("/") or "placeholder" in url.lower():
            discovered = await self._find_match_url(page, match_name)
            if not discovered:
                raise ValueError(f"[{self.site_name}] No match URL found for {match_name!r}.")
            target_url = discovered

        logger.info(f"[{self.site_name}] Navigating to new match: {target_url}")
        await page.goto(target_url, timeout=40_000, wait_until="domcontentloaded")
        await page.wait_for_timeout(3000)
        logger.info(f"[{self.site_name}] Actual URL: {page.url}")

        # Session-expired guard: only re-login when truly at the root/login page.
        # Cricket event pages (e.g. /exchange/member/cricket?eventId=...) contain BASE
        # in their URL but are NOT the home page — exclude them via "eventId" check.
        _cur = page.url
        if (self.BASE.rstrip("/") in _cur and
                "fullMarket" not in _cur and
                "eventId" not in _cur):
            logger.warning(f"[{self.site_name}] Session expired — re-logging in (browser stays alive)")
            if not await self._login(page):
                raise ValueError(f"[{self.site_name}] Re-login failed")
            await self._save_session(page)
            await page.goto(target_url, timeout=40_000, wait_until="domcontentloaded")
            await page.wait_for_timeout(3000)

        try:
            await page.wait_for_function(
                """() => {
                    const runsLinks = document.querySelectorAll('a[id="runsInfo"]');
                    if ([...runsLinks].some(a => a.textContent.trim().length > 0)) return true;
                    return document.querySelectorAll('td.back-1[fullmarketodds]').length > 0;
                }""",
                timeout=30_000,
            )
        except Exception:
            body_len = await page.evaluate("() => document.body?.innerText?.length || 0")
            if body_len > 200:
                logger.info(f"[{self.site_name}] No odds yet (prematch?) — will extract when live")
            else:
                await page.screenshot(path=f"debug_{self.site_name}_match.png")
                raise ValueError(f"[{self.site_name}] No odds after 30 s at {page.url}.")
        await page.wait_for_timeout(2000)
        logger.info(f"[{self.site_name}] New match ready")

    async def _setup_page(self, page: Page, url: str, match_name: str) -> None:
        """
        Load saved session and navigate directly to the match URL.
        Session is saved once via save_session.py and reused on every restart.
        Only re-logins if the session has expired (detected by redirect to root).
        """
        # ── Navigate to match URL (session loaded via _build_context) ──────────
        target_url = url
        if (not url
                or url.rstrip("/") == self.BASE.rstrip("/")
                or "placeholder" in url.lower()):
            discovered = await self._find_match_url(page, match_name)
            if not discovered:
                raise ValueError(
                    f"[{self.site_name}] No match URL found for {match_name!r}."
                )
            target_url = discovered

        logger.info(f"[{self.site_name}] Navigating to match: {target_url}")
        await page.goto(target_url, timeout=40_000, wait_until="domcontentloaded")
        await page.wait_for_timeout(3000)
        logger.info(f"[{self.site_name}] Actual URL: {page.url}")

        # Session-expired guard: only re-login when truly at root/login page.
        # Cricket event pages (e.g. /exchange/member/cricket?eventId=...) contain BASE
        # in their URL but are NOT the home page — exclude them via "eventId" check.
        _cur = page.url
        if (self.BASE.rstrip("/") in _cur and
                "fullMarket" not in _cur and
                "eventId" not in _cur):
            logger.warning(f"[{self.site_name}] Redirected to home — session expired mid-nav, re-logging in ...")
            await self._login(page)
            await self._save_session(page)
            await page.goto(target_url, timeout=40_000, wait_until="domcontentloaded")
            await page.wait_for_timeout(3000)

        # ── 3. Wait for odds ───────────────────────────────────────────────────
        try:
            await page.wait_for_function(
                """() => {
                    const runsLinks = document.querySelectorAll('a[id="runsInfo"]');
                    if ([...runsLinks].some(a => a.textContent.trim().length > 0)) return true;
                    return document.querySelectorAll('td.back-1[fullmarketodds]').length > 0;
                }""",
                timeout=30_000,
            )
        except Exception:
            body_len = await page.evaluate("() => document.body?.innerText?.length || 0")
            if body_len > 200:
                logger.info(f"[{self.site_name}] No odds yet (prematch?) — will extract when live")
            else:
                await page.screenshot(path=f"debug_{self.site_name}_match.png")
                raise ValueError(
                    f"[{self.site_name}] No odds after 30 s at {page.url}."
                )
        await page.wait_for_timeout(2000)

        logger.info(f"[{self.site_name}] Page ready for extraction")

    async def _extract_from_page(self, page: Page, match_name: str) -> SiteSnapshot:
        """Re-run JS extractors on the already-loaded live page (no navigation)."""

        # Fancy + exchange markets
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
        # Log a sample of Normal runner names so we can see what keys build_data() produces
        for m in markets:
            if m.market_name == "Normal":
                sample = [f"{r.name!r}(b={r.back},l={r.lay})" for r in m.runners[:8]]
                logger.debug(f"[{self.site_name}] Normal runners sample: {sample}")
        return SiteSnapshot(site=self.site_name, match_name=match_name, markets=markets)

    # ── Standard one-shot scrape (used by compare_runs.py) ───────────────────

    async def _scrape_page(self, page: Page, url: str, match_name: str) -> SiteSnapshot:
        """Full pipeline: login → navigate to match → extract markets."""
        await self._setup_page(page, url, match_name)
        result = await self._extract_from_page(page, match_name)
        if not result.markets:
            raise ValueError(
                f"[{self.site_name}] JS extractor returned 0 markets — "
                "DOM structure may have changed."
            )
        return result


# ── Second SkyExch browser — dedicated to Premium/SportsBook tab ──────────────
# Runs in its own browser process alongside SkyExchScraper.
# _setup_page  : login + navigate to match + open sportsbook tab + expand all
# _extract_from_page: only runs _PREMIUM_JS; exchange/fancy extraction skipped.
class SkyExchPremScraper(SkyExchScraper):
    site_name = "SkyExchPrem"

    async def _setup_page(self, page: Page, url: str, match_name: str) -> None:
        """Login + navigate (via parent) then lock the browser onto the Premium tab."""
        # Store URL so _extract_from_page can reload on recovery
        self._last_url        = url
        self._last_match_name = match_name
        # Parent handles: login, navigate to match URL, wait for exchange odds
        await super()._setup_page(page, url, match_name)

        # Open the sportsbook / premium tab
        try:
            clicked = await page.evaluate("""
            () => {
                const btn = document.getElementById('showSportsBookBtn') ||
                            document.getElementById('showGeniusSportsBtn');
                if (btn) { btn.click(); return btn.id; }
                return null;
            }
            """)
            if clicked:
                logger.info(f"[{self.site_name}] Premium tab opened: #{clicked}")
                # Wait for at least one market table to appear
                try:
                    await page.wait_for_function(
                        """() => {
                            const w = document.getElementById('sportsBookWrap');
                            if (!w || window.getComputedStyle(w).display === 'none')
                                return false;
                            return w.querySelectorAll(
                                'table[id^="sportsBookMarket_"]').length > 0;
                        }""",
                        timeout=12_000,
                    )
                except Exception:
                    logger.warning(
                        f"[{self.site_name}] sportsBookWrap not visible after 12 s — "
                        "will try expanding anyway"
                    )

                # Expand all collapsed market tables (row-count guard prevents
                # toggling already-open ones)
                expanded = await page.evaluate("""
                () => {
                    const wrap = document.getElementById('sportsBookWrap');
                    if (!wrap) return 0;
                    let n = 0;
                    for (const tbl of wrap.querySelectorAll(
                            'table[id^="sportsBookMarket_"]')) {
                        if (tbl.rows.length > 2) continue;   // already expanded
                        const a = tbl.querySelector('#marketName, a.to-expand');
                        if (a) { try { a.click(); n++; } catch(e) {} }
                    }
                    return n;
                }
                """)
                logger.info(f"[{self.site_name}] Markets expanded on setup: {expanded}")
                if expanded:
                    await page.wait_for_timeout(3000)   # let label cells populate (130 markets)
            else:
                logger.warning(
                    f"[{self.site_name}] #showSportsBookBtn not found — "
                    "Premium tab may already be active or absent"
                )
        except Exception as exc:
            logger.warning(
                f"[{self.site_name}] Premium tab open failed (non-fatal): {exc}"
            )

        logger.info(f"[{self.site_name}] Premium browser ready")

    async def _navigate_to_match(self, page: Page, url: str, match_name: str) -> None:
        """Navigate to a new match then re-open the Premium tab."""
        self._last_url        = url
        self._last_match_name = match_name
        # Parent handles the navigation and session-expired guard
        await super()._navigate_to_match(page, url, match_name)

        # Re-open premium tab after every match navigation
        try:
            clicked = await page.evaluate("""
            () => {
                const btn = document.getElementById('showSportsBookBtn') ||
                            document.getElementById('showGeniusSportsBtn');
                if (btn) { btn.click(); return btn.id; }
                return null;
            }
            """)
            if clicked:
                try:
                    await page.wait_for_function(
                        """() => {
                            const w = document.getElementById('sportsBookWrap');
                            if (!w || window.getComputedStyle(w).display === 'none') return false;
                            return w.querySelectorAll('table[id^="sportsBookMarket_"]').length > 0;
                        }""",
                        timeout=10_000,
                    )
                except Exception:
                    pass
                # Expand all collapsed markets
                expanded = await page.evaluate("""
                () => {
                    const wrap = document.getElementById('sportsBookWrap');
                    if (!wrap) return 0;
                    let n = 0;
                    for (const tbl of wrap.querySelectorAll('table[id^="sportsBookMarket_"]')) {
                        if (tbl.rows.length > 2) continue;
                        const a = tbl.querySelector('#marketName, a.to-expand');
                        if (a) { try { a.click(); n++; } catch(e) {} }
                    }
                    return n;
                }
                """)
                if expanded:
                    await page.wait_for_timeout(3000)
                logger.info(f"[{self.site_name}] Premium tab re-opened after match switch, expanded {expanded} markets")
            else:
                logger.warning(f"[{self.site_name}] #showSportsBookBtn not found after navigation")
        except Exception as exc:
            logger.warning(f"[{self.site_name}] Premium tab re-open failed: {exc}")

    async def _extract_from_page(self, page: Page, match_name: str) -> SiteSnapshot:
        """Re-expand any collapsed markets, then run _PREMIUM_JS only."""

        # ── Step 1: If the whole sportsbook wrap is hidden, re-click the tab ──
        # SkyExch collapses the premium section after DOM repaints / live updates.
        # Detect this and re-open before attempting extraction.
        wrap_state = await page.evaluate("""
        () => {
            const wrap = document.getElementById('sportsBookWrap');
            if (!wrap) return 'no_wrap';
            return window.getComputedStyle(wrap).display === 'none' ? 'hidden' : 'visible';
        }
        """)

        if wrap_state != 'visible':
            logger.debug(f"[{self.site_name}] sportsBookWrap {wrap_state} — re-opening tab")
            reopened = await page.evaluate("""
            () => {
                const btn = document.getElementById('showSportsBookBtn') ||
                            document.getElementById('showGeniusSportsBtn');
                if (btn) { btn.click(); return btn.id; }
                return null;
            }
            """)
            if reopened:
                # Wait for markets to appear (up to 5 s)
                try:
                    await page.wait_for_function(
                        """() => {
                            const w = document.getElementById('sportsBookWrap');
                            if (!w || window.getComputedStyle(w).display === 'none') return false;
                            return w.querySelectorAll('table[id^="sportsBookMarket_"]').length > 0;
                        }""",
                        timeout=5_000,
                    )
                except Exception:
                    pass
            else:
                logger.warning(f"[{self.site_name}] #showSportsBookBtn missing — reloading match page")
                reload_url = getattr(self, '_last_url', None)
                if reload_url:
                    await page.goto(reload_url, timeout=30_000, wait_until="domcontentloaded")
                    await page.wait_for_timeout(3000)
                    # Re-click premium tab after reload
                    reopened = await page.evaluate("""
                    () => {
                        const btn = document.getElementById('showSportsBookBtn') ||
                                    document.getElementById('showGeniusSportsBtn');
                        if (btn) { btn.click(); return btn.id; }
                        return null;
                    }
                    """)
                    if reopened:
                        try:
                            await page.wait_for_function(
                                """() => {
                                    const w = document.getElementById('sportsBookWrap');
                                    if (!w || window.getComputedStyle(w).display==='none') return false;
                                    return w.querySelectorAll('table[id^="sportsBookMarket_"]').length > 0;
                                }""",
                                timeout=8_000,
                            )
                        except Exception:
                            pass
                        # Expand all markets after reload and wait for labels to populate
                        _exp = await page.evaluate("""
                        () => {
                            const wrap = document.getElementById('sportsBookWrap');
                            if (!wrap) return 0;
                            let n = 0;
                            for (const tbl of wrap.querySelectorAll('table[id^="sportsBookMarket_"]')) {
                                if (tbl.rows.length > 2) continue;
                                const a = tbl.querySelector('#marketName, a.to-expand');
                                if (a) { try { a.click(); n++; } catch(e) {} }
                            }
                            return n;
                        }
                        """)
                        # Wait long enough for all label cells to populate (130 markets)
                        await page.wait_for_timeout(3000)
                        logger.info(f"[{self.site_name}] Premium tab re-opened after reload, expanded {_exp} markets")

        # ── Step 2: Re-expand any market table that collapsed since last poll ──
        expanded = await page.evaluate("""
        () => {
            const wrap = document.getElementById('sportsBookWrap');
            if (!wrap || window.getComputedStyle(wrap).display === 'none') return 0;
            let n = 0;
            for (const tbl of wrap.querySelectorAll('table[id^="sportsBookMarket_"]')) {
                if (tbl.rows.length > 2) continue;   // already expanded — skip
                const a = tbl.querySelector('#marketName, a.to-expand');
                if (a) { try { a.click(); n++; } catch(e) {} }
            }
            return n;
        }
        """)
        if expanded:
            # Scale wait with market count: many markets need more time to populate labels
            await asyncio.sleep(0.3)

        prem         = await page.evaluate(_PREMIUM_JS)
        prem_runners = prem.get("runners", [])
        _prem_d      = prem.get("_d", [])
        if _prem_d:
            logger.debug(f"[{self.site_name}] Premium DOM: {_prem_d}")

        markets: list[MarketOdds] = []
        if prem_runners:
            markets.append(MarketOdds(
                market_name="Premium",
                runners=[
                    RunnerOdds(name=r["name"], back=r["back"], lay=r["lay"],
                               back_size=r.get("back_size"), lay_size=r.get("lay_size"))
                    for r in prem_runners
                ],
            ))

        logger.info(
            f"[{self.site_name}] Extracted {len(markets)} markets: "
            + (", ".join(f"{m.market_name}({len(m.runners)}r)" for m in markets)
               or "none")
        )
        return SiteSnapshot(site=self.site_name, match_name=match_name, markets=markets)
