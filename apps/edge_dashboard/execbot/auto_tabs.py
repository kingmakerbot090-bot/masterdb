"""Tab-manager for the ALWAYS-ON cross-book capture. Keeps a Peach game-details tab open for every
match live on BOTH books — Sky (has status-2 'bettable' fancy markets) AND Peach (in the game-links
cache). The rediscovering multi_run loop then watches whatever tabs exist, so together they form a
standing system: matches roll in as they go live, out as they end.

Discipline learned the hard way:
  * ONLY manage tabs THIS process opened (tracked in `mine`). Never close the odds_dashboard scraper's
    own keep-alive tab — it reopens it, and we'd churn (WAF risk). We just add alongside it.
  * CAP concurrent match tabs (CDP degrades with clutter -> the 'Peach live session timed out' hangs).
    Keep the CAP best (most status-2 markets = deepest overlap) matches.
  * WAF-safe opens via the scraper's _setup_page (SPA pushState, never a raw home GET); throttled +
    aborts on any 403. Close stray /home tabs (a WAF/degradation source).
  * Respect the kill switch — a halted system stops opening tabs too.

Run from anywhere:  python -m execbot.auto_tabs   (needs the Peach keep-alive Chrome on :9222)
"""
from __future__ import annotations

import asyncio
import json
import re
import sys
import time
from pathlib import Path

# scrapers.peach lives in the sibling odds_dashboard app — add it to the path for the WAF-safe open.
_ODDS = Path(__file__).resolve().parents[2] / "odds_dashboard"
if str(_ODDS) not in sys.path:
    sys.path.insert(0, str(_ODDS))

from playwright.async_api import async_playwright
from .multi_odds import sky_session_quotes
from . import rails

try:
    from cricketlib.paths import STATE, LIVE
except Exception:                                  # pragma: no cover
    STATE = Path(__file__).resolve().parents[4] / "state"
    LIVE = Path(__file__).resolve().parents[4] / "data" / "live"

_CDP = "http://127.0.0.1:9222"
_GAME_LINKS = STATE / "peach_game_links.json"
_LIVE_ODDS = LIVE / "live_odds.json"
_LOG = STATE / "auto_tabs.jsonl"

CAP = 2                 # max concurrent match tabs (CDP-load guard; raise as CDP stability allows)
MIN_SESSION = 2         # a match needs >= this many FRESH Sky session quotes (yes+no = 2 per market)
RESCAN_S = 90.0         # seconds between discovery passes
OPEN_SPACING_S = 6.0    # space out Peach opens (home-GET WAF spacing)


def _norm(s: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"[^a-z0-9 ]", " ", (s or "").lower())).strip()


def _eid_of(url: str) -> str | None:
    m = re.search(r"/game-details/4/(\d+)", url or "")
    return m.group(1) if m else None


def _log(rec: dict):
    rec["ts"] = round(time.time(), 1)
    try:
        with _LOG.open("a", encoding="utf-8") as f:
            f.write(json.dumps(rec, separators=(",", ":")) + "\n")
    except Exception:
        pass


def candidates() -> list[tuple[str, str, str]]:
    """[(name, peach_eid, sky_eid)] for matches present in BOTH caches (Peach game-links + Sky
    matches_meta), matched by normalised name."""
    name2peach: dict = {}
    try:
        for l in json.loads(_GAME_LINKS.read_text(encoding="utf-8")).get("links", []):
            eid = _eid_of(l.get("href", ""))
            if eid:
                nm = l.get("text", "").split(" / ")[0].strip()
                name2peach[_norm(nm)] = (eid, nm)
    except Exception:
        pass
    out = []
    try:
        for m in (json.loads(_LIVE_ODDS.read_text(encoding="utf-8")).get("matches_meta") or []):
            k = _norm(m.get("name", ""))
            if k in name2peach and m.get("eid"):
                peid, nm = name2peach[k]
                out.append((nm, peid, str(m["eid"])))
    except Exception:
        pass
    return out


def sky_live_count(sky_eid: str, label: str = "") -> int:
    """Count of FRESH, PRICED Sky SESSION quotes — the REAL cross-book-arb liveness signal. Raw
    status-2 count is a false positive: a PRE-MATCH event opens dozens of unpriced player-prop
    'Open Valid' markets (status 2, oddsYes=None) that yield NO session quote (seen 2026-07-13: Eng v
    India / WI v NZ showed 77-81 status-2 but 0 session quotes — they open tomorrow). Parsed session
    quotes only count an actually in-play match."""
    try:
        return len(sky_session_quotes(sky_eid, label))
    except Exception:
        return 0


