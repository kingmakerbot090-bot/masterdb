"""
hedge_engine.py — Premium ↔ session/fancy cross-format edge detection.

A fancy/session side quoted at a *rate* is decimal odds in disguise:
    decimal = 1 + rate/100        # 90 -> 1.90, 100 -> 2.00, 110 -> 2.10
Premium markets are already decimal (1.83…). Once both are decimal, a
Premium-vs-session position is standard two-book arbitrage — PROVIDED the two
bets cover complementary, mutually-exclusive integer-run outcomes:

    Premium OVER  L  ↔  session NO  at ceil(L)
    Premium UNDER L  ↔  session YES at floor(L)

Clean complement -> 'arb' (lock). Further out -> 'middle' (can win both).
Short of it -> 'gap' (dead zone, skipped). +EV only when implied probs sum < 1.
"""
from __future__ import annotations

import math
import re
from dataclasses import dataclass
from typing import Literal, Optional


def match_started(score: str, overs: str = "") -> bool:
    """True once the innings is underway (overs/balls bowled > 0).

    Reads the OVERS field first ("7.4/20 Ov") and only falls back to the score string. The
    over count lives in `overs`; a score like "Ireland 61/3" carries no decimal at all, so
    scanning the score alone silently returned False forever — arb detection looked alive
    while being completely dead. Scanning the score also matches the first decimal ANYWHERE
    in it, so a stray run-rate ("CRR 8.5") could switch detection on pre-match.

    Caveat, stated rather than pretended away: at an innings break the overs field typically
    still reads "20.0", so this returns True there despite the docstring's old claim. Stale
    opening-line suppression for the 2nd innings therefore does NOT rely on this function.
    """
    for src in (overs or "", score or ""):
        m = re.search(r"(\d+)\.(\d+)", src)
        if m:
            return int(m.group(1)) > 0 or int(m.group(2)) > 0
    return False


def session_rate_to_decimal(rate: float) -> float:
    return 1.0 + (rate / 100.0)


def implied_prob(decimal_odds: float) -> float:
    return (1.0 / decimal_odds) if decimal_odds and decimal_odds > 0 else float("inf")


# Plausibility bounds. A misscraped price (a decimal read off the wrong element, a rate with a
# dropped digit) produces a monstrous edge that looks like the best arb of the day. Over 10,548
# real premium quotes the observed range is 1.02 - 7.60, so 15.0 rejects nothing genuine.
# A quote outside these bounds is bad data, not an opportunity.
MIN_DECIMAL = 1.01
MAX_DECIMAL = 15.0
MAX_SESSION_RATE = 500.0
# No real arb on these books has ever exceeded ~15%. Anything above this is a scraping artifact
# (typically one book's quote frozen while the other moved). Reject rather than surface.
MAX_EDGE_PCT = 25.0


def _plausible_decimal(d) -> bool:
    try:
        return d is not None and MIN_DECIMAL <= float(d) <= MAX_DECIMAL
    except (TypeError, ValueError):
        return False


@dataclass(frozen=True)
class PremiumQuote:
    event: str
    line: float
    side: Literal["over", "under"]
    decimal: float
    book: str = "SkyExch(Prem)"
    # Max fillable stake on THIS side (book's max-bet cap / exposed liquidity).
    # None = the book does not publish a size for this market (the common case).
    size: Optional[float] = None


@dataclass(frozen=True)
class SessionQuote:
    event: str
    line: float
    side: Literal["yes", "no"]       # yes = back (runs > line); no = lay (runs < line)
    rate: float
    book: str = "SkyExch"
    # Max fillable stake on THIS side (book's max-bet cap / exposed liquidity).
    # None = the book does not publish a size for this market (the common case).
    size: Optional[float] = None

    @property
    def decimal(self) -> float:
        return session_rate_to_decimal(self.rate)


@dataclass
class Hedge:
    event: str
    premium: PremiumQuote
    session: SessionQuote
    kind: Literal["arb", "middle", "gap"]
    combined_implied: float
    edge_pct: float

    def max_fillable_stake(self) -> Optional[float]:
        """Largest stake this arb can be sized to: the size-capped min across its two
        legs. Returns None when EITHER leg's size is unknown — an unknown leg could be
        the binding (smaller) cap, so any number would be a guess. Only when BOTH legs
        publish a size is the true fillable ceiling knowable. See module-level
        max_fillable_stake() for the full contract."""
        return max_fillable_stake(self)

    def stake_split(self, total: float = 1000.0) -> dict:
        d1, d2 = self.premium.decimal, self.session.decimal
        inv = (1.0 / d1) + (1.0 / d2)
        ret = total / inv
        return {
            "premium_stake": round(ret / d1, 2),
            "session_stake": round(ret / d2, 2),
            "return_each":   round(ret, 2),
            "profit":        round(ret - total, 2),
            "profit_pct":    round((ret - total) / total * 100, 2),
        }


