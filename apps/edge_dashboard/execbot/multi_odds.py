"""Multi-match cross-book odds reader — get SESSION quotes for ANY match (not just the feed's active
one), so the scanner can find cross-book arbs on several matches at once.

Two sources, neither of which disturbs the single-match live feed:
  * SKY  — the fancy-market JSON API (queryFancyBetMarkets by Betfair eventId), the same endpoint the
           placer's resolve_fancy already uses. Works for any match by eventId; no browser tab.
  * PEACH — the game-details tab for that match in the CDP Chrome (opened WAF-safely, one per match).
           We read its DOM directly (the live feed only extracts the ACTIVE tab, so a non-active
           match's Peach odds are invisible to it — we read them here instead).

Both are turned into live_bridge.SessionQuote objects and fed to xbook_scan.scan() unchanged, so the
collision guard + pairing logic are identical to the single-match path. Placement is NOT done here.
"""
from __future__ import annotations

import re
import time

import requests

from live_bridge import SessionQuote
from .points import inr_for_points
from .resolve import _BASE, _H

# ── STALENESS DEFENCES ────────────────────────────────────────────────────────
# A stale/insane quote fabricates a FAKE arb (see the +14.89% that was one book frozen on a settled
# over). These filters keep such quotes OUT of the scanner entirely.
SKY_MAX_AGE_S = 12.0        # drop a Sky market whose odds haven't updated in this long (frozen leg)
_LIVE_STATUS = {2, 18}      # Sky live/placeable statuses: 2 and 18 ('Open Valid') — 18 was wrongly dropped
# Peach match-odds/bookmaker sections to drop (NOT session markets). Everything else is a session.
_SKIP_SECTION = re.compile(r"match[_ ]?odds|bookmaker|tied\s*match|toss|who\s*will\s*win|winner|"
                           r"completed\s*match|to\s*win\s*(the\s*)?toss", re.I)
_RATE_LO, _RATE_HI = 1.0, 600.0     # a real session rate; outside => parse error / garbage
_LINE_LO, _LINE_HI = 0.0, 2000.0    # a real runs/handicap line; outside => parse error / garbage


def _sane(line, rate) -> bool:
    """A quote whose numbers are physically plausible for a cricket session market. Rejects a match-
    odds price misread as a rate, a decimal read as runs, etc. (fake-arb source #5)."""
    try:
        return (_LINE_LO <= float(line) <= _LINE_HI and _RATE_LO <= float(rate) <= _RATE_HI)
    except (TypeError, ValueError):
        return False


class BookFreshness:
    """Detect a FROZEN book by whether its odds are still CHANGING — NOT by edge size (a big edge from
    a live book can be real, e.g. one book slow to react to a wicket). A frozen socket keeps showing
    old prices that look live and fabricate fake arbs. Peach has no timestamps, so we track value
    changes per (match, book): a book is dropped only when it has been byte-identical for `stale_s`
    AND a PEER book changed at least `lag_s` more recently — i.e. it stopped updating while the market
    kept moving. Both books moving (even to a big gap) => both trusted. Both quiet (a lull) => both
    kept (no arb there anyway). Sky is additionally pre-filtered by its own updateDate upstream."""

    def __init__(self, stale_s: float = 18.0, lag_s: float = 8.0):
        self.stale_s = stale_s
        self.lag_s = lag_s
        self._sig: dict = {}            # (match, book) -> value signature
        self._changed: dict = {}        # (match, book) -> ts of its last change

    def fresh_quotes(self, match: str, quotes: list, now: float) -> tuple[list, list]:
        """Return (fresh_quotes, dropped_books) for one match's combined quotes."""
        by_book: dict = {}
        for q in quotes:
            by_book.setdefault(q.book, []).append(q)
        for book, qs in by_book.items():
            key = (match, book)
            sig = tuple(sorted((q.event, q.side, round(q.line, 3), round(q.rate, 3)) for q in qs))
            if self._sig.get(key) != sig:
                self._sig[key] = sig
                self._changed[key] = now
            self._changed.setdefault(key, now)
        changed = {b: self._changed[(match, b)] for b in by_book}
        freshest = max(changed.values(), default=now)
        out, dropped = [], []
        for book, qs in by_book.items():
            unchanged_for = now - changed[book]
            peer_ahead = freshest - changed[book]
            if unchanged_for > self.stale_s and peer_ahead > self.lag_s:
                dropped.append(book)        # FROZEN: static while a peer kept moving -> drop (fake source)
            else:
                out.extend(qs)
        return out, dropped


