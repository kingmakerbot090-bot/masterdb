"""Precision tests for the cross-book market-name matcher (execbot/xbook_scan.market_signature).
Built from REAL Sky + Peach market names (Ireland W v West Indies W, England W v India W). The bar is
PRECISION: same market on two books -> same signature; DIFFERENT markets -> different signatures, ALWAYS
(a wrong pairing fabricates a phantom arb = real loss)."""
from dataclasses import dataclass
from execbot.xbook_scan import market_signature, semantic_key_for, scan, teams_from_label

IRE = ["Ireland W", "West Indies W"]
ENG = ["England W", "India W"]

checks = 0
def ok(name, got, exp):
    global checks; checks += 1
    print(f"{'OK  ' if got==exp else 'FAIL'} {name:<58} got={got!r} exp={exp!r}")
    assert got == exp, name

def same(name, a, b, teams):
    ok(name, market_signature(a, teams) == market_signature(b, teams), True)

def diff(name, a, b, teams):
    ok(name, market_signature(a, teams) != market_signature(b, teams), True)


# ── teams parsing ─────────────────────────────────────────────────────────────
ok("teams from label", teams_from_label("Ireland W v West Indies W"), IRE)

# ── SAME market across books MUST share a signature ───────────────────────────
same("50-over: Sky compact vs Peach spelled", "50 Over IREW", "50 over runs IRE W", IRE)
same("50-over: Peach 'run bhav' filler",      "50 Over IREW", "50 over run bhav IRE W", IRE)
same("50-over: Peach section-dup ' 2'",       "50 over runs IRE W", "50 over runs IRE W 2", IRE)
same("46-over cross-book",                    "46 Over IREW", "46 over run IRE W", IRE)
same("England 65-over cross-book",            "65 over ind", "65 over ind w 2", ENG)
same("single-over cross naming",              "34th Over Runs Only WIW", "34 over runs only WI W", IRE)
same("wkt market cross naming",               "6th Wkt IREW", "6 wkt IRE W", IRE)

# ── DIFFERENT markets MUST NOT collide ────────────────────────────────────────
diff("different TEAM (IRE vs WI)",            "50 Over IREW", "50 Over WIW", IRE)
diff("total vs single-over same number",      "50 Over IREW", "50th Over Runs Only IREW", IRE)
diff("different over number",                 "34th Over Runs Only WIW", "35th Over Runs Only WIW", IRE)
diff("different wkt number",                  "6th Wkt IREW", "7th Wkt IREW", IRE)
diff("wkt vs pship-boundaries same wkt",      "6th Wkt IREW", "6th Wkt Pship Boundaries IREW", IRE)
diff("wkt vs wkt-balls same wkt",             "6th Wkt IREW", "6th Wkt Lost To IREW Balls", IRE)
diff("over-runs vs a wkt market",             "50 Over IREW", "5th Wkt IREW", IRE)

# ── signature components sanity ───────────────────────────────────────────────
ok("over_total signature shape", market_signature("50 Over IREW", IRE), "over_total|ov50|t0")
ok("over_only signature shape",  market_signature("34th Over Runs Only WIW", IRE), "over_only|ov34|t1")
ok("wkt signature shape",        market_signature("6th Wkt IREW", IRE), "wkt|wk6|t0")
ok("pship_bnd signature shape",  market_signature("7th Wkt Pship Boundaries IREW", IRE), "pship_bnd|wk7|t0")
ok("WI team resolves to t1",     market_signature("46th Over Runs Only WIW", IRE), "over_only|ov46|t1")

# ── player props: cross-book spellings align to a STRUCTURED player_ key (real Surrey v Essex) ──
from execbot.xbook_scan import is_player_prop
SUR = ["Surrey", "Essex"]
same("player runs cross-book (Pepper)",  "M Pepper Runs", "M Pepper run bhav", SUR)
same("player boundaries cross-book",     "P Walter Boundaries", "P Walter boundaries", SUR)
same("player runs cross-book (Cox)",     "J Cox Runs", "J Cox run bhav", SUR)
ok("player-runs signature shape",  market_signature("M Pepper Runs", SUR).startswith("player_runs|pepper|"), True)
ok("player-bnd signature shape",   market_signature("P Walter Boundaries", SUR).startswith("player_bnd|walter|"), True)
ok("player prop is NOT raw|",      market_signature("M Pepper run bhav", SUR).startswith("raw|"), False)
ok("is_player_prop true",          is_player_prop(market_signature("J Cox Runs", SUR)), True)
ok("is_player_prop false on over", is_player_prop(market_signature("50 Over IREW", IRE)), False)
diff("different players not paired",      "M Pepper Runs", "J Cox Runs", SUR)
diff("runs vs boundaries not paired",     "M Pepper Runs", "M Pepper Boundaries", SUR)
# team/over markets must NOT be misread as player props (no lone-letter initial in 'ESS'/'6 over')
ok("team code not a player prop", is_player_prop(market_signature("6 over run bhav ESS", SUR)), False)
ok("team boundaries not a player prop", is_player_prop(market_signature("6 over boundaries ESS", SUR)), False)

# ── end-to-end: scan() with the semantic key pairs the real Ireland markets ───
@dataclass
class Q:
    event: str; line: float; side: str; rate: float; book: str; size: float = None
    @property
    def decimal(self): return round(1.0 + self.rate/100.0, 4)

# A SAME-line rate disagreement (the shape that actually locks): Sky '50 Over IREW' line 243 at even
# money (yes/no dec 2.0) vs Peach '50 over runs IRE W' same line 243 but rate-skewed (yes 90 -> dec 1.9,
# no 110 -> dec 2.1). Best NO across books = Peach (2.1), best YES = Sky (2.0) -> 1/2.1+1/2.0=0.976 -> +2.4%.
ireland = [
    Q("50 Over IREW", 243, "yes", 100, "SkyExch"), Q("50 Over IREW", 243, "no", 100, "SkyExch"),
    Q("50 over runs IRE W", 243, "yes", 90, "Peach"), Q("50 over runs IRE W", 243, "no", 110, "Peach"),
]
res = scan(ireland, min_edge_pct=0.5, key_fn=semantic_key_for("Ireland W v West Indies W"))
ok("semantic scan pairs the 50-over market", len(res), 1)
if res:
    ok("cross-book legs (Sky+Peach)", {res[0].no_book, res[0].yes_book}, {"SkyExch", "Peach"})
    ok("edge is positive", res[0].edge_pct > 0, True)

# same quotes with the OLD exact-name key -> NO pairing (proves the matcher is what fixed it)
res_old = scan(ireland, min_edge_pct=0.5)
ok("old exact-name key pairs nothing", len(res_old), 0)

# DIFFERENT-team quotes must NOT pair even at same over/line proximity
mixed = [
    Q("50 Over IREW", 243, "yes", 100, "SkyExch"), Q("50 Over IREW", 243, "no", 100, "SkyExch"),
    Q("50 over runs WI W", 244, "yes", 90, "Peach"), Q("50 over runs WI W", 244, "no", 110, "Peach"),
]
res_mix = scan(mixed, min_edge_pct=0.5, key_fn=semantic_key_for("Ireland W v West Indies W"))
ok("different teams NOT paired (no phantom)", len(res_mix), 0)

print(f"\nALL PASSED ({checks} checks)")
