"""ID resolution — turn an arb leg (line + side) into the marketId/selectionId a placement needs.

The odds feed carries lines and prices but NOT SkyExch's placement ids. Those are fetched live from
SkyExch's own query endpoints (cookieless GET/POST, the same ones size_feed hits), matched by line.

STATUS (2026-07-12):
  * SESSION (fancy) leg — FULLY RESOLVED here. queryFancyBetMarkets gives marketId + marketType +
    the line (runsYes/runsNo). Everything fancyBet needs.
  * PREMIUM (sportsbook) leg — marketId + the sportsbook-internal eventId RESOLVED here
    (querySportsBookEvent: the market `id` is the placement marketId; top-level `eventId` is the
    sportsbook eventId; apiSiteSpecifier.total is the line). The one field NOT in any REST response
    is `selectionId` (and live odds) — those render from a websocket/DOM push. resolve_sportsbook
    returns everything except selectionId and marks it, so the engine will not place a premium leg
    until that last source is wired (DOM attribute or WS). See _SELECTION_TODO.
"""
from __future__ import annotations

import json
import re as _re
import requests

_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
       "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36")
_BASE = "https://bxawscf.skyexchange.club/exchange/member/playerService/"
_H = {"User-Agent": _UA, "Accept": "application/json, text/plain, */*",
      "Referer": "https://bxawscf.skyexchange.club/"}

_SELECTION_TODO = ("premium selectionId not yet sourced — it is not in querySportsBookEvent (REST); "
                   "it renders from a websocket/DOM push. Wire that before placing premium legs.")


def _near(a, b, tol=0.01):
    try:
        return abs(float(a) - float(b)) <= tol
    except (TypeError, ValueError):
        return False


def resolve_fancy(betfair_event_id: str, line: float, side: str,
                  market_name_hint: str = "") -> dict | None:
    """Session leg -> {market_id, market_type, betfair_event_id}. None if no open market matches.

    Match on the LINE (runsYes for a back/yes leg, runsNo for a lay/no leg) among OPEN markets
    (status==2), optionally narrowed by tokens shared with the market name. The line is the strong,
    unambiguous key; the name hint only disambiguates two markets sharing a line.
    """
    try:
        r = requests.post(_BASE + "queryFancyBetMarkets",
                          headers={**_H, "Content-Type": "application/x-www-form-urlencoded"},
                          data={"eventId": str(betfair_event_id), "eventType": 4}, timeout=10)
        markets = r.json().get("fancyBetMarkets", [])
    except Exception:
        return None
    is_yes = side in ("yes", "back", "over")
    hint = set(t for t in (market_name_hint or "").lower().split() if len(t) >= 2)
    best = None
    for m in markets:
        if m.get("status") != 2:                      # only live, priced markets
            continue
        runs = m.get("runsYes") if is_yes else m.get("runsNo")
        if not _near(runs, line, tol=0.5):
            continue
        score = len(hint & set((m.get("marketName", "") or "").lower().split())) if hint else 0
        if best is None or score > best[0]:
            best = (score, m)
    if best is None:
        return None
    m = best[1]
    return {"market_id": m["marketId"], "market_type": int(m.get("marketType", 1)),
            "betfair_event_id": int(betfair_event_id),
            "rate": m.get("oddsYes") if is_yes else m.get("oddsNo")}


def resolve_sportsbook(betfair_event_id: str, line: float,
                       market_name_hint: str = "") -> dict | None:
    """Premium leg -> {market_id, sb_event_id, betfair_event_id, line, market_name}. selection_id is
    NOT set here (see _SELECTION_TODO); the engine must refuse a premium placement until it is.
    """
    try:
        r = requests.get(_BASE + "querySportsBookEvent", headers=_H,
                         params={"eventId": str(betfair_event_id), "eventType": 4, "apiSiteType": 2},
                         timeout=10)
        body = r.json()
    except Exception:
        return None
    sb_event_id = body.get("eventId")
    hint = set(t for t in (market_name_hint or "").lower().split() if len(t) >= 2)
    best = None
    for m in body.get("sportsBookMarket", []):
        if m.get("apiSiteStatus") != "ACTIVE":
            continue
        try:
            spec = json.loads(m.get("apiSiteSpecifier") or "{}")
        except Exception:
            spec = {}
        total = spec.get("total")
        if total is None or not _near(total, line, tol=0.01):
            continue
        score = len(hint & set((m.get("marketName", "") or "").lower().split())) if hint else 0
        if best is None or score > best[0]:
            best = (score, m)
    if best is None:
        return None
    m = best[1]
    return {"market_id": m["id"], "sb_event_id": int(sb_event_id),
            "betfair_event_id": int(betfair_event_id),
            "line": line, "market_name": m.get("marketName", ""),
            "selection_id": None, "selection_note": _SELECTION_TODO}