class LineStability:
    """A market whose LINE is actively MOVING is volatile — its edge is likely to collapse during Sky's
    ~5-8s match window. That is the observed cause of EVERY legging so far (2026-07-13: 6th/11th/20th-over
    markets, early/mid/late innings — all legged as the line moved after Sky matched). This gates REAL
    placement on a SETTLED line, independent of over-number (a pure end-of-innings filter missed 2 of 3).
    observe() records a market signature's line each cycle; stable() is True only if the line stayed
    within `tol` runs over `window_s` AND there are >=2 observations in that window (an unproven-new
    market is NOT stable). Detection is untouched — this only gates the money."""

    def __init__(self, window_s: float = 4.0, tol: float = 1.0):
        self.window_s = window_s
        self.tol = tol
        self._hist: dict = {}           # (match, market) -> [(ts, line)]

    def observe(self, match: str, market: str, line: float, now: float):
        h = self._hist.setdefault((match, market), [])
        h.append((now, float(line)))
        self._hist[(match, market)] = [(t, l) for t, l in h if now - t <= self.window_s * 3]

    def stable(self, match: str, market: str, now: float) -> bool:
        recent = [l for t, l in self._hist.get((match, market), []) if now - t <= self.window_s]
        if len(recent) < 2:
            return False                # not enough settled history yet -> treat as unstable (don't place)
        return (max(recent) - min(recent)) <= self.tol

    def forget(self, keep_keys):
        """Drop history for markets no longer present (keep_keys = iterable of (match, market))."""
        keep = set(keep_keys)
        for k in [k for k in self._hist if k not in keep]:
            del self._hist[k]


# EXCHANGE LIMITS learned live 2026-07-12 (queryFancyBetMarkets fields):
#   Sky fancy: per-market `min`/`max` STAKE (in Sky POINTS; pt=Rs.10) and `delayBetting` seconds — Sky
#   holds a fancy bet ~3s before it enters the queue, ON TOP of the ~5s WAITING->SUCCESS confirm, so a
#   Sky leg takes ~8s end-to-end. The arb edge must survive that long AND the equalised stake must sit
#   inside [min,max] of BOTH legs or a leg rejects (= legging). SessionQuote.size carries the MAX as an
#   INR cap so the scanner/executor size within it.
SKY_PLACE_LATENCY_S = 8.0            # ~3s delayBetting + ~5s fancy confirm (both measured)


# ── SKY: fancy markets by Betfair eventId ─────────────────────────────────────
def sky_session_quotes(betfair_event_id: str, match_label: str = "") -> list[SessionQuote]:
    """Every LIVE Sky fancy market for this event as yes+no SessionQuotes (line=runs, rate=odds).
    SessionQuote.size = the market's MAX stake as an INR cap (Sky max points -> INR)."""
    return _sky_quotes_from(sky_markets_raw(betfair_event_id))


def sky_markets_raw(betfair_event_id: str) -> list[dict]:
    try:
        r = requests.post(_BASE + "queryFancyBetMarkets",
                          headers={**_H, "Content-Type": "application/x-www-form-urlencoded"},
                          data={"eventId": str(betfair_event_id), "eventType": 4}, timeout=12)
        return r.json().get("fancyBetMarkets", [])
    except Exception:
        return []


def _sky_quotes_from(markets: list[dict], max_age_s: float = SKY_MAX_AGE_S,
                     now_ms: float | None = None) -> list[SessionQuote]:
    """Live Sky fancy quotes, with STALE + INSANE ones dropped. FRESHNESS: Sky stamps each market with
    `updateDate` (ms) — if its odds haven't updated in max_age_s, the leg is frozen (fake-arb source
    #1) and we skip it. This is the precise, per-market freshness the raw feed can't give for Peach."""
    now_ms = time.time() * 1000.0 if now_ms is None else now_ms
    out: list[SessionQuote] = []
    for m in markets:
        if m.get("status") not in _LIVE_STATUS:        # live/priced markets (2 AND 18='Open Valid')
            continue
        upd = m.get("updateDate") or m.get("oddsSettingUpdateDate")
        # The updateDate freshness catches a FROZEN status-2 market (was repricing, stopped). But
        # status-18 ('Open Valid') markets are STANDING — they legitimately don't re-stamp updateDate
        # for minutes/hours, so this check wrongly dropped all of them. Apply it only to status 2;
        # rely on BookFreshness + the placement re-read to guard the standing (18) ones.
        if m.get("status") == 2 and upd is not None and (now_ms - float(upd)) / 1000.0 > max_age_s:
            continue                                   # STALE status-2: odds frozen -> would be a fake edge
        name = (m.get("marketName") or "").strip()
        ry, rn = m.get("runsYes"), m.get("runsNo")
        oy, on = m.get("oddsYes"), m.get("oddsNo")
        mx = m.get("max")
        cap = inr_for_points("SkyExch", float(mx)) if mx is not None else None   # points -> INR
        if ry is not None and oy is not None and _sane(ry, oy):
            out.append(SessionQuote(name, float(ry), "yes", float(oy), book="SkyExch", size=cap))
        if rn is not None and on is not None and _sane(rn, on):
            out.append(SessionQuote(name, float(rn), "no", float(on), book="SkyExch", size=cap))
    return out


