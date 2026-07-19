"""Tests for hedge_engine + live_bridge — the cross-format math must be exactly right.

Run: python test_hedge_engine.py   (exits 1 on failure, so a hook/CI can gate on it)

The cases marked REGRESSION each correspond to a confirmed bug that fabricated an arb:
a "locked profit" signal on a position where BOTH legs could lose.
"""
import sys

from hedge_engine import (
    PremiumQuote, SessionQuote, session_rate_to_decimal, implied_prob,
    classify, find_hedges, find_arbs_aligned, _same_market, _quantity, max_fillable_stake,
    match_started,
)
import live_bridge

ok_all = True
fails = []


def check(name, got, exp):
    global ok_all
    ok = (abs(got - exp) < 1e-6) if isinstance(exp, float) else (got == exp)
    ok_all = ok_all and ok
    if not ok:
        fails.append(name)
    print(("OK  " if ok else "FAIL") + f" {name:52} got={got} exp={exp}")


# ── rate / probability math ──────────────────────────────────────────────────
check("rate 90 -> 1.90",  session_rate_to_decimal(90),  1.90)
check("rate 110 -> 2.10", session_rate_to_decimal(110), 2.10)
check("implied 2.00",     round(implied_prob(2.00), 3), 0.5)

# ── classify: complement, middle, gap, direction ─────────────────────────────
p = PremiumQuote("e", 41.5, "over", 2.10)
s = SessionQuote("e", 42, "no", 100)
h = classify(p, s)
check("over/NO clean -> arb", h.kind, "arb")
check("edge ~2.38%", h.edge_pct, round((1 - (1 / 2.10 + 1 / 2.00)) * 100, 2))
check("profit positive", h.stake_split(1000)["profit"] > 0, True)
check("stake_split sums to total", round(sum([h.stake_split(1000)["premium_stake"],
                                              h.stake_split(1000)["session_stake"]]), 2), 1000.0)
check("no-edge negative", classify(PremiumQuote("e", 41.5, "over", 1.90), s).edge_pct < 0, True)
check("under/YES clean -> arb", classify(PremiumQuote("e", 41.5, "under", 2.05),
                                         SessionQuote("e", 41, "yes", 100)).kind, "arb")
check("NO above ceil -> middle", classify(p, SessionQuote("e", 43, "no", 100)).kind, "middle")
check("NO below ceil -> gap",    classify(p, SessionQuote("e", 41, "no", 100)).kind, "gap")
check("wrong side -> None", classify(p, SessionQuote("e", 42, "yes", 100)) is None, True)
check("different event -> None", classify(p, SessionQuote("other", 42, "no", 100)) is None, True)

hedges = find_hedges([PremiumQuote("e", 41.5, "over", 2.10), PremiumQuote("e", 41.5, "over", 1.90)],
                     [SessionQuote("e", 42, "no", 100), SessionQuote("e", 41, "no", 100)])
check("find_hedges drops gaps + no-edge", len(hedges), 1)

# ── max_fillable_stake: unknown must never mean unlimited ────────────────────
check("both sizes -> min", max_fillable_stake(
    classify(PremiumQuote("e", 41.5, "over", 2.10, size=900.0),
             SessionQuote("e", 42, "no", 100, size=400.0))), 400.0)
check("one size unknown -> None", max_fillable_stake(
    classify(PremiumQuote("e", 41.5, "over", 2.10, size=900.0),
             SessionQuote("e", 42, "no", 100))) is None, True)
check("zero cap stays zero (suspended)", max_fillable_stake(
    classify(PremiumQuote("e", 41.5, "over", 2.10, size=0.0),
             SessionQuote("e", 42, "no", 100, size=400.0))), 0.0)

