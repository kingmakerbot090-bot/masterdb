"""
live_bridge.py — read the odds_dashboard read-only raw-odds export and turn it into
the same Snapshot shape the UI/sample use.

odds_dashboard writes  data/live/live_odds.json  every render (purely additive, it
does not change that app). Because its normalization already merges Premium and
session onto the SAME base key, each base row may carry both a session column
(line + rate) and a Premium column (line + over/under decimal) — already matched.

Both files live in the shared data/live/ layer (cricketlib.paths.LIVE) — apps never
reach into a sibling app's folder; they meet here.

Export cell tuple per (base, site): [back, lay, nb, nl, oo, uo]
  session col : back/lay = YES/NO lines; nb/nl = norm (rate if non-standard else line)
  premium col : back/lay = over/under line; oo/uo = over/under decimal odds
"""
from __future__ import annotations

import json
import re
import time
from pathlib import Path

from cricketlib.paths import LIVE
from hedge_engine import PremiumQuote, SessionQuote
from odds_source import Cell, Row, Snapshot, SITES, CELL_FRESH_S

EXPORT  = LIVE / "live_odds.json"        # written by odds_dashboard (live_dashboard.py)
REQUEST = LIVE / "match_request.json"    # one-shot match-switch request back to it
FRESH_S = 12          # treat export older than this as not-live
# CELL_FRESH_S (imported above) is the per-cell settled/suspended guard. It lives in
# odds_source so the arb path and the value path cannot drift apart — they previously
# hardcoded 8 in two separate places. It is NOT a liveness check; that is BOOK_FRESH_S's job.
# Per-BOOK: seconds since that book's last SUCCESSFUL extract (producer's `book_age`). A healthy
# book re-extracts at least every ~2s (POLL_INTERVAL), so 10s is five missed polls.
#
# This is the freshness signal that CELL_FRESH_S cannot provide. Cell lag is measured against the
# book's own most recent change, so when a book dies outright — extraction failing, socket stalled
# — all its cells freeze together, its freshest change is equally old, and every frozen cell
# reports lag ~= 0: maximally fresh, exactly when its prices are most dangerous. Cell lag catches
# a SETTLED RUNNER on a live book; book age catches a DEAD BOOK. Both are needed.
BOOK_FRESH_S = 10
_prev: dict = {}      # (base, site) -> last yes line, for movement arrows


def available() -> bool:
    try:
        return EXPORT.exists() and (time.time() - EXPORT.stat().st_mtime) < FRESH_S
    except Exception:
        return False


def get_matches() -> tuple[list[str], str]:
    """(selectable match names, active match name) from the live export."""
    if not available():
        return [], ""
    try:
        d = json.loads(EXPORT.read_text(encoding="utf-8"))
        return d.get("matches", []), d.get("active", "")
    except Exception:
        return [], ""


def get_matches_meta() -> tuple[list[dict], str]:
    """([{name, inplay, open}, ...] live-first, active name) from the live export.

    Falls back to wrapping the plain name list if an older dash build (no meta) is
    feeding us, so the dropdown still works."""
    if not available():
        return [], ""
    try:
        d = json.loads(EXPORT.read_text(encoding="utf-8"))
        meta = d.get("matches_meta")
        if not meta:
            meta = [{"name": n, "inplay": False, "open": ""} for n in d.get("matches", [])]
        return meta, d.get("active", "")
    except Exception:
        return [], ""


def request_match(name: str) -> None:
    """Ask dash (one-shot) to switch its active match to `name`.

    Atomic write (tmp + replace) so the dash's 2 Hz poller never catches a half-written
    file — a torn read there would raise mid-parse and silently drop the switch."""
    try:
        REQUEST.parent.mkdir(exist_ok=True)
        _tmp = REQUEST.with_name(REQUEST.name + ".tmp")
        _tmp.write_text(json.dumps({"name": name, "ts": time.time()}), encoding="utf-8")
        _tmp.replace(REQUEST)
    except Exception:
        pass