def sky_market_limits(betfair_event_id: str) -> list[dict]:
    """Per live market: {name, min_inr, max_inr, delay_s} — the stake bounds + Sky's bet delay."""
    out = []
    for m in sky_markets_raw(betfair_event_id):
        if m.get("status") not in _LIVE_STATUS:
            continue
        mn, mx = m.get("min"), m.get("max")
        out.append({"name": (m.get("marketName") or "").strip(),
                    "min_inr": inr_for_points("SkyExch", float(mn)) if mn is not None else None,
                    "max_inr": inr_for_points("SkyExch", float(mx)) if mx is not None else None,
                    "delay_s": m.get("delayBetting")})
    return out


# ── PEACH: read the match's game-details tab DOM ──────────────────────────────
# Mirror the odds_dashboard Peach scraper's extraction (scrapers/peach.py::_EXTRACT_JS): iterate
# `.game-market` containers (name from `.market-title span`), and per `.market-row` read the
# `.market-odd-box.back` (Yes) and `.market-odd-box.lay` (No) cells. Each cell's numbers are
# [line, rate]; rate is the LAST number when it's a distinct value in [5,300], else 100. This is what
# separates a SESSION market ("62\n90" -> line 62, rate 90) from an exchange match-odds price
# ("1.98" -> line 1.98, rate 100). We keep only rows whose runner carries a real session rate.
_PEACH_MARKETS_JS = r"""() => {
  const out = [];
  const val = (box) => {
    if (!box) return {v:null, rate:100};
    const nums = [];
    const w = document.createTreeWalker(box, NodeFilter.SHOW_TEXT);
    let n; while ((n = w.nextNode())) { const t=n.textContent.trim();
      if (!t || t==='-') continue; const x=parseFloat(t); if (!isNaN(x)&&isFinite(x)) nums.push(x); }
    if (!nums.length) return {v:null, rate:100};
    const last = nums[nums.length-1];
    const rate = (nums.length>1 && last!==nums[0] && last>=5 && last<=300) ? last : 100;
    return {v:nums[0], rate};
  };
  for (const gm of document.querySelectorAll('.game-market')) {
    const t = gm.querySelector('.market-title span');
    const market = t ? t.textContent.trim() : '';
    if (!market) continue;
    // per-market MAX stake (Peach POINTS): a 'Max: N' limit row inside the game-market
    let gmMax = null;
    for (const lr of gm.querySelectorAll('.market-row')) {
      const ln = lr.querySelector('.market-nation-name');
      const mm = ((ln ? ln.textContent : '') || '').match(/max[:\s]*([\d,]+(?:\.\d+)?)/i);
      if (mm) { const v = parseFloat(mm[1].replace(/,/g,'')); if (v>0) { gmMax=v; break; } }
    }
    for (const row of gm.querySelectorAll('.market-row')) {
      const nm = row.querySelector('.market-nation-name');
      const runner = nm ? nm.textContent.trim() : '';
      if (!runner || /max:|min:|ball\s+running/i.test(runner)) continue;
      const b = val(row.querySelector('.market-odd-box.back'));
      const l = val(row.querySelector('.market-odd-box.lay'));
      if (b.v===null && l.v===null) continue;
      out.push({market, runner, yes_line:b.v, yes_rate:b.rate, no_line:l.v, no_rate:l.rate, max:gmMax});
    }
  }
  return out;
}"""


def peach_quotes_from_rows(rows: list[dict]) -> list[SessionQuote]:
    """Turn the JS market rows into SessionQuotes, keeping only SESSION markets (a real fancy rate on
    at least one side; a pure match-odds price has rate==100 on both and is dropped). The market name
    used for cross-book matching is the runner name when the market has per-runner session lines (the
    fancy structure), else the market title."""
    out: list[SessionQuote] = []
    for r in rows or []:
        # Drop by SECTION, not by rate: a match-odds/bookmaker section is not a session market, but an
        # even-money over/under session market is legitimately rate 100 — the old `rate==100` drop threw
        # those away (exactly the over-markets that overlap with Sky). Skip only the match-odds sections.
        if _SKIP_SECTION.search(r.get("market") or ""):
            continue
        yr, nr = r.get("yes_rate") or 100.0, r.get("no_rate") or 100.0
        name = (r.get("runner") or r.get("market") or "").strip()
        # strip a trailing "(90/110)" rate tag the scraper appends to some runner names
        name = name.split("(")[0].strip() if name else name
        if not name:
            continue
        mx = r.get("max")
        cap = inr_for_points("Peach", float(mx)) if mx is not None else None   # Peach points -> INR
        yl, nl = r.get("yes_line"), r.get("no_line")
        if yl is not None and _sane(yl, yr):          # drop garbage (a match-odds price misread etc.)
            out.append(SessionQuote(name, float(yl), "yes", float(yr), book="Peach", size=cap))
        if nl is not None and _sane(nl, nr):
            out.append(SessionQuote(name, float(nl), "no", float(nr), book="Peach", size=cap))
    return out


async def peach_session_quotes(page) -> list[SessionQuote]:
    """Read the given Peach game-details page's session markets (no navigation — read-only)."""
    try:
        rows = await page.evaluate(_PEACH_MARKETS_JS)
    except Exception:
        return []
    return peach_quotes_from_rows(rows)