def scout() -> list[dict]:
    """Rank every both-book candidate by REAL live cross-book potential (fresh Sky session-quote depth).
    Read-only, no browser — pure Sky API + caches. Returns rows newest-first; also prints a table. The
    label separates LIVE-DEEP / LIVE-thin / PRE-MATCH (unpriced markets, opens later) / dead-settled."""
    from .multi_odds import sky_markets_raw
    from collections import Counter
    rows = []
    for nm, pe, se in candidates():
        try:
            st = Counter(m.get("status") for m in sky_markets_raw(se))
        except Exception:
            st = Counter()
        sess = sky_live_count(se, nm)
        if sess >= 20:
            label = "LIVE-DEEP"
        elif sess > 0:
            label = "LIVE-thin"
        elif st.get(2, 0) > 5 and st.get(1, 0) > 20:
            label = "PRE-MATCH"
        else:
            label = "dead/settled"
        rows.append({"name": nm, "peach_eid": pe, "sky_eid": se, "session_quotes": sess,
                     "status2": st.get(2, 0), "status18": st.get(18, 0), "label": label})
    rows.sort(key=lambda r: -r["session_quotes"])
    print("=== MATCH SCOUT (both-book candidates, ranked by live Sky session-quote depth) ===", flush=True)
    for r in rows:
        print(f"  {r['label']:13} {r['name']:<42} session_q={r['session_quotes']:3} "
              f"(s2={r['status2']} s18={r['status18']})  peach={r['peach_eid']}", flush=True)
    live = [r for r in rows if r["session_quotes"] > 0]
    print(f"\n  live-on-both NOW: {len(live)} "
          f"({', '.join(r['name'] for r in live) or 'none — waiting for a match to go in-play'})", flush=True)
    return rows


class _NoStealth:
    async def apply_stealth_async(self, page):
        return


async def _open_tab(ctx, origin: str, name: str, eid: str) -> bool:
    """WAF-safe open of a Peach game-details tab (scraper _setup_page: SPA pushState). True if it
    landed on the game-details page with markets."""
    import scrapers.peach as peach_mod
    from scrapers.peach import PeachScraper
    peach_mod.BASE_URL = origin
    page = await ctx.new_page()
    try:
        await _NoStealth().apply_stealth_async(page)
    except Exception:
        pass
    url = f"{origin}/game-details/4/{eid}"
    try:
        await asyncio.wait_for(PeachScraper()._setup_page(page, url, name), timeout=150)
        if "/game-details/" in (page.url or ""):
            return True
        try:
            await page.close()
        except Exception:
            pass
        return False
    except Exception as e:
        es = repr(e)
        _log({"kind": "open_fail", "name": name, "eid": eid, "err": es[:120]})
        try:
            await page.close()
        except Exception:
            pass
        return False


async def run():
    pw = await async_playwright().start()
    browser = await pw.chromium.connect_over_cdp(_CDP)
    ctx = browser.contexts[0]
    origin = ""
    for p in ctx.pages:
        if "allpanelexch9" in (p.url or ""):
            origin = (p.url or "").split("/game-details/")[0].split("/home")[0].rstrip("/")
            break
    if not origin:
        print("[auto_tabs] no authed Peach origin (is the keep-alive Chrome logged in?) — exiting.")
        return
    print(f"[auto_tabs] origin={origin} CAP={CAP} rescan={RESCAN_S}s. Kill: touch {rails._KILL_FILE}", flush=True)

    mine: dict = {}          # eid -> page objects THIS process opened (only these do we ever close)
    while True:
        if rails.kill_engaged():
            print("[auto_tabs] KILL engaged — stopping tab management.", flush=True)
            break
        # rank candidates by Sky-live depth; keep the CAP deepest live-on-both matches
        ranked = sorted(((sky_live_count(se, nm), nm, pe, se) for nm, pe, se in candidates()),
                        key=lambda x: -x[0])
        live = [(nm, pe, se, n) for (n, nm, pe, se) in ranked if n >= MIN_SESSION][:CAP]
        want = {pe for _, pe, _, _ in live}
        open_now = {_eid_of(p.url): p for p in ctx.pages if "/game-details/" in (p.url or "")}

        # close ONLY our own tabs whose match dropped out of the live set (never the scraper's)
        for eid in list(mine):
            if eid not in want:
                pg = mine.pop(eid)
                try:
                    await pg.close()
                    _log({"kind": "close", "eid": eid})
                except Exception:
                    pass
        # close stray /home tabs (WAF/degradation hygiene)
        for p in ctx.pages:
            if (p.url or "").rstrip("/").endswith("/home"):
                try:
                    await p.close()
                except Exception:
                    pass
        # open missing live-on-both matches, throttled, under CAP
        for nm, pe, se, n in live:
            if pe in open_now or pe in mine:
                continue
            if len([p for p in ctx.pages if "/game-details/" in (p.url or "")]) >= CAP + 1:
                break                                       # +1 tolerance for the scraper's own tab
            print(f"[auto_tabs] opening {nm!r} (peach {pe}, {n} fresh Sky session quotes) ...", flush=True)
            ok = await _open_tab(ctx, origin, nm, pe)
            if ok:
                mine[pe] = next((p for p in ctx.pages if _eid_of(p.url) == pe), None)
                _log({"kind": "open", "name": nm, "eid": pe, "sky_s2": n})
            await asyncio.sleep(OPEN_SPACING_S)

        held = [nm for nm, pe, se, n in live]
        print(f"  [{time.strftime('%H:%M:%S')}] live-on-both: {held or '(none)'}", flush=True)
        _log({"kind": "pass", "live": held})
        await asyncio.sleep(RESCAN_S)


if __name__ == "__main__":
    import argparse
    ap = argparse.ArgumentParser(description="Peach tab-manager for the always-on cross-book capture.")
    ap.add_argument("--scout", action="store_true",
                    help="print the ranked live-match landscape (read-only, no browser) and exit")
    a = ap.parse_args()
    if a.scout:
        scout()
    else:
        asyncio.run(run())