# ── premium selectionId — read from the rendered sportsbook DOM ────────────────
# The selectionId (and live odds) are in NO REST response; they render in the DOM. The selection
# ROW id is `sportsBookSelection_2_<sbEventId>_<marketId>_<selectionId>`, with a #selectionName like
# "over 9.5" and the odds in td.back-1 a#info. `page` is an authenticated SkyExch premium page
# (the same one the execbot uses to POST placements), locked on the match with the sportsbook tab
# open. Returns everything a sportsBookBet needs for the leg, or None if no live selection matches.
_SEL_ROW_JS = r"""(args) => {
    const wantLine = args.line, wantSide = args.side;   // side: 'over' | 'under'
    const near = (a, b) => Math.abs(parseFloat(a) - parseFloat(b)) <= 0.01;
    for (const r of document.querySelectorAll('tr[id^="sportsBookSelection_"]')) {
        const nm = ((r.querySelector('#selectionName, p[id="selectionName"], .name')||{}).textContent||'')
                     .trim().toLowerCase();
        const m = nm.match(/^(over|under)\s+([\d.]+)/);
        if (!m) continue;
        if (m[1] !== wantSide) continue;
        if (!near(m[2], wantLine)) continue;
        const a = r.querySelector('td.back-1 a, td[class*="back"] a');
        const odds = a ? parseFloat(a.textContent.trim()) : null;
        if (!odds || odds <= 1) continue;                 // suspended / no price
        const parts = r.id.split('_');                    // ..._<sbEventId>_<marketId>_<selectionId>
        return {sb_event_id: parts[2], market_id: parts[3], selection_id: parts[4],
                odds: odds, selName: nm};
    }
    return null;
};"""


_TOM_CAT = "https://oddsapi.tomexch.me/listMarketCatalogue"
_TOM_H = {"User-Agent": _UA, "Accept": "application/json, text/plain, */*",
          "Content-Type": "application/json", "Origin": "https://www.tomexch.com",
          "Referer": "https://www.tomexch.com/"}


def tom_catalogue(event_id: str) -> list:
    """Tom's Betfair-style market catalogue for an event (cookieless via oddsapi — NOT the
    Cloudflare-gated betapi). Each market: marketId '1.xxx', marketName, description.marketType,
    lineMarket flag, runners [{runnerName, selectionId, sortPriority}]."""
    try:
        body = {"filter": {"eventIds": [str(event_id)]},
                "marketProjection": ["MARKET_DESCRIPTION", "RUNNER_DESCRIPTION"],
                "sort": "MAXIMUM_TRADED", "maxResults": 200}
        r = requests.post(_TOM_CAT, headers=_TOM_H, json=body, timeout=10)
        d = r.json()
        return d if isinstance(d, list) else []
    except Exception:
        return []


def resolve_tom(event_id: str, side: str, line: float, market_name_hint: str = "") -> dict | None:
    """Tom leg -> {market_id:'1.xxx', selection_id:int, market_type, line_market} or None.

    Matches a market by tokens shared with the arb market name (and the line, when the market name
    carries one), then a runner by side. Runner matching (best-effort; CALIBRATE on a live line
    market before trusting for real money): over/back/yes -> a runner whose name has 'over' or the
    higher sortPriority; under/lay/no -> 'under'; a team name matches directly. LINE markets have a
    2% winnings commission — the detector must already have discounted them."""
    cat = tom_catalogue(event_id)
    if not cat:
        return None
    # Include DIGIT tokens (even 2-char like '20'/'50') — the over-count distinguishes '20 Overs Line'
    # from '50 Overs Line', and it's a short number the >=3 filter would otherwise drop.
    hint = set(t for t in (market_name_hint or "").lower().split() if len(t) >= 3 or t.isdigit())
    want_over = side in ("over", "back", "yes")

    best, best_score = None, -1
    for m in cat:
        if str(m.get("marketStatus", "OPEN")).upper() != "OPEN":
            continue
        name = (m.get("marketName", "") or "").lower()
        score = len(hint & set(name.split())) if hint else 0
        # if the market name carries a line, prefer one matching `line`
        mnums = [float(x) for x in _re.findall(r"\d+\.?\d*", name)]
        if any(_near(x, line, tol=0.5) for x in mnums):
            score += 2
        if score > best_score:
            best, best_score = m, score
    if best is None:
        return None
    runners = best.get("runners", []) or []
    sel = None
    for rr in runners:                                    # football-style Over/Under (2 named runners)
        rn = (rr.get("runnerName", "") or "").lower()
        if want_over and ("over" in rn or "yes" in rn):
            sel = rr; break
        if (not want_over) and ("under" in rn or "no" in rn):
            sel = rr; break
    if sel is None and len(runners) == 2:                 # 2-runner: sortPriority 1 = over/back side
        sel = runners[0] if want_over else runners[1]
    if sel is None and len(runners) == 1:
        # CRICKET line market ('N Overs Line'): a SINGLE 'Total Runs' runner. Over=BACK, Under=LAY
        # (the placer's build_order maps side over/back->BACK, under/lay->LAY). IMPORTANT: on these
        # markets the place-orders `price` field is the RUNS HANDICAP (the line total), NOT decimal
        # odds — the caller must pass the line as the price. Validate before going live on line markets.
        sel = runners[0]
    if sel is None:
        return None
    return {"market_id": str(best.get("marketId")), "selection_id": int(sel.get("selectionId")),
            "market_type": best.get("description", {}).get("marketType"),
            "line_market": bool(best.get("lineMarket")),
            "single_runner_line": len(runners) == 1}


async def resolve_sportsbook_selection(page, betfair_event_id: str, line: float, side: str) -> dict | None:
    """Async: read the premium DOM for the selection matching `side` ('over'/'under') at `line`.
    Returns {sb_event_id, market_id, selection_id, betfair_event_id, odds} or None."""
    want = "over" if side in ("over", "yes", "back") else "under"
    try:
        hit = await page.evaluate(_SEL_ROW_JS, {"line": float(line), "side": want})
    except Exception:
        return None
    if not hit or not hit.get("selection_id"):
        return None
    return {"sb_event_id": int(hit["sb_event_id"]), "market_id": str(hit["market_id"]),
            "selection_id": int(hit["selection_id"]), "betfair_event_id": int(betfair_event_id),
            "odds": float(hit["odds"])}
