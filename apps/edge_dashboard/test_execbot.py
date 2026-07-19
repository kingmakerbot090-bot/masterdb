"""Tests for the execution bot's SAFETY RAILS and dry-run flow.

Run: python test_execbot.py   (exits 1 on failure, so a hook/CI can gate on it)

These rails are the only thing standing between "arb detected" and "real money out the door", so
they are tested hard: every BLOCK reason, the liquidity cap, the exposure ceiling, the dedup gate,
and the fact that a fresh process is DRY-RUN and cannot go live without the armed file + env.
"""
import os
import sys
import time

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")   # ₹ in messages vs Windows cp1252
except Exception:
    pass

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from execbot import rails

# TEST ISOLATION: redirect the kill/arm switches to a throwaway dir so a test run can't clobber the
# REAL state/execbot_KILL or execbot_ARMED (rails reads them as live module globals).
import tempfile as _tf, pathlib as _pl
_TSTATE = _pl.Path(_tf.mkdtemp(prefix="execbot_test_state_"))
rails._KILL_FILE = _TSTATE / "execbot_KILL"
rails._ARMED_FILE = _TSTATE / "execbot_ARMED"
from execbot.placer import SkyExchPlacer, PlaceIntent, make_placer

ok_all = True
fails = []


def check(name, got, exp):
    global ok_all
    ok = (abs(got - exp) < 1e-6) if isinstance(exp, float) else (got == exp)
    ok_all = ok_all and ok
    if not ok:
        fails.append(name)
    print(("OK  " if ok else "FAIL") + f" {name:56} got={got!r} exp={exp!r}")


def split_for(prem=48.78, sess=51.22):
    return {"premium_stake": prem, "session_stake": sess, "profit": 2.44, "profit_pct": 2.44}


CFG = rails.RailConfig()
PREM = {"book": "SkyExch(Prem)", "side": "over", "line": 42.5, "odds": 2.10, "size": 5000}
SESS = {"book": "SkyExch", "side": "no", "line": 43, "rate": 100, "odds": 2.00, "size": 5000}


def fresh_state():
    return rails.RailState()


# Make sure no armed/kill files leak in from a real run.
for f in (rails._ARMED_FILE, rails._KILL_FILE):
    try: f.unlink()
    except Exception: pass
os.environ.pop("EXECBOT_LIVE", None)

# ── mode: a fresh process is DRY-RUN and cannot go live by accident ──────────
check("fresh process is DRY-RUN", rails.resolved_mode(), rails.DRY_RUN)
os.environ["EXECBOT_LIVE"] = "1"
check("env alone does NOT arm live", rails.resolved_mode(), rails.DRY_RUN)
rails._ARMED_FILE.parent.mkdir(parents=True, exist_ok=True)
rails._ARMED_FILE.write_text("1")
check("armed file + env => LIVE", rails.resolved_mode(), rails.LIVE)
rails._ARMED_FILE.unlink()
check("remove armed file => DRY-RUN again", rails.resolved_mode(), rails.DRY_RUN)
os.environ.pop("EXECBOT_LIVE", None)

# ── the happy path: an eligible arb is ALLOWED with a sane stake ─────────────
v = rails.check("k1", 3.0, PREM, SESS, 2.44, split_for(), CFG, fresh_state(), now=1000.0)
check("eligible arb -> ALLOW", v.ok, True)
check("approved stake ~= premium_stake (fits caps)", round(v.stake, 2), 48.78)

# ── every BLOCK reason fires ─────────────────────────────────────────────────
v = rails.check("k", 3.0, PREM, SESS, 0.5, split_for(), CFG, fresh_state(), now=1000.0)
check("edge below floor -> BLOCK", v.ok, False)

v = rails.check("k", 0.4, PREM, SESS, 2.44, split_for(), CFG, fresh_state(), now=1000.0)
check("not persisted -> BLOCK", v.ok, False)

st = fresh_state(); st.last_placed["k"] = 999.0
v = rails.check("k", 3.0, PREM, SESS, 2.44, split_for(), CFG, st, now=1001.0)   # 1s < 5s reopen gap
check("standing arb within reopen gap -> BLOCK", v.ok, False)
v2 = rails.check("k", 3.0, PREM, SESS, 2.44, split_for(), CFG, st, now=1010.0)  # 11s > gap
check("same arb after reopen gap -> ALLOW", v2.ok, True)

st = fresh_state(); st.bets_this_session = CFG.max_bets_per_session
v = rails.check("k", 3.0, PREM, SESS, 2.44, split_for(), CFG, st, now=1000.0)
check("session bet cap -> BLOCK", v.ok, False)

no_size = dict(SESS); no_size["size"] = None
v = rails.check("k", 3.0, PREM, no_size, 2.44, split_for(), CFG, fresh_state(), now=1000.0)
check("a leg has no published size -> BLOCK (never bet blind)", v.ok, False)

