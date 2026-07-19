"""
odds_source.py — sample odds + opportunity detection for the single-page dashboard.

Ships rich SAMPLE DATA (with real +EV hedges baked in) so the mockup design is fully
exercised. The single seam to real data is get_snapshot(); wire it to the dash
project's raw odds later without touching dash (read-only import or opt-in export).
"""
from __future__ import annotations

from dataclasses import dataclass, field
from hedge_engine import PremiumQuote, SessionQuote, find_arbs_aligned, match_started

SITES = ["Peach", "SkyExch", "SkyExch(Prem)", "TomExch", "LuckyExch"]

# How long a cell may go WITHOUT ITS PRICE CHANGING before we treat it as settled/suspended
# and keep it out of detection. This is NOT a liveness check — liveness is now measured
# properly, per book, by `book_age` (seconds since that book's last successful extract).
#
# It was 8s, which is far too tight to mean "settled": a premium total only reprices on a ball
# event, and a batter's runs line does not move while he is off strike. Measured on a live feed
# with every book scraping sub-second, an 8s cut discarded 40 of 70 session cells and, right
# after a re-navigation, 68% of the premium cells — the leg every arb needs. Two-thirds of a
# live book was invisible to the detector.
#
# 30s keeps ~69/70 of those cells while still dropping a runner that has genuinely frozen.
# The real fix is a suspended/settled FLAG from the scrapers (a dismissed player's market is
# greyed or removed); until that exists this threshold is a compromise, not a guarantee.
CELL_FRESH_S = 30


@dataclass
class Cell:
    yes: float | None = None
    no:  float | None = None
    yes_rate: float = 100.0
    no_rate:  float = 100.0
    move: int = 0
    stale_s: int = 0
    # Max fillable stake / book bet-cap for this cell (optional; None = book exposes
    # no size — the common case). Appended last so existing positional Cell(...) calls
    # in _sample() and elsewhere keep working unchanged.
    size: float | None = None


@dataclass
class Row:
    market: str
    section: str
    cells: dict = field(default_factory=dict)
    history: list = field(default_factory=list)


@dataclass
class Snapshot:
    match: str
    fmt: str
    score: str
    overs: str
    last6: list
    rows: list
    premiums: list
    sessions: list
    is_sample: bool = True
    # Toss + playing XI from Sportradar (via dash export). None until the feed delivers it.
    match_info: dict | None = None


