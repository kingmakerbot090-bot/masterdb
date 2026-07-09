"""Tests for exec_report.evaluate's LEGGED branch — the fallback that decides whether a missing
quote is a proven loss or an unobserved price.

Run: python test_exec_report.py   (exits 1 on failure, so a hook/CI can gate on it)

REGRESSION: a legged row whose premium quote was absent used to be charged the FULL premium stake
(naked-worst). Measured on the live export 2026-07-09, 14 of 43 cell-keys blinked out and back
2-6 times inside 70s while their book kept extracting sub-second — including "20 over ind" while
England were still batting, a market that cannot suspend or settle. One such blink booked -261.9
and turned a real +111.1 session into -150.8. Absence of a quote is not evidence of absence of a
market; only a leg absent >= LEG_GONE_S on a LIVE book is a genuine naked hold.
"""
import sys

from exec_report import evaluate, BOOK_FRESH_S, LEG_GONE_S

ok_all = True
fails = []


def check(name, got, exp):
    global ok_all
    ok = (abs(got - exp) < 1e-6) if isinstance(exp, float) else (got == exp)
    ok_all = ok_all and ok
    if not ok:
        fails.append(name)
    print(("OK  " if ok else "FAIL") + f" {name:56} got={got} exp={exp}")


def order(legs_now, surv_edge=None, prem_stake=250.0, prem_odds=2.0):
    """One shadow order, legged at L='1.0' unless surv_edge is given."""
    return {
        "v": 2, "t0": 0.0, "match": "A v B", "event": "10 over", "kind": "arb",
        "detected_edge": 2.0,
        "legs": {"prem": {"book": "SkyExch(Prem)", "side": "over", "line": 10.5,
                          "odds": prem_odds, "size": None},
                 "sess": {"book": "Peach", "side": "no", "line": 11.0, "rate": 100.0,
                          "odds": 2.0, "size": None}},
        "max_fillable": None,
        "stake": {"total": 500.0, "prem": prem_stake, "sess": 250.0,
                  "lock_profit": 0.0, "profit_pct": 0.0},
        "surv": {"1.0": surv_edge},
        "legs_now": {"1.0": legs_now},
    }


# ── the three ways a premium quote can be missing ────────────────────────────
# 1. Market really closed: absent >= LEG_GONE_S, book extracting fine -> a real naked hold.
gone = order({"prem": None, "sess": None, "prem_opp": None,
              "prem_gone_s": LEG_GONE_S + 0.5, "prem_book_age": 0.4})
ev = evaluate(gone, "1.0", override=0.0, naked="worst")
check("market closed on a live book -> naked-worst", ev["basis"], "naked-worst")
check("naked-worst charges the FULL premium stake", ev["pnl"], -250.0)

# 2. Cell blinked: absent < LEG_GONE_S on a fresh book -> we never saw the exit price.
blink = order({"prem": None, "sess": None, "prem_opp": None,
               "prem_gone_s": 0.25, "prem_book_age": 0.4})
ev = evaluate(blink, "1.0", override=0.0, naked="worst")
check("REGRESSION blink is unmeasured, not a loss", ev["basis"], "unmeasured-blink")
check("REGRESSION blink is NOT charged the stake", ev["pnl"], None)

# 3. Whole book died: we know nothing about any of its prices.
dead = order({"prem": None, "sess": None, "prem_opp": None,
              "prem_gone_s": 5.0, "prem_book_age": BOOK_FRESH_S + 1.0})
ev = evaluate(dead, "1.0", override=0.0, naked="worst")
check("dead book -> unmeasured, not a loss", ev["basis"], "unmeasured-dead-book")
check("dead book is NOT charged the stake", ev["pnl"], None)

# A dead book outranks a long absence: with nothing being scraped, "absent 5s" means nothing.
check("dead book beats gone>=LEG_GONE_S", evaluate(dead, "1.0", override=0.0)["pnl"], None)

# 4. Pre-fix orders carry no presence data at all -> unmeasured, never charged.
legacy = order({"prem": None, "sess": None, "prem_opp": None})
ev = evaluate(legacy, "1.0", override=0.0, naked="worst")
check("legacy order (no presence data) -> unmeasured", ev["basis"], "unmeasured-legacy")
check("legacy order is NOT charged the stake", ev["pnl"], None)

# ── an observable exit price still wins over every fallback ──────────────────
# Unwind a 250 stake @2.0 against an opposite quote of 2.0: back 250 the other way, pay 500 out,
# receive 500 whichever side lands -> P&L exactly 0. The fallbacks must never reach this row.
exitable = order({"prem": 2.0, "sess": None, "prem_opp": 2.0,
                  "prem_gone_s": 0.0, "prem_book_age": 0.3})
ev = evaluate(exitable, "1.0", override=0.0, naked="worst")
check("opposite quote present -> measured", ev["basis"], "measured")
check("symmetric unwind costs nothing", ev["pnl"], 0.0)

# A margin-loaded opposite quote costs real money: opp 1.8 -> o2 = 250*2/1.8 = 277.8, pnl = -27.8
loaded = order({"prem": 1.91, "sess": None, "prem_opp": 1.8,
                "prem_gone_s": 0.0, "prem_book_age": 0.3})
ev = evaluate(loaded, "1.0", override=0.0, naked="worst")
check("margin-loaded unwind books a real loss", ev["pnl"] < 0, True)
check("...but far smaller than the full stake", ev["pnl"] > -250.0, True)

# ── a blink must not be able to mask a genuine naked hold ────────────────────
# `est` mode still applies to a REAL close (it is only an alternative naked model), and still
# must not apply to a blink.
ev = evaluate(gone, "1.0", override=0.0, naked="est")
check("est mode still models a real close", ev["basis"], "est")
ev = evaluate(blink, "1.0", override=0.0, naked="est")
check("est mode does not resurrect a blink", ev["pnl"], None)

# ── cashed rows are untouched by any of this ─────────────────────────────────
cashed = order({"prem": 2.0, "sess": 2.0, "prem_opp": 1.8,
                "prem_gone_s": 0.0, "prem_book_age": 0.3}, surv_edge=1.5)
ev = evaluate(cashed, "1.0", override=0.0)
check("surviving arb still cashes", ev["outcome"], "cashed")
check("cashed row keeps a real pnl", isinstance(ev["pnl"], float), True)

# not checked at this horizon -> no row at all
check("unchecked horizon -> None", evaluate(cashed, "3.0", override=0.0), None)


print()
if ok_all:
    print("ALL PASSED")
else:
    print(f"SOME FAILURES: {', '.join(fails)}")
    sys.exit(1)
