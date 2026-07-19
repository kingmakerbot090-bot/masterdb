"""
size_matcher.py — map an arb leg to the fillable-size cap the live size feed publishes.

The size feed (size_feed.py) writes data/live/live_sizes.json: a flat list of book markets,
each carrying the book's published max-stake cap for that market (SkyExch fancy `max`,
TomExch dabba `maxbet`, SkyExch(Prem) sportsbook `max`). Those market names DO NOT equal the
dashboard's normalised event keys ("hridoy 42.5 run", "17 over", "20 over bangladesh"), so this
module does the fuzzy join: it reduces both a leg's event key and a book market name to the SAME
signature — (market-type, over-number, player-surname tokens) — and pairs on that.

Single source of truth for the signature is used by BOTH size_feed (to tag each market) and the
consumers (shadow_exec, dry-run, exec_report), so the two sides can never drift.

Public API:
    load_sizes(path=None)                     -> dict (the parsed live_sizes.json, or {})
    market_signature(name)                    -> Sig     (for a book market name)
    leg_signature(event)                      -> Sig     (for a dashboard event key)
    size_for_leg(book, side, line, event, sizes=None) -> (cap: float|None, market_name|None)

Honest-by-construction: returns None when nothing matches, or when the book publishes no feed
(Peach / LuckyExch today). None means "unknown", never "unlimited".
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

try:
    from cricketlib.paths import DATA  # type: ignore
    _LIVE = Path(DATA) / "live"
except Exception:                                        # pragma: no cover
    _LIVE = Path(__file__).resolve().parents[2] / "data" / "live"

SIZES_PATH = _LIVE / "live_sizes.json"

# ── vocabulary ──────────────────────────────────────────────────────────────
# Structural / market-shape words — never a player identity, so they are dropped
# when isolating the player-surname tokens that actually discriminate two markets.
_STRUCT = {
    "run", "runs", "over", "overs", "ball", "balls", "total", "bhav", "score",
    "four", "fours", "six", "sixes", "boundary", "boundaries",
    "wkt", "wkts", "wicket", "wickets", "dismissal", "fall", "nextman", "out",
    "only", "odd", "even", "pship", "partnership", "face", "hmb", "caught", "lost",
    "to", "lbw", "bowled", "inns", "innings", "inning", "the", "of", "st", "nd", "rd", "th",
    "1st", "2nd", "3rd", "4th", "5th", "6th", "7th", "8th", "9th", "10th",
}
_TEAMS = {
    "england", "india", "australia", "pakistan", "newzealand", "southafrica",
    "srilanka", "bangladesh", "afghanistan", "westindies", "zimbabwe", "ireland",
    "eng", "ind", "aus", "pak", "nz", "sa", "sl", "ban", "afg", "wi", "zim", "ire",
}
_STOP = _STRUCT | _TEAMS


@dataclass(frozen=True)
class Sig:
    mtype: str                 # boundary | ball | wkt | over | run
    over: Optional[float]      # over/ball number when the market is over/ball-indexed
    players: frozenset         # discriminating player-surname tokens
    tokens: frozenset          # all alpha tokens (fallback jaccard)


def _alpha(text: str) -> list[str]:
    return re.findall(r"[a-z]+", text.lower())


def _mtype(tokens: set[str], text: str) -> str:
    if tokens & {"four", "fours", "six", "sixes", "boundary", "boundaries"}:
        return "boundary"
    if "ball" in tokens or "balls" in tokens:
        return "ball"
    if tokens & {"wkt", "wkts", "wicket", "wickets"}:
        return "wkt"
    if "over" in tokens or "overs" in tokens or re.search(r"\bover\b", text.lower()):
        return "over"
    return "run"


def _over_num(text: str) -> Optional[float]:
    """The over/ball index from '17 over', '8.5 ball', '20.3 over', or the ordinal book
    forms '25th Over Runs Only BAN' / '3rd over'."""
    t = text.lower()
    m = re.search(r"(\d+(?:\.\d+)?)\s*(?:over|overs|ball|balls)\b", t)          # '17 over', '8.5 ball'
    if m:
        return float(m.group(1))
    m = re.search(r"(\d+)\s*(?:st|nd|rd|th)\s+over\b", t)                        # '25th over'
    return float(m.group(1)) if m else None


def _signature(text: str) -> Sig:
    toks = _alpha(text)
    tokset = set(toks)
    players = frozenset(t for t in toks if len(t) >= 3 and t not in _STOP)
    return Sig(_mtype(tokset, text), _over_num(text), players, frozenset(tokset))


# The book market name and the dashboard event key are normalised the SAME way — that
# symmetry is the whole point (a signature computed on either side is comparable).
market_signature = _signature
leg_signature = _signature


def _score(leg: Sig, mk: Sig) -> Optional[float]:
    """How well a book market matches a leg. None = incompatible (never pair)."""
    if leg.mtype != mk.mtype:
        # over vs ball are close cousins (both index-based); allow only that cross.
        if {leg.mtype, mk.mtype} != {"over", "ball"}:
            return None
    # over/ball markets: the index must line up (17-over != 20-over).
    if leg.over is not None and mk.over is not None:
        if abs(leg.over - mk.over) > 0.001:
            return None
        base = 5.0                                   # exact index is strong evidence
    elif leg.mtype in ("over", "ball") or mk.mtype in ("over", "ball"):
        # one side is over/ball-indexed but the other has no index -> too weak to pair
        if leg.over is None and mk.over is None:
            base = 0.0
        else:
            return None
    else:
        base = 0.0
    # player-surname overlap (the discriminator for player prop markets)
    inter = leg.players & mk.players
    if inter:
        base += 3.0 + len(inter)
    elif base == 0.0:
        # no index evidence AND no player overlap -> only a weak token jaccard remains
        jac = (len(leg.tokens & mk.tokens) / len(leg.tokens | mk.tokens)) if (leg.tokens | mk.tokens) else 0.0
        if jac < 0.34:
            return None
        base = jac
    return base


def load_sizes(path=None) -> dict:
    p = Path(path) if path else SIZES_PATH
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return {}


def _market_for_leg(book: str, event: str, sizes: Optional[dict] = None):
    """The matched size-feed market dict for a leg, or None. Shared by size_for_leg / limits_for_leg
    so the (fuzzy, name-signature) matching lives in exactly one place."""
    if sizes is None:
        sizes = load_sizes()
    markets = sizes.get("markets") or []
    if not markets:
        return None
    # Premium sportsbook leg: caps are event-level and uniform, so no name join needed.
    if book.endswith("(Prem)"):
        for m in markets:
            if m.get("book") == book:
                return m
        return None
    cand = [m for m in markets if m.get("book") == book]
    if not cand:
        return None
    leg = leg_signature(event)
    best, best_s = None, 0.0
    for m in cand:
        mk = m.get("sig")
        mk = _sig_from_dict(mk) if isinstance(mk, dict) else market_signature(m.get("name", ""))
        s = _score(leg, mk)
        if s is None:
            continue
        if s > best_s:
            best, best_s = m, s
    return best


def size_for_leg(book: str, side: str, line: float, event: str,
                 sizes: Optional[dict] = None):
    """Fillable-stake cap (MAX) for one arb leg -> (cap, matched_market_name) or (None, None).

    `sizes` is the parsed live_sizes.json (loaded on demand if omitted). `book` is the leg's
    book exactly as shadow orders record it ("SkyExch", "TomExch", "SkyExch(Prem)", ...)."""
    m = _market_for_leg(book, event, sizes)
    return (_num(m.get("max")), m.get("name")) if m else (None, None)


def limits_for_leg(book: str, side: str, line: float, event: str,
                   sizes: Optional[dict] = None):
    """(min, max, matched_market_name) — the book's CURRENT published stake bounds for this leg, or
    (None, None, None). Both bounds are DYNAMIC: books change min/max between prematch and in-play and
    per market, so this is read fresh from the live feed each time (not cached). Units are the book's
    POINTS (the caller converts to INR)."""
    m = _market_for_leg(book, event, sizes)
    return (_num(m.get("min")), _num(m.get("max")), m.get("name")) if m else (None, None, None)


def _num(x):
    try:
        return float(x) if x is not None else None
    except (TypeError, ValueError):
        return None


def _sig_from_dict(d: dict) -> Sig:
    return Sig(d.get("mtype", "run"),
               d.get("over"),
               frozenset(d.get("players", []) or []),
               frozenset(d.get("tokens", []) or []))


def sig_to_dict(s: Sig) -> dict:
    return {"mtype": s.mtype, "over": s.over,
            "players": sorted(s.players), "tokens": sorted(s.tokens)}