# Team-name canonicalisation: long names (premium) and short codes (session) must
# collapse to the same token so "mi new york total" matches "10 over miny".
_TEAM_MAP = {
    # MLC franchises
    "mi new york": "miny", "miny": "miny", "mny": "miny",
    "texas super kings": "tsk", "tsk": "tsk",
    "los angeles knight riders": "lakr", "lakr": "lakr", "la knight riders": "lakr",
    "san francisco unicorns": "sfu", "sfu": "sfu", "sf unicorns": "sfu",
    "seattle orcas": "seo", "seo": "seo",
    "washington freedom": "wsh", "wsh": "wsh", "waf": "wsh",
    # countries
    "west indies": "wi", "wi": "wi", "sri lanka": "sl", "sl": "sl",
    "india": "ind", "ind": "ind", "australia": "aus", "aus": "aus",
    "england": "eng", "eng": "eng", "new zealand": "nz", "nz": "nz",
    "south africa": "sa", "sa": "sa", "pakistan": "pak", "pak": "pak",
    "ireland": "ire", "ire": "ire", "scotland": "sco", "sco": "sco",
    "netherlands": "ned", "ned": "ned", "canada": "can", "can": "can",
    # Without these, a Premium key stayed "30 over bangladesh" while the session key
    # canonicalised to "30 over ban" — the two never compared equal, so the team could
    # not be used to tell the innings apart (see hedge_engine._same_market).
    "bangladesh": "ban", "ban": "ban", "zimbabwe": "zim", "zim": "zim",
    "afghanistan": "afg", "afg": "afg", "nepal": "nep", "nep": "nep",
    "namibia": "nam", "nam": "nam", "oman": "oma", "oma": "oma",
    "united states": "usa", "usa": "usa", "hong kong": "hk", "hk": "hk",
    "papua new guinea": "png", "png": "png", "uae": "uae",
}
_COUNTRY_RE = (r'(?:wi|sl|ind|aus|eng|nz|nzl|sa|rsa|pak|ire|can|ned|win|sco|ban|zim|'
               r'afg|uae|nep|usa|hk|oma|png|nam|miny|tsk|lakr|sfu|seo|wsh)')


def _team_canon(s: str) -> str:
    s = re.sub(r'\s+', ' ', (s or '').strip().lower())
    s = re.sub(r'\s+w$', '', s)               # women marker
    return _TEAM_MAP.get(s, s.replace(' ', ''))


def _parse_event(base: str):
    """Return (team-aware event key, premium_line|None) for an over/total market.

    Over-session events are keyed "N over <team>" so the same team's session line
    and the Premium cumulative-total line ("Nth over 0 to N - TEAM total LINE") meet,
    while the two batting sides stay separate. Non-over markets fall back to a
    team-stripped key.
    """
    b = re.sub(r'\s+', ' ', base.strip().lower())
    # Premium cumulative: "...over 0 to N - TEAM total LINE"
    m = re.search(r'over\s+0\s+to\s+(\d+)\s*-\s*(.+?)\s+total\s+([\d.]+)', b)
    if m:
        return f"{int(m.group(1))} over {_team_canon(m.group(2))}", float(m.group(3))
    # Premium innings-over: "Nth innings over M - TEAM total ..."
    m = re.search(r'innings?\s+over\s+(\d+)\s*-\s*(.+?)\s+total', b)
    if m:
        return f"{int(m.group(1))} over {_team_canon(m.group(2))}", None
    # Session cumulative: "N over TEAM" (exclude per-over 'only'/'run'/'session' variants)
    m = re.match(r'(\d+)\s+over\s+([a-z ]+?)\s*$', b)
    if m and not any(w in b for w in (" only", " run", " session", " odd", " even")):
        return f"{int(m.group(1))} over {_team_canon(m.group(2))}", None
    # Fallback: strip a trailing team code so unrelated markets still de-team
    b2 = re.sub(rf'\s+{_COUNTRY_RE}(?:\s+w)?\s*$', '', b)
    return re.sub(r'\s+', ' ', b2).strip(), None


def _event_key(base: str) -> str:
    return _parse_event(base)[0]


def _section(base: str) -> str:
    b = base.lower()
    if "wkt" in b:
        return "Wicket Runs"
    if "over" in b and any(ch.isdigit() for ch in b):
        return "Over Sessions"
    if "ball" in b:
        return "Balls"
    if "inning" in b or b.startswith("total"):
        return "Innings"
    return "Player Runs"


_SEC_ORDER = ["Over Sessions", "Player Runs", "Wicket Runs", "Balls", "Innings", "Other"]


def _rate(norm, line):
    """Recover the rate: dash stores norm = rate when non-standard, else the line.

    Returns None when the export cannot tell us the rate. It used to return 100.0 (decimal
    2.00) — a confident price invented out of missing data, which understates the implied
    probability and fabricates edge against any premium leg near 2.00. A quote we cannot
    price must be dropped from detection, not guessed.

    KNOWN LIMIT: when the true rate happens to EQUAL the line (e.g. line 95, rate 95) this
    still collapses to 100. The export format overloads one field for two different
    quantities and cannot represent that case; the fix is producer-side (emit line and rate
    as separate fields). See docs/data-confidence-architecture.md."""
    if norm is None or line is None:
        return None
    return float(norm) if abs(float(norm) - float(line)) > 1e-6 else 100.0


def _prem_line(v, fallback):
    """A premium cell's line for ONE side. The scraper emits distinct over/under lines
    (skyexch.py: back=overLine, lay=underLine); collapsing them onto a single line prices
    the under leg at the over's line and manufactures a lock that loses at the true line.
    `line ?? 0` upstream means a missing line arrives as 0 — reject that, don't bet on it."""
    if v is not None and float(v) > 0:
        return float(v)
    return fallback if (fallback is not None and float(fallback) > 0) else None