suspended = dict(SESS); suspended["size"] = 0.0
v = rails.check("k", 3.0, PREM, suspended, 2.44, split_for(), CFG, fresh_state(), now=1000.0)
check("a leg cap is 0 (suspended) -> BLOCK", v.ok, False)

st = fresh_state(); st.in_flight = CFG.max_in_flight - 10   # only ₹10 of headroom
v = rails.check("k", 3.0, PREM, SESS, 2.44, split_for(), CFG, st, now=1000.0)
check("would exceed in-flight cap -> BLOCK", v.ok, False)

rails._KILL_FILE.write_text("1")
v = rails.check("k", 3.0, PREM, SESS, 2.44, split_for(), CFG, fresh_state(), now=1000.0)
check("kill switch -> BLOCK", v.ok, False)
rails._KILL_FILE.unlink()

# ── liquidity cap: stake scales DOWN to fit the smaller leg, never up ────────
tight = dict(SESS); tight["size"] = 20.0                    # session leg can only take ₹20
v = rails.check("k", 3.0, PREM, tight, 2.44, split_for(), CFG, fresh_state(), now=1000.0)
check("tight leg -> stake capped to fit", v.ok, True)
check("capped stake <= tight leg size", v.stake <= 20.0 + 1e-6, True)
check("capped stake > 0", v.stake > 0, True)

tiny = dict(SESS); tiny["size"] = 0.3                        # forces stake below ₹1 min
v = rails.check("k", 3.0, PREM, tiny, 2.44, split_for(), CFG, fresh_state(), now=1000.0)
check("cap forces sub-₹1 stake -> BLOCK", v.ok, False)

# ── book MINIMUM stake (dynamic per leg): stake must clear each book's published min ──
sess_hi_min = dict(SESS); sess_hi_min["min"] = 80.0          # session leg min ₹80 > ~₹51 split
v = rails.check("k", 3.0, PREM, sess_hi_min, 2.44, split_for(), CFG, fresh_state(), now=1000.0)
check("session stake below book min -> BLOCK", v.ok, False)
prem_hi_min = dict(PREM); prem_hi_min["min"] = 80.0          # premium leg min ₹80 > ~₹49 split
v = rails.check("k", 3.0, prem_hi_min, SESS, 2.44, split_for(), CFG, fresh_state(), now=1000.0)
check("premium stake below book min -> BLOCK", v.ok, False)
ok_min = dict(SESS); ok_min["min"] = 10.0                    # min ₹10 < split, fine
v = rails.check("k", 3.0, PREM, ok_min, 2.44, split_for(), CFG, fresh_state(), now=1000.0)
check("stake clears book min -> ALLOW", v.ok, True)

# ── request builders reproduce the CAPTURED real bets byte-for-byte ──────────
# (captured 2026-07-12 from manual ₹10 bets on SkyExch — a fancy and a sportsbook one)
fi = PlaceIntent(book="SkyExch", market_type="session", event="x", market_id=None, selection=None,
                 side="yes", line=44, odds=2.0, rate=100, stake=10)
built_f = SkyExchPlacer.build_fancy(fi, {"betfair_event_id": 35812116, "market_id": 3105172, "market_type": 1})
cap_f = {"eventType": 4, "eventId": 35812116, "marketId": 3105172, "sideType": 1,
         "runs": 44, "odds": 100, "stake": 10, "marketType": 1}
check("build_fancy reproduces the captured fancy bet", built_f, cap_f)

si = PlaceIntent(book="SkyExch(Prem)", market_type="premium", event="x", market_id=None,
                 selection=None, side="over", line=175.5, odds=1.6, rate=None, stake=10)
built_s = SkyExchPlacer.build_sportsbook(
    si, {"sb_event_id": 5170081, "market_id": "904396263", "selection_id": 2367228765,
         "betfair_event_id": 35812116}, 1783840560500)
cap_s = {"apiSiteType": 2, "eventType": 4, "eventId": 5170081, "marketId": "904396263",
         "selectionId": 2367228765, "odds": 1.6, "stake": 10, "betfairEventId": 35812116,
         "handicap": 0, "timestamp": 1783840560500}
check("build_sportsbook reproduces the captured sportsbook bet", built_s, cap_s)
check("fancy lay side -> sideType 2", SkyExchPlacer.build_fancy(
    PlaceIntent("SkyExch", "session", "x", None, None, "no", 44, 2.0, 100, 10),
    {"betfair_event_id": 1, "market_id": 2, "market_type": 1})["sideType"], 2)

# ── dry-run builds the real request but sends nothing; LIVE needs a session ──
intent = PlaceIntent(book="SkyExch", market_type="premium", event="42 run", market_id=None,
                     selection=None, side="over", line=42.5, odds=2.10, rate=None, stake=48.78)
