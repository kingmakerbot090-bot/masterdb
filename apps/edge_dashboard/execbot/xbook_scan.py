"""Cross-book SESSION-vs-SESSION arb scanner — the arb type the premium-vs-session engine misses.

Two books quoting the SAME session market (e.g. "66 over India runs") sometimes disagree on the
yes/no rate for a moment — one reprices before the other. Backing NO on one book and YES on the other
then locks a profit, and BOTH legs are on fast-filling ready books (Peach instant, Sky fancy ~5s),
unlike the premium leg (which sits unmatched on illiquid markets). So this is the practically
capturable arb — IF the disagreement persists long enough to place both legs.

This module ONLY detects + measures. It places nothing. It feeds a (future) placer once shadow shows
the edges are real and long-lived enough. Two guards keep it honest, both learned the hard way:
  * COLLISION GUARD — books name markets differently ("bhatia run" is a partnership on Sky, a player's
    own runs on Peach). A big LINE gap on a same-named market means they're DIFFERENT markets; pairing
    them would fabricate a phantom arb (the repo's recurring detector defect). Skip those.
  * FRESHNESS — handled upstream: live_bridge only emits a SessionQuote for a cell fresher than
    CELL_FRESH_S, so a settled/suspended/frozen line can't seed a candidate here.

The lock pairing is coverage-correct, not just price-greedy:
  * SAME line  -> pure rate arb: take the best NO and best YES across the two books.
  * DIFF lines -> back NO on the HIGHER-line book + YES on the LOWER-line book. That covers every
    outcome (one side always wins; the gap between the lines is a middle BONUS where both win). The
    opposite pairing leaves a hole where both lose — never use it.
edge% = 1/(1/no_dec + 1/yes_dec) - 1, i.e. how far the combined implied probability is below 100%.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, asdict


# markets whose lines differ by more than max(_COLL_ABS, _COLL_FRAC*line) are treated as DIFFERENT
# markets that merely share a name -> skipped so we never pair unrelated runners.
_COLL_ABS = 3.0
_COLL_FRAC = 0.10
_SAME_LINE = 0.5            # within this, treat as the same line (pure rate arb)


def norm_market(event: str) -> str:
    """Normalise a session market name so the same market lines up across books. Peach appends
    ' w'/' women'/' 2' suffixes Sky doesn't; strip those and punctuation. Kept deliberately simple —
    the LINE-gap collision guard, not the name, is what actually prevents a bad pairing.

    Works when both books name a market SIMILARLY (they did on England/India). When they DON'T
    (Sky 'ardown50 Over IREW' vs Peach '50 over run bhav IRE W'), use market_signature() instead."""
    e = (event or "").lower().strip()
    e = re.sub(r"\b(w|women|2)\b", "", e)
    e = re.sub(r"[^a-z0-9 ]", " ", e)
    return re.sub(r"\s+", " ", e).strip()


# ── Semantic cross-book market signature ──────────────────────────────────────
# Different books name the SAME market very differently (Sky 'nth Over Runs Only WIW' compact-codes
# the team; Peach spells 'N over runs WI W' with filler like 'bhav'/'runs' and ' 2'/' 3' section
# duplicates). A signature keyed on the market's STRUCTURE — (category, over/wkt number, which team) —
# lines them up where a token string can't. It is PRECISION-first: it discriminates by category, by
# the over/wkt number, and by team, and the caller still applies the line-gap collision guard on top,
# so a wrong pairing needs to beat all four. Unrecognised markets fall back to a cleaned token string
# (so they still self-match if named alike, but never cross-match a different market type).
_STOP = {"w", "women", "runs", "run", "bhav", "only", "the", "of", "to", "in", "over", "overs",
         "wkt", "wicket", "wickets", "1", "2", "3", "adv", "adj", "yes", "no", "line", "market"}


def _clean_tokens(name: str) -> list[str]:
    n = re.sub(r"@\s*\d+", " ", (name or "").lower())      # drop '@ 1' style suffixes
    n = re.sub(r"[^a-z0-9 ]", " ", n)
    return [t for t in n.split() if t]


def _team_candidates(team_name: str) -> set[str]:
    """Abbreviation/prefix forms a market name might use for a team. 'West Indies W' -> {wi, west,
    indies, wes, ind, westindies}; 'Ireland W' -> {ire, ireland, irel}."""
    words = [w for w in re.sub(r"[^a-z ]", " ", (team_name or "").lower()).split()
             if w not in ("w", "women", "a", "u19", "u23", "xi", "emerging")]
    cands: set[str] = set()
    if words:
        cands.add("".join(x[0] for x in words))            # initials: west indies -> wi
        cands.add("".join(words))                          # westindies
        for w in words:
            cands.add(w)
            if len(w) >= 3:
                cands.add(w[:3])
                cands.add(w[:4])
    return {c for c in cands if len(c) >= 2}


def _team_code(name: str, team_cands: list[set[str]]) -> str:
    """Which side (index) a market name references, as 't0'/'t1', or '' if none/ambiguous. A team
    TOKEN matches a candidate when it equals or starts with it — so the compact codes these markets use
    line up: 'irew'.startswith('ire'), 'wiw'.startswith('wi'), 'ire'=='ire'. Prefers the longest
    matched candidate; blank if two teams tie (ambiguous)."""
    toks = [t for t in _clean_tokens(name) if not t.isdigit()]
    best_i, best_len, tie = -1, 0, False
    for i, cands in enumerate(team_cands):
        m = 0
        for t in toks:
            for c in cands:
                if t == c or t.startswith(c):          # 'wiw'->'wi', 'irew'->'ire', 'ind'->'ind'
                    m = max(m, len(c))
        if m > best_len:
            best_i, best_len, tie = i, m, False
        elif m == best_len and m > 0 and i != best_i:
            tie = True
    if best_i < 0 or tie:
        return ""
    return f"t{best_i}"


def _category(toks: list[str], name_l: str) -> str:
    """Coarse market type. Order matters (specific before general)."""
    if "pship" in name_l or "partnership" in name_l:
        if "boundar" in name_l:
            return "pship_bnd"
        return "pship"
    if "lost to" in name_l and "ball" in name_l:
        return "wkt_balls"
    if "caught out" in name_l:
        return "caught"
    if "fall of" in name_l:
        return "fall"
    if "boundar" in name_l:
        return "boundaries"
    if re.search(r"\b(wkt|wicket)s?\b", name_l):
        return "wkt"
    if "only" in name_l and "over" in name_l:
        return "over_only"          # 'Nth Over Runs Only' = single over
    if "over" in name_l:
        return "over_total"         # 'N Over' / 'N over runs' = cumulative to N overs
    return "other"


# Individual-player prop keywords -> canonical prop code. Two books spell them differently
# ('M Pepper Runs' vs 'M Pepper run bhav'; 'P Walter Boundaries' vs 'P Walter boundaries').
_PLAYER_PROP = {"boundaries": "bnd", "boundary": "bnd", "bnd": "bnd",
                "runs": "runs", "run": "runs",
                "fours": "fours", "four": "fours",
                "sixes": "sixes", "six": "sixes"}


def _player_prop(toks: list[str]) -> tuple[str, str]:
    """If `toks` name an INDIVIDUAL-player prop ('M Pepper Runs', 'P Walter Boundaries', 'J Cox run
    bhav') return (surname, prop_code); else ('', ''). Pattern, precision-first: a single-letter alpha
    initial immediately followed by a >=3-char surname, PLUS a known prop keyword somewhere. The
    initial+surname shape is what keeps team codes ('ESS', 'IREW') and team/over markets from tripping
    this — those have no lone-letter initial. (Two-letter initials like 'MS Dhoni' are a deliberate
    miss for now: a miss is safe, a false structure is not.)"""
    prop = next((_PLAYER_PROP[t] for t in toks if t in _PLAYER_PROP), "")
    if not prop:
        return "", ""
    for i, t in enumerate(toks[:-1]):
        if len(t) == 1 and t.isalpha():
            surname = toks[i + 1]
            if len(surname) >= 3 and surname not in _PLAYER_PROP and not surname.isdigit():
                return surname, prop
    return "", ""


def _over_num(name_l: str) -> str:
    m = re.search(r"(\d+)\s*(?:st|nd|rd|th)?\s*over", name_l)
    return m.group(1) if m else ""


def _wkt_num(name_l: str) -> str:
    m = re.search(r"(\d+)\s*(?:st|nd|rd|th)?\s*(?:wkt|wicket)", name_l)
    if m:
        return m.group(1)
    m = re.search(r"(?:wkt|wicket)s?\s*(\d+)", name_l)
    return m.group(1) if m else ""


def market_signature(name: str, teams: list[str] | None = None) -> str:
    """A canonical key that the SAME market on two different books maps to. teams = the match's two
    side names (for team disambiguation); optional but strongly recommended — without it teams that
    differ only by side can't be separated by name (the line-gap guard is the only backstop then)."""
    toks = _clean_tokens(name)
    name_l = " ".join(toks)
    team = _team_code(name, [_team_candidates(t) for t in (teams or [])]) if teams else ""
    cat = _category(toks, name_l)
    over, wkt = _over_num(name_l), _wkt_num(name_l)
    if cat in ("over_total", "over_only") and over:
        return f"{cat}|ov{over}|{team}"
    if cat in ("wkt", "wkt_balls", "pship", "pship_bnd", "caught", "fall") and wkt:
        return f"{cat}|wk{wkt}|{team}"
    # individual-player prop ('M Pepper Runs' == 'M Pepper run bhav'): key on (prop, surname) so the
    # two books' different spellings align to a STRUCTURED key (not the raw| fuzzy bag). Only when it's
    # not an over/wkt-numbered market (those returned above). team tag guards same-surname/opposite-side.
    surname, prop = _player_prop(toks)
    if surname and not over and not wkt:
        return f"player_{prop}|{surname}|{team}"
    # fallback: content tokens (minus filler/team) so unknown markets self-match if named alike but
    # never cross a different type. Keep the team tag so player/other markets stay side-separated.
    content = sorted(t for t in toks if t not in _STOP and not t.isdigit())
    return f"raw|{'_'.join(content)}|{team}"


def is_player_prop(market: str) -> bool:
    """True for a market_signature() that keys an individual-player prop (runs/boundaries/etc.).
    Player props settle on ONE batter and are subject to void rules (did-not-bat/retired-hurt) that
    can differ across books — unlike session markets, which always settle. Callers that place real
    money treat these as a separate, more-conservative tier."""
    return market.startswith("player_")


def teams_from_label(match_label: str) -> list[str]:
    """['Ireland W','West Indies W'] from 'Ireland W v West Indies W'."""
    parts = re.split(r"\s+v(?:s)?\s+", (match_label or "").strip(), maxsplit=1)
    return [p.strip() for p in parts if p.strip()]


def semantic_key_for(match_label: str):
    """A name->key function for scan(key_fn=...) that aligns cross-book names for THIS match."""
    teams = teams_from_label(match_label)
    return lambda name: market_signature(name, teams)


@dataclass
class XCandidate:
    market: str                 # normalised market name
    edge_pct: float
    no_book: str                # back NO (under) here ...
    no_line: float
    no_dec: float
    no_event: str               # the NO book's OWN market name (books name the same market differently;
                                # placement must use each book's own string, not the normalised one)
    yes_book: str               # ... and back YES (over) here
    yes_line: float
    yes_dec: float
    yes_event: str              # the YES book's own market name
    no_size: float | None       # feed size behind each leg (None = unknown; Peach never feeds size)
    yes_size: float | None
    line_gap: float             # |sky_line - peach_line|; >0 means a middle bonus


def _best(quotes: dict, side: str):
    """(decimal, book, line, size, event) of the highest-paying `side` quote across books, or None."""
    best = None
    for book, sides in quotes.items():
        q = sides.get(side)
        if q is None:
            continue
        if best is None or q.decimal > best[0]:
            best = (q.decimal, book, q.line, getattr(q, "size", None), q.event)
    return best


def scan(sessions, min_edge_pct: float = 0.5, key_fn=None) -> list[XCandidate]:
    """Find cross-book session arbs in a snapshot's session quotes (already freshness-filtered).

    `key_fn(name)->str` groups a market across books. Default norm_market works when both books name a
    market alike (the aligned live feed). For a raw multi-match read where books name markets
    differently, pass semantic_key_for(match_label). The line-gap collision guard applies either way."""
    key_fn = key_fn or norm_market
    # group: market -> book -> side -> SessionQuote
    mk: dict = {}
    for s in sessions:
        mk.setdefault(key_fn(s.event), {}).setdefault(s.book, {})[s.side] = s

    out: list[XCandidate] = []
    for market, books in mk.items():
        present = [b for b in books if any(books[b].get(sd) for sd in ("yes", "no"))]
        if len(present) < 2:
            continue                                   # need two DIFFERENT books
        # representative line per book (yes side if present else no)
        lines = {b: (books[b].get("yes") or books[b].get("no")).line for b in present}
        lo_line, hi_line = min(lines.values()), max(lines.values())
        gap = hi_line - lo_line
        if gap > max(_COLL_ABS, _COLL_FRAC * max(abs(hi_line), 1.0)):
            continue                                   # name collision -> different markets, skip

        if gap <= _SAME_LINE:
            no = _best(books, "no")
            yes = _best(books, "yes")
        else:
            hi_book = max(lines, key=lines.get)
            lo_book = min(lines, key=lines.get)
            hn = books[hi_book].get("no")
            ly = books[lo_book].get("yes")
            no = (hn.decimal, hi_book, hn.line, getattr(hn, "size", None), hn.event) if hn else None
            yes = (ly.decimal, lo_book, ly.line, getattr(ly, "size", None), ly.event) if ly else None
        if not (no and yes):
            continue
        if no[1] == yes[1]:
            continue                                   # both legs same book = within-book overround, not x-book
        edge = (1.0 / (1.0 / no[0] + 1.0 / yes[0]) - 1.0) * 100.0
        if edge < min_edge_pct:
            continue
        out.append(XCandidate(market=market, edge_pct=round(edge, 3),
                              no_book=no[1], no_line=no[2], no_dec=no[0], no_event=no[4],
                              yes_book=yes[1], yes_line=yes[2], yes_dec=yes[0], yes_event=yes[4],
                              no_size=no[3], yes_size=yes[3], line_gap=round(gap, 2)))
    out.sort(key=lambda c: c.edge_pct, reverse=True)
    return out


def candidate_key(c: XCandidate) -> str:
    return f"{c.market}|{c.no_book}>{c.yes_book}"


def as_dict(c: XCandidate) -> dict:
    return asdict(c)


# ── Multi-match layer ─────────────────────────────────────────────────────────
# scan() answers "where are the arbs in THIS match's session quotes?". The feed
# only ever carries the ONE active match's quotes (odds_dashboard extracts only the
# active tab — see MULTIMATCH_NOTES.md), so scan() is single-match by construction.
# The two helpers below let the same detection core rank SEVERAL matches once quotes
# for more than one are available (whatever the source: a rotation, an extra reader,
# or a multi-match API). They add NO new pairing logic — every candidate still comes
# out of scan(), so the collision guard and the upstream freshness filter are intact.

@dataclass
class MatchCandidates:
    match: str                       # match label (e.g. "England W v India W")
    candidates: list[XCandidate]     # scan() output for this match, edge-sorted


@dataclass
class MatchRank:
    """One in-play match's cross-book-arb potential, for telling the human which
    match to align the placement tab to."""
    match: str
    n_candidates: int                # how many distinct x-book session arbs are live
    max_edge_pct: float              # the single best edge in this match
    total_edge_pct: float            # sum of edge% across candidates (count x size proxy)
    score: float                     # ranking score (see rank_matches)
    best: XCandidate | None          # the top candidate (None if match has none)


def scan_multi(matches: dict, min_edge_pct: float = 0.5) -> list[MatchCandidates]:
    """Run scan() over SEVERAL matches' session quotes at once.

    `matches` maps a match label -> that match's list[SessionQuote] (already
    freshness-filtered upstream, exactly like scan()'s input). Returns one
    MatchCandidates per match that has >= 1 candidate, ordered by the match's
    arb potential (see rank_matches) so the strongest match is first.

    scan() itself is untouched and still the single source of pairing truth."""
    out: list[MatchCandidates] = []
    for label, sessions in matches.items():
        cands = scan(sessions or [], min_edge_pct=min_edge_pct, key_fn=semantic_key_for(label))
        if cands:
            out.append(MatchCandidates(match=label, candidates=cands))
    order = {r.match: i for i, r in enumerate(rank_matches(matches, min_edge_pct))}
    out.sort(key=lambda mc: order.get(mc.match, 1_000_000))
    return out


def rank_matches(matches: dict, min_edge_pct: float = 0.5) -> list[MatchRank]:
    """Rank in-play matches by cross-book-arb potential so the human knows which
    match to switch the (single) placement tab to.

    Potential rewards BOTH the number of live edges and their size: `score` is the
    sum of edge% across a match's candidates, tie-broken by the single best edge.
    A match with three 2% edges (score 6) outranks one 5% edge (score 5), because
    more concurrent edges = more chances to align + place before any one decays.
    Matches with no candidate are dropped (nothing to act on)."""
    ranks: list[MatchRank] = []
    for label, sessions in matches.items():
        cands = scan(sessions or [], min_edge_pct=min_edge_pct, key_fn=semantic_key_for(label))
        if not cands:
            continue
        edges = [c.edge_pct for c in cands]
        max_edge = max(edges)
        total_edge = sum(edges)
        ranks.append(MatchRank(
            match=label, n_candidates=len(cands),
            max_edge_pct=round(max_edge, 3), total_edge_pct=round(total_edge, 3),
            score=round(total_edge, 3), best=cands[0]))
    ranks.sort(key=lambda r: (r.score, r.max_edge_pct), reverse=True)
    return ranks