def _sample() -> Snapshot:
    rows: list[Row] = []
    add = lambda m, s, c, h: rows.append(Row(m, s, c, h))

    add("11 Over Session", "Over Sessions", {
        "Peach":         Cell(43, 41, 100, 100, 0, 14),
        "SkyExch":       Cell(42, 41, 100, 100, -1, 0),
        "SkyExch(Prem)": Cell(2.10, 1.90, 100, 100, +1, 0),
        "TomExch":       Cell(42, 40, 100, 100, +1, 0),
        "LuckyExch":     Cell(43, 42, 100, 100, +2, 0),
    }, [40, 41, 41, 42, 42, 43])
    add("15 Over Session", "Over Sessions", {
        "Peach":         Cell(66, 64, 100, 100, 0, 14),
        "SkyExch":       Cell(68, 66, 100, 100, 0, 0),
        "SkyExch(Prem)": Cell(1.95, 1.95, 100, 100, 0, 0),
        "TomExch":       Cell(67, 65, 90, 110, -1, 0),
        "LuckyExch":     Cell(67, 66, 100, 100, 0, 0),
    }, [70, 69, 68, 68, 67, 68])

    add("S Verma Runs", "Player Runs", {
        "Peach":         Cell(31, 31, 100, 100, 0, 14),
        "SkyExch":       Cell(31, 31, 100, 100, 0, 0),
        "SkyExch(Prem)": Cell(31.5, 30, 100, 100, 0, 0),
        "TomExch":       Cell(32, 31, 100, 100, +1, 0),
        "LuckyExch":     Cell(28, 28, 100, 100, -2, 0),
    }, [31, 31, 30, 29, 28, 28])
    add("Tector Runs", "Player Runs", {
        "Peach":     Cell(24, 24, 100, 100, 0, 14),
        "SkyExch":   Cell(25, 25, 100, 100, 0, 0),
        "TomExch":   Cell(25, 24, 100, 100, 0, 0),
        "LuckyExch": Cell(25, 25, 100, 100, +1, 0),
    }, [23, 24, 24, 24, 25, 25])

    add("2 Wicket", "Wicket Runs", {
        "Peach":         Cell(88, 87, 100, 100, 0, 14),
        "SkyExch":       Cell(88, 88, 100, 100, 0, 0),
        "SkyExch(Prem)": Cell(2.08, 1.92, 100, 100, 0, 0),
        "TomExch":       Cell(89, 88, 100, 100, +1, 0),
        "LuckyExch":     Cell(88, 87, 100, 100, 0, 0),
    }, [87, 87, 88, 88, 89, 89])
    add("3 Wicket", "Wicket Runs", {
        "Peach":     Cell(120, 119, 100, 100, 0, 14),
        "SkyExch":   Cell(121, 120, 100, 100, 0, 0),
        "TomExch":   Cell(121, 120, 100, 100, 0, 0),
        "LuckyExch": Cell(121, 120, 100, 100, 0, 0),
    }, [119, 120, 120, 121, 121, 121])

    # Hedge quotes (Premium .5 line vs complementary session integer line)
    premiums = [
        PremiumQuote("11 over", 41.5, "over", 2.10),
        PremiumQuote("11 over", 41.5, "under", 1.90),
        PremiumQuote("2 wkt", 87.5, "over", 2.08),
        PremiumQuote("2 wkt", 87.5, "under", 1.92),
    ]
    sessions = [
        SessionQuote("11 over", 42, "no", 100),
        SessionQuote("11 over", 41, "yes", 100),
        SessionQuote("2 wkt", 88, "no", 100),
        SessionQuote("2 wkt", 87, "yes", 100),
    ]

    return Snapshot("Ireland v India", "T20", "Ireland 61/3", "7.4/20 Ov",
                    ["1", ".", "4", "W", ".", "6"], rows, premiums, sessions, True)


def get_snapshot() -> Snapshot:
    return _sample()


# event-key -> display market name (for opportunity cards)
_PRETTY = {"11 over": "11 Over Session", "2 wkt": "2 Wicket"}

# Value-line persistence gate: a genuine soft line HOLDS for a few seconds; a stale/glitch
# value flashes for one tick. Only surface a deviation once it has persisted VALUE_PERSIST_S.
import time as _t
_value_seen: dict = {}          # key -> {"first": ts, "last": ts, "x": value-dict}
VALUE_PERSIST_S = 6.0
VALUE_FORGET_S = 8.0            # keep a confirmed value shown across blinks until absent this long

# Arb persistence gate. Two jobs: (1) require an arb to be seen for ARB_PERSIST_S before showing,
# so a one-tick misscrape is not surfaced as "locked profit"; (2) once confirmed, KEEP showing it
# through brief detection blinks for up to ARB_FORGET_S, so it stays visible for its true duration.
#
# Why (2) matters: session markets reprice per-BALL, and between balls a cell's lag crosses
# CELL_FRESH_S (30s), so that leg drops out and the arb momentarily "vanishes" even though the
# standing quote is still valid. The old gate deleted the arb's state on the FIRST miss, so a real
# 12-32s arb (verified in arb_cashable) only appeared in the ~2s windows it happened to be seen
# twice in a row — and on the panel that read as "no arbs ever". Riding through the blink (same
# idea as shadow_exec's REOPEN_GAP_S) makes a confirmed arb stay on screen until it is genuinely
# gone. The value gate below gets the same treatment.
_arb_seen: dict = {}            # key -> {"first": ts, "last": ts, "h": hedge}
ARB_PERSIST_S = 1.0
ARB_FORGET_S = 8.0              # keep a confirmed arb shown across blinks until absent this long