dry = SkyExchPlacer(dry_run=True).place(intent)
check("dry-run place -> ok, nothing placed", (dry.ok, dry.placed), (True, False))
live = SkyExchPlacer(dry_run=False).place(intent)          # no session provided
check("LIVE place without a session -> refuses (ok=False)", live.ok, False)
check("LIVE place without a session -> placed nothing", live.placed, False)

check("make_placer strips (Prem) -> SkyExch", make_placer("SkyExch(Prem)").book, "SkyExch")
try:
    make_placer("Nonsense")
    check("unmapped book raises", False, True)
except KeyError:
    check("unmapped book raises", True, True)

# Tom/Peach are ROUTED but not READY (API not captured): describe in dry-run, refuse live.
from execbot.placer import book_ready
check("SkyExch is ready (captured)", book_ready("SkyExch"), True)
check("SkyExch(Prem) is ready", book_ready("SkyExch(Prem)"), True)
check("TomExch routed but NOT ready", book_ready("TomExch"), False)
check("Peach routed but NOT ready", book_ready("Peach"), False)
_tom = make_placer("TomExch", dry_run=False)
_ti = PlaceIntent("TomExch", "session", "x", None, None, "yes", 44, 2.0, 100, 100.0)
check("Tom LIVE place refuses (uncaptured)", _tom.place(_ti).ok, False)
check("Tom dry-run still describes (points shown)",
      make_placer("TomExch").place(_ti).raw["stake_points"], 1.0)   # Tom ₹100 -> 1 pt

# ── points <-> INR: the money-unit boundary (a stake field is POINTS, not rupees) ──
from execbot import points as _pts
check("Sky: ₹100 -> 10 points", _pts.points_for_inr("SkyExch", 100), 10.0)
check("Sky(Prem) shares the Sky scale", _pts.points_for_inr("SkyExch(Prem)", 100), 10.0)
check("Tom: ₹100 -> 1 point", _pts.points_for_inr("TomExch", 100), 1.0)
check("Peach(diamond): ₹100 -> 400 points", _pts.points_for_inr("Peach", 100), 400.0)
check("unknown book -> None (never place blind)", _pts.points_for_inr("LuckyExch", 100), None)
check("size points -> INR (Sky 500pts = ₹5000)", _pts.inr_for_points("SkyExch", 500), 5000.0)
check("unconvertible size stays None", _pts.inr_for_points("SkyExch", None), None)

# the ACTUAL built request must carry POINTS, not the ₹ intent (₹100 on Sky -> stake 10)
_prem_ids = {"sb_event_id": 5170081, "market_id": "904396263", "selection_id": 2367228765,
             "betfair_event_id": 35812116}
p = SkyExchPlacer(dry_run=True, session=None, resolve_ids=lambda i: _prem_ids, clock=lambda: 111)
r = p.place(PlaceIntent("SkyExch(Prem)", "premium", "x", None, None, "over", 42.5, 1.9, None, 100.0))
check("built premium stake is POINTS (₹100 -> 10)", r.raw["built_request"]["stake"], 10.0)
check("describe exposes stake_points", r.raw["stake_points"], 10.0)
check("describe keeps stake_inr", r.raw["stake_inr"], 100.0)
p2 = SkyExchPlacer(dry_run=True, session=None,
                   resolve_ids=lambda i: {"market_id": 3105172, "market_type": 1, "betfair_event_id": 35812116})
r2 = p2.place(PlaceIntent("SkyExch", "session", "x", None, None, "yes", 44, 2.0, 100, 100.0))
check("built fancy stake is POINTS (₹100 -> 10)", r2.raw["built_request"]["stake"], 10.0)

# ── premium PRICE GUARD: bet at fresh odds, abort if drifted adversely > tolerance ──
def _mk_prem(fresh_odds):
    ids = {"sb_event_id": 5170081, "market_id": "904396263", "selection_id": 2367228765,
           "betfair_event_id": 35812116, "odds": fresh_odds}
    return SkyExchPlacer(dry_run=True, resolve_ids=lambda i, d=ids: d, clock=lambda: 111, price_tol=0.03)
_pi = PlaceIntent("SkyExch(Prem)", "premium", "x", None, None, "over", 42.5, 2.10, None, 100.0)  # detection 2.10
check("premium odds drifted down >3% -> refuse", _mk_prem(1.80).place(_pi).ok, False)
_rok = _mk_prem(2.08).place(_pi)                                # 2.08 within 3% of 2.10
check("premium within tol -> ok", _rok.ok, True)
check("premium bets at FRESH odds (2.08), not stale 2.10", _rok.raw["built_request"]["odds"], 2.08)
check("premium odds moved UP (better) -> ok", _mk_prem(2.30).place(_pi).ok, True)

print()
if ok_all:
    print("ALL PASSED")
else:
    print(f"SOME FAILURES: {', '.join(fails)}")
    sys.exit(1)