# ── REGRESSION C1: over-number alone is not identity ─────────────────────────
# In a chase both teams' 10-over lines sit within the line-scale guard's 2-run tolerance.
# Pairing them yields a confident "arb" whose legs settle on DIFFERENT innings.
eng = PremiumQuote("10 over eng", 78.5, "over", 2.05)
ind_sess = SessionQuote("10 over ind", 79, "no", 100)
eng_sess = SessionQuote("10 over eng", 79, "no", 100)
check("C1 cross-team over NOT same market", _same_market(eng, ind_sess), False)
check("C1 same-team over IS same market",   _same_market(eng, eng_sess), True)
check("C1 cross-team yields no hedge", len(find_arbs_aligned([eng], [ind_sess])), 0)
check("C1 same-team still detected",   len(find_arbs_aligned([eng], [eng_sess])), 1)
# Premium spells the team out, session abbreviates it — must still pair.
check("C1 'bangladesh' == 'ban'",
      _same_market(PremiumQuote("30 over bangladesh", 141.5, "over", 2.0),
                   SessionQuote("30 over ban", 142, "no", 100)), True)
# A teamless key can't be proven cross-team; keep pairing it (status quo, documented).
check("C1 teamless over still pairs",
      _same_market(PremiumQuote("25 over", 141.5, "over", 2.0),
                   SessionQuote("25 over ban", 142, "no", 100)), True)
# "total odd" is a different sub-market, not a team.
check("C1 'total odd' != team over",
      _same_market(PremiumQuote("40 over total odd", 141.5, "over", 2.0),
                   SessionQuote("40 over ban", 142, "no", 100)), False)

# ── REGRESSION C4: runs vs balls vs wickets are incommensurable ──────────────
check("quantity runs",  _quantity("tector runs"), "runs")
check("quantity balls", _quantity("tector ball"), "balls")
check("quantity wkts",  _quantity("2 wkt"), "wickets")
check("C4 runs vs balls NOT same market",
      _same_market(PremiumQuote("tector runs", 24.5, "over", 2.05),
                   SessionQuote("tector ball", 24, "no", 100)), False)
check("C4 runs vs runs IS same market",
      _same_market(PremiumQuote("tector runs", 24.5, "over", 2.05),
                   SessionQuote("tector runs", 25, "no", 100)), True)

# Struct-only keys ("2 wkt") were invisible to the aligned matcher: the token filter strips
# every word in them, then demands a non-empty remainder.
check("wicket market pairs on identical key",
      _same_market(PremiumQuote("2 wkt", 87.5, "over", 2.08),
                   SessionQuote("2 wkt", 88, "no", 100)), True)
check("wicket arb is detected",
      len(find_arbs_aligned([PremiumQuote("2 wkt", 87.5, "over", 2.08)],
                            [SessionQuote("2 wkt", 88, "no", 100)])), 1)
check("2 wkt vs 3 wkt NOT same market",
      _same_market(PremiumQuote("2 wkt", 87.5, "over", 2.08),
                   SessionQuote("3 wkt", 88, "no", 100)), False)

# ── REGRESSION C7: a score with no over-decimal silently disabled ALL detection ──
check("C7 score-only 'Ireland 61/3' + overs -> live", match_started("Ireland 61/3", "7.4/20 Ov"), True)
check("C7 score with overs inline -> live", match_started("Zimbabwe 23.6"), True)
check("C7 no over info anywhere -> not live", match_started("Ireland 61/3"), False)
check("C7 pre-match 0.0 overs -> not live", match_started("Ireland 0/0", "0.0/20 Ov"), False)
check("C7 empty -> not live", match_started("", ""), False)

# ── REGRESSION C6: bad data must not become a confident number ───────────────
check("implausible premium decimal -> None",
      classify(PremiumQuote("e", 41.5, "over", 1.001), s) is None, True)
check("absurd premium decimal -> None",
      classify(PremiumQuote("e", 41.5, "over", 40.0), s) is None, True)
check("absurd session rate -> None",
      classify(p, SessionQuote("e", 42, "no", 900)) is None, True)
check("zero session rate -> None",
      classify(p, SessionQuote("e", 42, "no", 0)) is None, True)