def _complement(prem: PremiumQuote) -> tuple[str, int]:
    if prem.side == "over":
        return ("no", math.ceil(prem.line))
    return ("yes", math.floor(prem.line))


def classify(prem: PremiumQuote, sess: SessionQuote,
             require_same_event: bool = True) -> Optional[Hedge]:
    """`require_same_event=False` is for the aligned matcher, which has ALREADY established
    identity via _same_market and whose two sides legitimately spell the event differently
    ("30 over bangladesh" vs "30 over ban"). It must not be used to skip that check."""
    if require_same_event and prem.event != sess.event:
        return None
    # Bad data must not become a confident number. Reject implausible quotes outright.
    if not (0 < sess.rate <= MAX_SESSION_RATE):
        return None
    if not _plausible_decimal(prem.decimal) or not _plausible_decimal(sess.decimal):
        return None
    want_side, clean_line = _complement(prem)
    if sess.side != want_side:
        return None
    # Line-scale sanity: a Premium and a session market are the SAME bet only if
    # their lines sit on the same scale (a real complement differs by <1 run).
    # This rejects mismatches where one normalized key conflates different
    # sub-markets — e.g. Premium "over 0.5" (per-over) vs session 173 (cumulative).
    gap = abs(prem.line - sess.line)
    if gap > max(2.0, 0.05 * max(abs(prem.line), abs(sess.line))):
        return None
    if want_side == "no":
        kind = "arb" if sess.line == clean_line else ("middle" if sess.line > clean_line else "gap")
    else:
        kind = "arb" if sess.line == clean_line else ("middle" if sess.line < clean_line else "gap")
    combined = implied_prob(prem.decimal) + implied_prob(sess.decimal)
    return Hedge(prem.event, prem, sess, kind, round(combined, 4),
                 round((1.0 - combined) * 100, 2))


def find_hedges(premiums: list[PremiumQuote], sessions: list[SessionQuote],
                min_edge_pct: float = 0.0, include_middles: bool = True) -> list[Hedge]:
    idx: dict[str, list[SessionQuote]] = {}
    for s in sessions:
        idx.setdefault(s.event, []).append(s)
    out: list[Hedge] = []
    for p in premiums:
        for s in idx.get(p.event, []):
            h = classify(p, s)
            if h is None or h.kind == "gap":
                continue
            if not include_middles and h.kind == "middle":
                continue
            if h.edge_pct >= min_edge_pct:
                out.append(h)
    out.sort(key=lambda h: h.edge_pct, reverse=True)
    return out


def max_fillable_stake(h: Hedge) -> Optional[float]:
    """Size-constrained ceiling for an arb: min(premium leg size, session leg size).

    Real profit is fantasy unless the arb can actually be filled, and session/fancy
    books cap the stake per market. This returns the largest stake the arb supports
    given what each leg's book exposes:

      • both legs publish a size  -> min(premium.size, session.size)
      • either leg's size is None  -> None  (unknown; do NOT assume infinite — the
                                      hidden leg could be the smaller, binding cap)

    Downstream sizing should treat None as "size unknown -> don't auto-stake" rather
    than "unlimited". Honest-by-construction: most books expose no size, so this
    returns None for the majority of the current book (see module notes)."""
    p = getattr(h.premium, "size", None)
    s = getattr(h.session, "size", None)
    if p is None or s is None:
        return None
    return min(float(p), float(s))


# ── Aligned matcher ─────────────────────────────────────────────────────────
# Premium and session normalise the SAME bet to different event keys ("1 over" vs
# "1 over eng", "england total 189.5" vs "20 over eng"), so exact-key find_hedges misses
# nearly everything. Pair by over-number (total = 20 overs, or shared player surname) and
# let classify()'s complement + line-scale guard reject wrong pairs (e.g. Premium "1 over"
# 6.5 matches session "1 over eng" 7 but NOT "1 over ind" 9).
_TEAMS = {"england": "eng", "india": "ind", "australia": "aus", "pakistan": "pak",
          "newzealand": "nz", "southafrica": "sa", "srilanka": "sl", "bangladesh": "ban",
          "afghanistan": "afg", "westindies": "wi", "zimbabwe": "zim", "ireland": "ire"}
_STRUCT = {"run", "runs", "over", "total", "ball", "balls", "wkt", "wicket"}


_OVER_RE = re.compile(r"^\s*(\d+)\s*over\b\s*(.*)$")


def _over_n(ev: str):
    m = re.match(r"\s*(\d+)\s*over\b", ev.lower())
    return int(m.group(1)) if m else None


def _over_parts(ev: str):
    """(over number, trailing qualifier) for an over-market key, else (None, None).

    The qualifier is whatever follows "N over" — normally the canonical team code
    ("ban"), but also things like "total odd" that mark a DIFFERENT market."""
    m = _OVER_RE.match(ev.strip().lower())
    if not m:
        return None, None
    return int(m.group(1)), _team_canon(m.group(2).strip())


