"""Tests for the cross-book session-arb scanner (execbot/xbook_scan.py)."""
from dataclasses import dataclass

from execbot.xbook_scan import scan, norm_market, _COLL_ABS


@dataclass
class Q:                      # minimal SessionQuote stand-in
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


# ── norm strips Peach suffixes so the same market lines up ─────────────────────
ok("norm drops ' w 2' suffix", norm_market("66 over ind w 2"), "66 over ind")
ok("norm keeps player name", norm_market("Y Bhatia run"), "y bhatia run")

# ── a genuine same-line rate disagreement -> arb ──────────────────────────────
# Sky NO(under 248)@dec2.1, Peach YES(over 248)@dec2.0 => 1/2.1+1/2.0=0.976 => +2.4% edge
sess = [
    q("SkyExch", "66 over ind",   248, "no",  110),   # dec 2.1
    q("SkyExch", "66 over ind",   248, "yes",  90),   # dec 1.9
    q("Peach",   "66 over ind w 2", 248, "no",  90),  # dec 1.9
    q("Peach",   "66 over ind w 2", 248, "yes", 100), # dec 2.0
]
res = scan(sess, min_edge_pct=0.5)
ok("same-line disagreement found", len(res), 1)
if res:
    c = res[0]
    ok("picks best NO (Sky 2.1)", (c.no_book, c.no_dec), ("SkyExch", 2.1))
    ok("picks best YES (Peach 2.0)", (c.yes_book, c.yes_dec), ("Peach", 2.0))
    ok("edge ~ +2.4%", 2.0 < c.edge_pct < 2.8, True)
    ok("legs are cross-book", c.no_book != c.yes_book, True)

# ── no disagreement (both books identical fair prices) -> no arb ───────────────
flat = [
    q("SkyExch", "70 over ind", 262, "no", 100), q("SkyExch", "70 over ind", 262, "yes", 100),
    q("Peach",   "70 over ind", 262, "no", 100), q("Peach",   "70 over ind", 262, "yes", 100),
]
ok("flat identical books -> no arb", len(scan(flat, 0.5)), 0)

# ── COLLISION GUARD: same name, wildly different lines -> different markets ─────
collide = [
    q("SkyExch", "sharma run", 33, "no", 200), q("SkyExch", "sharma run", 33, "yes", 100),
    q("Peach",   "sharma run",  3, "no", 100), q("Peach",   "sharma run",  3, "yes", 200),
]
# Despite juicy-looking cross rates, the 33-vs-3 line gap must suppress it (phantom arb).
ok("collision (33 vs 3 line) suppressed", len(scan(collide, 0.5)), 0)

# ── single book only -> nothing (need two different books) ─────────────────────
one = [q("SkyExch", "5 wkt", 269, "no", 200), q("SkyExch", "5 wkt", 269, "yes", 200)]
ok("single-book -> no arb", len(scan(one, 0.5)), 0)

# ── DIFF-line within guard: must hedge NO@higher-line + YES@lower-line ─────────
# Sky line 6, Peach line 7 (gap 1 <= COLL_ABS). Higher line = Peach(7): back NO there;
# lower line = Sky(6): back YES there. Both @2.2 -> +9% and a middle bonus between 6 and 7.
diff = [
    q("SkyExch", "pship bnd", 6, "no", 100), q("SkyExch", "pship bnd", 6, "yes", 120),  # yes dec 2.2
    q("Peach",   "pship bnd", 7, "no", 120), q("Peach",   "pship bnd", 7, "yes", 100),  # no  dec 2.2
]
r2 = scan(diff, 0.5)
ok("diff-line arb found", len(r2), 1)
if r2:
    ok("NO leg on higher line (Peach 7)", (r2[0].no_book, r2[0].no_line), ("Peach", 7)),
    ok("YES leg on lower line (Sky 6)", (r2[0].yes_book, r2[0].yes_line), ("SkyExch", 6))
    ok("line_gap reported", r2[0].line_gap, 1.0)

print(f"\nALL PASSED ({checks} checks)")