check("normal quotes still classify", classify(p, s) is not None, True)
# A monstrous edge sorts to the TOP of the list; it is the likeliest to be fictional.
# NB: find_arbs_aligned pairs on 3+-char tokens, so these need realistic event keys.
_hi = PremiumQuote("tector runs", 41.5, "over", 7.0)     # edge ~35% -> artifact
_ok = PremiumQuote("tector runs", 41.5, "over", 2.10)    # edge ~2.4% -> plausible
_sq = SessionQuote("tector runs", 42, "no", 100)
check("edge above cap is dropped", len(find_arbs_aligned([_hi], [_sq])), 0)
check("ordinary edge survives",    len(find_arbs_aligned([_ok], [_sq])), 1)

# ── REGRESSION C3: a missing rate must not become 100 (decimal 2.00) ─────────
check("C3 missing norm -> None", live_bridge._rate(None, 42) is None, True)
check("C3 missing line -> None", live_bridge._rate(90, None) is None, True)
check("C3 real rate passes through", live_bridge._rate(90, 42), 90.0)
check("C3 norm==line -> standard 100", live_bridge._rate(42, 42), 100.0)

# ── REGRESSION C2: premium under-leg must use the UNDER line ─────────────────
# skyexch emits back=overLine, lay=underLine. Collapsing them prices the under leg wrong.
check("C2 over line from back",  live_bridge._prem_line(31.5, None), 31.5)
check("C2 under line from lay",  live_bridge._prem_line(30.0, None), 30.0)
check("C2 line<=0 rejected",     live_bridge._prem_line(0, None) is None, True)
check("C2 falls back to name-parsed line", live_bridge._prem_line(None, 41.5), 41.5)

# ── Per-book freshness: a DEAD book reports every cell as lag 0 (maximally fresh) ────
# Cell lag is measured against the book's own latest change, so when a book stops being
# scraped its cells freeze together and look pristine. Only book_age can see that.
def _snap_with(book_age):
    import json, tempfile, pathlib
    d = {"active": "A v B", "fmt": 20, "score": "A 12.3", "overs": "12.3/20 Ov", "last6": [],
         "ts": "x", "stale_sites": [], "book_age": book_age,
         "data": {"11 over": {
             "SkyExch(Prem)": [41.5, 41.5, None, None, 2.10, 1.90, 0.0, None, None],
             "TomExch":       [43, 42, 43, 42, None, None, 0.0, None, None]}}}
    p = pathlib.Path(tempfile.mkdtemp()) / "live_odds.json"
    p.write_text(json.dumps(d), encoding="utf-8")
    old_e, old_f = live_bridge.EXPORT, live_bridge.FRESH_S
    live_bridge.EXPORT, live_bridge.FRESH_S = p, 10 ** 9
    try:
        return live_bridge.get_snapshot()
    finally:
        live_bridge.EXPORT, live_bridge.FRESH_S = old_e, old_f

check("live books -> arb detected",
      len(find_arbs_aligned(*(lambda s: (s.premiums, s.sessions))(
          _snap_with({"SkyExch(Prem)": 1.2, "TomExch": 1.5})))), 1)
check("DEAD book (14s) dropped though cell lag is 0",
      len(_snap_with({"SkyExch(Prem)": 1.2, "TomExch": 14.0}).sessions), 0)
check("dead book -> no arb",
      len(find_arbs_aligned(*(lambda s: (s.premiums, s.sessions))(
          _snap_with({"SkyExch(Prem)": 1.2, "TomExch": 14.0})))), 0)
check("feed without book_age -> old behaviour (compat)",
      len(_snap_with({}).sessions), 2)
check("overs flows from the export", _snap_with({}).overs, "12.3/20 Ov")

print()
if ok_all:
    print("ALL PASSED")
    sys.exit(0)
# A red run used to print this and exit 0, so any hook or CI gate saw green.
print(f"SOME FAILURES ({len(fails)}): " + ", ".join(fails))
sys.exit(1)