def get_snapshot() -> Snapshot | None:
    if not available():
        return None
    try:
        d = json.loads(EXPORT.read_text(encoding="utf-8"))
    except Exception:
        return None

    rows: list[Row] = []
    premiums: list[PremiumQuote] = []
    sessions: list[SessionQuote] = []
    _stale_sites = set(d.get("stale_sites") or [])   # books whose tab froze -> drop them
    # site -> seconds since its last SUCCESSFUL extract. Absent on pre-book_age feeds, in which
    # case we cannot tell a dead book from a quiet one and fall back to the old behaviour.
    _book_age = d.get("book_age") or {}
    _dead_books = {s for s, a in _book_age.items()
                   if a is not None and float(a) >= BOOK_FRESH_S}

    for base, cols in d.get("data", {}).items():
        ev, _pl2 = _parse_event(base)      # team-aware key + premium line (if any)
        cells: dict = {}
        has_value = False
        for site in SITES:
            if site in _stale_sites:      # frozen/disconnected tab -> stale odds, skip
                continue
            v = cols.get(site)
            if not v:
                continue
            back, lay, nb, nl, oo, uo = (list(v) + [None] * 6)[:6]
            lag   = v[6] if len(v) > 6 else 0          # per-cell lag behind its book (seconds)
            b_age = _book_age.get(site)                # seconds since this book last extracted OK
            # A cell is usable for DETECTION only if its own runner is still ticking (cell lag)
            # AND its book is still being scraped at all (book age). The first alone declares a
            # wholly dead book perfectly fresh; the second alone can't see a settled runner.
            fresh = (lag or 0) < CELL_FRESH_S and site not in _dead_books
            # Surface the worse of the two ages, so the UI's "stale" badge reflects the real
            # staleness of the quote rather than only its lag within a possibly-dead book.
            stale_s = int(max(lag or 0, b_age or 0))
            # Liquidity / max-stake capture (optional; index [7]=back/yes size,
            # [8]=lay/no size). None when the book exposes no size for this market —
            # which is the majority of the current book. See hedge_engine.max_fillable_stake.
            back_size = v[7] if len(v) > 7 else None
            lay_size  = v[8] if len(v) > 8 else None
            cell_size = back_size if back_size is not None else lay_size
            if site.endswith("(Prem)"):
                # premium: store decimals in yes/no for display; build quotes
                if oo is not None or uo is not None:
                    cells[site] = Cell(yes=oo, no=uo, stale_s=stale_s, size=cell_size)
                    has_value = True
                    # Each side gets its OWN line: back = over-line, lay = under-line.
                    # `_pl2` (parsed from the market name) is only a fallback.
                    over_line  = _prem_line(back, _pl2)
                    under_line = _prem_line(lay, _pl2)
                    if fresh and oo is not None and over_line is not None:
                        premiums.append(PremiumQuote(ev, over_line, "over", float(oo),
                                                     size=back_size))
                    if fresh and uo is not None and under_line is not None:
                        premiums.append(PremiumQuote(ev, under_line, "under", float(uo),
                                                     size=lay_size))
            else:
                if back is None and lay is None:
                    continue
                yr, nr = _rate(nb, back), _rate(nl, lay)
                mv = 0
                key = (base, site)
                if back is not None and key in _prev:
                    mv = 1 if back > _prev[key] else (-1 if back < _prev[key] else 0)
                if back is not None:
                    _prev[key] = back
                # Display still shows the standard rate when unknown; DETECTION does not get
                # to guess (see _rate). The two must not share a fabricated default.
                cells[site] = Cell(yes=back, no=lay,
                                   yes_rate=yr if yr is not None else 100.0,
                                   no_rate=nr if nr is not None else 100.0,
                                   move=mv, stale_s=stale_s, size=cell_size)
                has_value = True
                # session quotes (both sides) for hedging — FRESH cells only, so a settled/
                # suspended line (dismissed player, closed market) can't seed a phantom arb.
                # An unpriceable quote (rate None) is dropped rather than priced at 2.00.
                if fresh and lay is not None and nr is not None:
                    sessions.append(SessionQuote(ev, float(lay), "no", nr, book=site,
                                                 size=lay_size))
                if fresh and back is not None and yr is not None:
                    sessions.append(SessionQuote(ev, float(back), "yes", yr, book=site,
                                                 size=back_size))
        if has_value:
            rows.append(Row(base, _section(base), cells, []))

    rows.sort(key=lambda r: (_SEC_ORDER.index(r.section) if r.section in _SEC_ORDER else 9,
                             r.market))

    sc = d.get("score") or ""
    return Snapshot(
        match=d.get("active", "Live match"),
        fmt={20: "T20", 50: "ODI", None: "TEST"}.get(d.get("fmt"), "LIVE"),
        score=sc, overs=d.get("overs") or "",
        last6=d.get("last6", []),
        rows=rows, premiums=premiums, sessions=sessions,
        is_sample=False,
        match_info=d.get("match_info"),
    )
