"""Tests for the multi-match cross-book layer (execbot/xbook_scan.scan_multi / rank_matches).

Same script style + minimal SessionQuote stand-in as test_xbook_scan.py. All offline, fake
data only — nothing touches the live feed. Run: python test_xbook_multi.py
"""
from dataclasses import dataclass

from execbot.xbook_scan import scan, scan_multi, rank_matches


@dataclass
class Q:                      # minimal SessionQuote stand-in (matches test_xbook_scan.py)
    event: str
    line: float
    side: str
    rate: float
    book: str
    size: float | None = None

    @property
    def decimal(self):
        return round(1.0 + self.rate / 100.0, 4)


def q(book, ev, line, side, rate, size=None):
    return Q(ev, line, side, rate, book, size)


checks = 0
def ok(name, got, exp):
    global checks
    checks += 1
    status = "OK  " if got == exp else "FAIL"
    print(f"{status} {name:<58} got={got} exp={exp}")
    assert got == exp, name


# ── Fixtures: several matches, each a list of SessionQuotes ────────────────────
# Match A: one clean same-line +2.5% arb (matched dec 2.05 both legs -> 2.05/2 - 1).
match_a = [
    q("SkyExch", "66 over ind",     248, "no",  105),   # dec 2.05  <- best NO
    q("SkyExch", "66 over ind",     248, "yes",  90),   # dec 1.90
    q("Peach",   "66 over ind w 2", 248, "no",   90),   # dec 1.90
    q("Peach",   "66 over ind w 2", 248, "yes", 105),   # dec 2.05  <- best YES
]
# Match B: TWO smaller +1.5% arbs (two different markets) -> higher count/total, lower peak.
match_b = [
    q("SkyExch", "10 over eng", 95, "no", 103), q("SkyExch", "10 over eng", 95, "yes", 100),  # 1.5%
    q("Peach",   "10 over eng", 95, "no", 100), q("Peach",   "10 over eng", 95, "yes", 103),
    q("SkyExch", "smith run",   40, "no", 103), q("SkyExch", "smith run",   40, "yes", 100),  # 1.5%
    q("Peach",   "smith run",   40, "no", 100), q("Peach",   "smith run",   40, "yes", 103),
]
# Match C: books agree -> no arb at all.
match_c = [
    q("SkyExch", "5 wkt", 60, "no", 100), q("SkyExch", "5 wkt", 60, "yes", 100),
    q("Peach",   "5 wkt", 60, "no", 100), q("Peach",   "5 wkt", 60, "yes", 100),
]
matches = {"A_ind": match_a, "B_eng": match_b, "C_flat": match_c}


# ── scan_multi returns candidates per match, labelled, arb-less matches dropped ─
mc = scan_multi(matches, min_edge_pct=0.5)
ok("scan_multi drops arb-less match C", {m.match for m in mc}, {"A_ind", "B_eng"})
labels = [m.match for m in mc]
ok("scan_multi labels each match", all(isinstance(m.match, str) for m in mc), True)

# per-match candidate lists equal calling scan() on that match alone (no new pairing logic)
by_label = {m.match: m.candidates for m in mc}
ok("A candidates == scan(A)", len(by_label["A_ind"]), len(scan(match_a, 0.5)))
ok("B has two candidates", len(by_label["B_eng"]), 2)
# scan_multi groups by the SEMANTIC signature (so differently-named books align); the readable book
# market names are preserved on the legs (no_event/yes_event).
ok("A candidate group-key is the semantic signature", by_label["A_ind"][0].market.startswith("over_total|ov66"), True)
ok("A candidate keeps the readable book market", by_label["A_ind"][0].no_event, "66 over ind")

# ── ranking: B (two edges, higher total) outranks A (one bigger edge) ──────────
ranks = rank_matches(matches, min_edge_pct=0.5)
ok("rank drops arb-less match C", {r.match for r in ranks}, {"A_ind", "B_eng"})
ok("rank sorted by score desc", [r.match for r in ranks], ["B_eng", "A_ind"])
rb = next(r for r in ranks if r.match == "B_eng")
ra = next(r for r in ranks if r.match == "A_ind")
ok("B has 2 candidates", rb.n_candidates, 2)
ok("A has 1 candidate", ra.n_candidates, 1)
ok("B total_edge > A total_edge", rb.total_edge_pct > ra.total_edge_pct, True)
ok("A max_edge > B max_edge (bigger single edge)", ra.max_edge_pct > rb.max_edge_pct, True)
ok("rank exposes best candidate", ra.best == by_label["A_ind"][0], True)
ok("scan_multi order matches rank order", labels, ["B_eng", "A_ind"])