def _team_canon(s: str) -> str:
    """Collapse a team name to its code so a Premium key ('bangladesh') and a session key
    ('ban') compare equal. Mirrors live_bridge._team_canon; kept local so hedge_engine has
    no import cycle. Non-team qualifiers pass through unchanged."""
    s = re.sub(r"\s+", " ", (s or "").strip().lower())
    s = re.sub(r"\s+w$", "", s)                     # women's marker
    return _TEAMS.get(s.replace(" ", ""), _TEAMS.get(s, s))


def _team_tok(ev: str):
    e = ev.lower()
    for full, code in _TEAMS.items():
        if full in e.replace(" ", ""):
            return code
    for code in set(_TEAMS.values()):
        if re.search(r"\b" + code + r"\b", e):
            return code
    return None


def _quantity(ev: str) -> str:
    """What the market actually counts. Runs, balls, wickets, fours and sixes are
    INCOMMENSURABLE — a 'runs 24.5' line and a 'balls 24' line are numerically close all
    the time, and pairing them produces a confident arb across two unrelated outcomes."""
    e = ev.lower()
    if re.search(r"\bballs?\b", e):
        return "balls"
    if re.search(r"\bwkts?\b|\bwickets?\b", e):
        return "wickets"
    if re.search(r"\bfours?\b", e):
        return "fours"
    if re.search(r"\bsix(?:es)?\b", e):
        return "sixes"
    return "runs"


def _same_market(p: PremiumQuote, s: SessionQuote) -> bool:
    pe, se = p.event.lower(), s.event.lower()
    # Never pair two different quantities (runs vs balls vs wickets vs boundaries).
    if _quantity(pe) != _quantity(se):
        return False
    # Identical keys are trivially the same market. Without this, any event built only from
    # structural words — "2 wkt", "3 wicket" — fell through to the token filter, which strips
    # exactly those words and then requires a non-empty remainder. Wicket-runs markets were
    # therefore invisible to the aligned matcher, silently and entirely.
    if pe == se:
        return True
    pn, pq = _over_parts(pe)
    sn, sq = _over_parts(se)
    if pn is not None and sn is not None:
        if pn != sn:
            return False
        # Over-number alone is NOT identity. In a chase both sides' 10-over lines sit within
        # a run or two of each other, so the line-scale guard in classify() cannot separate
        # them, and find_arbs_aligned overwrites the session's event with the premium's —
        # disarming the event check. Two legs that settle on DIFFERENT innings can both lose.
        # When both keys carry a qualifier it must match: same team, and same sub-market
        # ("total odd" never pairs with a plain over line).
        if pq and sq and pq != sq:
            return False
        return True
    if "total" in pe and sn == 20:
        t = _team_tok(pe)
        return t is not None and _team_tok(se) == t
    # Player markets: filter BOTH sides identically. The session side used to be unfiltered,
    # so a premium "tector runs" matched a session "tector balls" on the shared surname.
    pt = {w for w in re.findall(r"[a-z]{3,}", pe)
          if w not in _STRUCT and w not in _TEAMS and w not in _TEAMS.values()}
    st = {w for w in re.findall(r"[a-z]{3,}", se)
          if w not in _STRUCT and w not in _TEAMS and w not in _TEAMS.values()}
    # NOTE: two teammates sharing a surname (H Pandya / K Pandya) still collide here — the
    # event key has already discarded the initial. That needs a producer-side fix.
    return bool(pt) and bool(pt & st)


def find_arbs_aligned(premiums: list[PremiumQuote], sessions: list[SessionQuote],
                      min_edge_pct: float = 0.0, include_middles: bool = True) -> list[Hedge]:
    """Like find_hedges but pairs Premium<->session across their differing event keys."""
    out: list[Hedge] = []
    for p in premiums:
        for s in sessions:
            if not _same_market(p, s):
                continue
            # Do NOT rewrite the session's event onto the premium's. That destroyed the only
            # record of which market the session leg actually came from, so a mis-pairing
            # (e.g. across innings) became invisible in arb_history and the shadow log — the
            # bug erased its own evidence. _same_market has already established identity.
            h = classify(p, s, require_same_event=False)
            if h is None or h.kind == "gap":
                continue
            if not include_middles and h.kind == "middle":
                continue
            # An edge this large is a scraping artifact, and it would sort to the TOP of the
            # list — the most attractive-looking arb of the day is the one most likely to be
            # fictional. Drop it instead of ranking it first.
            if h.edge_pct > MAX_EDGE_PCT:
                continue
            if h.edge_pct >= min_edge_pct:
                out.append(h)
    out.sort(key=lambda h: h.edge_pct, reverse=True)
    return out