def _arb_key(h):
    return (h.event, h.premium.side, round(h.premium.line, 1),
            h.session.book, h.session.side, round(h.session.line, 1))


def opportunities(snap: Snapshot):
    # Suppress arbs until the innings is live — pre-match wide opening lines flash false arbs.
    found = (find_arbs_aligned(snap.premiums, snap.sessions, min_edge_pct=0.0)
             if match_started(getattr(snap, "score", ""), getattr(snap, "overs", "")) else [])
    now = _t.time()
    for h in found:
        k = _arb_key(h)
        e = _arb_seen.get(k)
        if e is None:
            _arb_seen[k] = {"first": now, "last": now, "h": h}
        else:
            e["last"] = now
            e["h"] = h                                     # refresh to the latest quote
    # Show every arb that has been CONFIRMED (first seen >= ARB_PERSIST_S ago) and is not yet
    # FORGOTTEN (last seen within ARB_FORGET_S) — so it rides through per-ball detection blinks.
    hedges = [e["h"] for e in _arb_seen.values()
              if now - e["first"] >= ARB_PERSIST_S and now - e["last"] < ARB_FORGET_S]
    for k in [k for k, e in _arb_seen.items() if now - e["last"] >= ARB_FORGET_S]:
        del _arb_seen[k]                                   # genuinely gone
    for h in hedges:
        h.pretty = _PRETTY.get(h.event, h.event)   # type: ignore[attr-defined]

    raw = []
    for r in snap.rows:
        fresh = [(s, c.yes) for s, c in r.cells.items()
                 if c.yes is not None and not s.endswith("(Prem)") and c.stale_s < CELL_FRESH_S]
        if len(fresh) >= 3:
            lines = sorted(v for _, v in fresh)
            consensus = lines[len(lines) // 2]
            others = " · ".join(f"{s.split('(')[0]} {v:g}" for s, v in fresh)
            for site, v in fresh:
                # Compare each book to its PEERS (the other books). A lone book sitting
                # far off while the peers agree tightly is stale/misscraped data, NOT value
                # (e.g. SkyExch 24 vs Peach 36 / TomExch 37 — SkyExch is just stale). Only a
                # MODEST deviation from a real peer cluster is a genuine soft-line value.
                peers = sorted(vv for ss, vv in fresh if ss != site)
                if len(peers) < 2:
                    continue
                pmed = peers[len(peers) // 2]
                pspread = peers[-1] - peers[0]
                gap = v - pmed
                if pspread <= 4 and abs(gap) > 6:
                    continue                       # peers agree, this one's an outlier -> stale
                if abs(gap) >= 3 and pmed > 0 and 0.6 <= v / pmed <= 1.4:
                    raw.append({
                        "market": r.market, "site": site, "line": v,
                        "consensus": pmed, "gap": round(gap, 1), "others": others,
                    })
    # ── persistence gate: surface values HELD for >= VALUE_PERSIST_S, and keep them shown across
    #    per-ball blinks until absent for VALUE_FORGET_S (same ride-through fix as the arb gate) ──
    now = _t.time()
    for x in raw:
        key = (x["market"], x["site"], round(x["line"], 1))
        e = _value_seen.get(key)
        if e is None:
            _value_seen[key] = {"first": now, "last": now, "x": x}
        else:
            e["last"] = now
            e["x"] = x
    values = [e["x"] for e in _value_seen.values()
              if now - e["first"] >= VALUE_PERSIST_S and now - e["last"] < VALUE_FORGET_S]
    for k in [k for k, e in _value_seen.items() if now - e["last"] >= VALUE_FORGET_S]:
        del _value_seen[k]
    return hedges, values