# ── a single dominant edge outranks many tiny ones (size still matters) ────────
big = {
    "huge": [q("SkyExch", "x", 50, "no", 130), q("SkyExch", "x", 50, "yes", 90),    # 15%
             q("Peach",   "x", 50, "no",  90), q("Peach",   "x", 50, "yes", 130)],  # dec 2.3 both legs
    "twosmall": match_b,                                                            # 3.0% total
}
rb2 = rank_matches(big, 0.5)
ok("one huge edge outranks two small", rb2[0].match, "huge")

# ── isolation: one match's quotes never pair against another's ─────────────────
# Same market NAME in two different matches, cross rates that WOULD arb if merged.
cross = {
    "m1": [q("SkyExch", "shared mkt", 50, "no", 120), q("SkyExch", "shared mkt", 50, "yes", 120)],
    "m2": [q("Peach",   "shared mkt", 50, "no", 120), q("Peach",   "shared mkt", 50, "yes", 120)],
}
# Each match alone has only ONE book -> scan() yields nothing; merging would fabricate an arb.
ok("no cross-match pairing (m1 empty)", len(scan(cross["m1"], 0.5)), 0)
ok("no cross-match pairing (m2 empty)", len(scan(cross["m2"], 0.5)), 0)
ok("scan_multi keeps matches isolated", len(scan_multi(cross, 0.5)), 0)

# ── empty / degenerate inputs are safe ─────────────────────────────────────────
ok("empty dict -> no candidates", scan_multi({}, 0.5), [])
ok("empty dict -> no ranks", rank_matches({}, 0.5), [])
ok("match with empty quote list is dropped", scan_multi({"z": []}, 0.5), [])

# ── min_edge_pct threshold is honoured per match ───────────────────────────────
# A/B's edges are all < 5%, so a 5% floor leaves nothing; match A still clears a 2% floor.
ok("floor 5%% leaves no A/B edges", {r.match for r in rank_matches(matches, 5.0)}, set())
ok("floor 2%% keeps only match A", {r.match for r in rank_matches(matches, 2.0)}, {"A_ind"})

# ── _confident tiers: structured vs raw| vs player-prop (void-leg) tier ─────────
from execbot.multi_run import _confident
from execbot.xbook_scan import XCandidate

def cand(market, edge, gap=0.0):
    return XCandidate(market=market, edge_pct=edge, no_book="SkyExch", no_line=50, no_dec=2.0,
                      no_event="x", yes_book="Peach", yes_line=50, yes_dec=2.0, yes_event="y",
                      no_size=None, yes_size=None, line_gap=gap)

ok("structured same-line clears 1.2%",  _confident(cand("over_total|ov6|t1", 1.5), 1.2, 0.5), True)
ok("structured below floor rejected",   _confident(cand("over_total|ov6|t1", 0.9), 1.2, 0.5), False)
ok("structured middle (gap) rejected",  _confident(cand("over_total|ov6|t1", 3.0, gap=2.0), 1.2, 0.5), False)
ok("raw| always rejected",              _confident(cand("raw|whatever|", 9.0), 1.2, 0.5), False)
ok("player prop OFF by default",        _confident(cand("player_bnd|walter|", 5.0), 1.2, 0.5), False)
ok("player prop ON but below player floor",
   _confident(cand("player_bnd|walter|", 2.0), 1.2, 0.5, place_player_props=True, player_edge=3.0), False)
ok("player prop ON and clears player floor",
   _confident(cand("player_bnd|walter|", 3.5), 1.2, 0.5, place_player_props=True, player_edge=3.0), True)
ok("player prop ON still needs same-line",
   _confident(cand("player_runs|pepper|", 5.0, gap=2.0), 1.2, 0.5, place_player_props=True, player_edge=3.0), False)

print(f"\nALL PASSED ({checks} checks)")
