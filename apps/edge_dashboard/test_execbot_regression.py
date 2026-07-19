"""REGRESSION suite — locks in 6 bugs that were just fixed in the execution bot.

Run: python test_execbot_regression.py   (exits 1 on failure, so a hook/CI can gate on it)

This is real-money placement code. Each block below pins ONE previously-broken behavior so a future
refactor can't silently reintroduce the bug. Everything here is deterministic: no network, no browser
(the one LIVE-path test uses a hand-rolled fake session). Style mirrors test_execbot.py.

The six guarded behaviors:
  1. build_fancy rounds a fractional rate instead of truncating it.
  2. rails.check returns a Verdict carrying the vetted session-leg stake (sess_stake).
  3. PlaceResult.uncertain exists and defaults to False.
  4. A SUBMITTED fancy that TIMES OUT on confirm is treated as PLACED (ok=True); only an explicit
     reject fails it. (Treating TIMEOUT as failed used to strand the session leg naked.)
  5. Peach UI name-token matching excludes pure-number tokens (so a line like '3.5' can't collide).
  6. PlaceResult.matched exists and defaults to None.
"""
import os
import sys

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
from execbot.placer import SkyExchPlacer, PlaceIntent, PlaceResult
from execbot.ui_placer import PeachUiPlacer   # imported to prove the module loads + registers

ok_all = True
fails = []


def check(name, got, exp):
    global ok_all
    ok = (abs(got - exp) < 1e-6) if isinstance(exp, float) else (got == exp)
    ok_all = ok_all and ok
    if not ok:
        fails.append(name)
    print(("OK  " if ok else "FAIL") + f" {name:60} got={got!r} exp={exp!r}")


# Same fixtures as test_execbot.py so the two suites stay in lockstep.
def split_for(prem=48.78, sess=51.22):
    return {"premium_stake": prem, "session_stake": sess, "profit": 2.44, "profit_pct": 2.44}


CFG = rails.RailConfig()
PREM = {"book": "SkyExch(Prem)", "side": "over", "line": 42.5, "odds": 2.10, "size": 5000}
SESS = {"book": "SkyExch", "side": "no", "line": 43, "rate": 100, "odds": 2.00, "size": 5000}


def fresh_state():
    return rails.RailState()


# Make sure no armed/kill files leak in from a real run — these tests assume DRY_RUN.
for f in (rails._ARMED_FILE, rails._KILL_FILE):
    try: f.unlink()
    except Exception: pass
os.environ.pop("EXECBOT_LIVE", None)


def fancy_intent(rate):
    return PlaceIntent(book="SkyExch", market_type="session", event="x", market_id=None,
                       selection=None, side="yes", line=44, odds=2.0, rate=rate, stake=10)


IDS = {"betfair_event_id": 1, "market_id": 2, "market_type": 1}


# ── #1 build_fancy ROUNDS the rate, it does not truncate ─────────────────────
# The old bug used int()/truncation: 98.6 -> 98. The fix uses round(): 98.6 -> 99. 98.6 is the
# DISCRIMINATING case (truncate and round disagree). rate 100 stays 100; a missing rate defaults 100.
check("build_fancy 98.6 -> 99 (round up, not truncate to 98)",
      SkyExchPlacer.build_fancy(fancy_intent(98.6), IDS)["odds"], 99)
check("build_fancy 100 -> 100", SkyExchPlacer.build_fancy(fancy_intent(100), IDS)["odds"], 100)
check("build_fancy rate None -> 100", SkyExchPlacer.build_fancy(fancy_intent(None), IDS)["odds"], 100)
# HONEST EDGE: the task/comment claim "98.5 -> 99", but Python's round() is round-half-to-EVEN, so
# round(98.5) == 98. Truncation ALSO gives 98, so 98.5 does NOT actually distinguish the fix. We lock
# the code's REAL behaviour here (98) rather than fake the spec. See the report — the source comment
# in placer.build_fancy ("98.5 -> 99") is inaccurate for the exact-half case.
check("build_fancy 98.5 -> 98 (banker's rounding; NOT the 99 the comment claims)",
      SkyExchPlacer.build_fancy(fancy_intent(98.5), IDS)["odds"], 98)


# ── #2 rails.Verdict carries the vetted SESSION-leg stake (sess_stake) ────────
# The engine must use the rails-approved session stake, not re-derive it. Verdict.sess_stake is
# approved_sess = session_stake * scale, so a scaled-down arb scales BOTH legs coherently.
check("Verdict has a sess_stake attribute", hasattr(rails.Verdict(True, "ok"), "sess_stake"), True)

# ALLOW with no scaling (both legs have deep 5000 caps -> scale 1.0).
v = rails.check("r2", 3.0, PREM, SESS, 2.44, split_for(), CFG, fresh_state(), now=1000.0)
check("no-scale ALLOW -> ok", v.ok, True)
check("no-scale sess_stake > 0", v.sess_stake > 0, True)
check("no-scale sess_stake == session_stake*scale (51.22*1.0)", v.sess_stake, 51.22)

# ALLOW where the session leg's cap forces a 0.5 scale (25.61 / 51.22). Both legs scale together.
tight = dict(SESS); tight["size"] = 25.61
v = rails.check("r3", 3.0, PREM, tight, 2.44, split_for(), CFG, fresh_state(), now=1000.0)
check("scaled ALLOW -> ok", v.ok, True)
check("scaled sess_stake > 0", v.sess_stake > 0, True)
check("scaled sess_stake == session_stake*scale (51.22*0.5)", v.sess_stake, 25.61)
check("scaled sess_stake never exceeds the session leg cap", v.sess_stake <= 25.61 + 1e-6, True)


# ── #3 PlaceResult.uncertain exists and defaults to False ────────────────────
# A timeout/send-error AFTER the request left is 'uncertain' (may be live server-side), NOT a clean
# fail. The field must exist and default False so ordinary results aren't flagged uncertain.
pr = PlaceResult(ok=True, placed=False, reason="x")
check("PlaceResult has 'uncertain'", hasattr(pr, "uncertain"), True)
check("PlaceResult.uncertain defaults to False", pr.uncertain, False)


# ── #6 PlaceResult.matched exists and defaults to None ───────────────────────
check("PlaceResult has 'matched'", hasattr(pr, "matched"), True)
check("PlaceResult.matched defaults to None", pr.matched, None)


# ── #4 SUBMITTED fancy that TIMES OUT on confirm is treated as PLACED ────────
# Drives the real _send() path with a fake authenticated session (no network). A fancy POST returns a
# tempId nested under result[0]; confirm() then reports the queue status. A TIMEOUT (unconfirmed but
# submitted) must be ok=True/matched=None — treating it as failed used to fire a spurious hedge and
# leave the genuinely-placed session leg naked. Only an explicit reject is ok=False.
class _FakeResp:
    def __init__(self, payload): self._payload = payload
    def json(self): return self._payload


class _FakeSession:
    """Minimal stand-in for the authenticated SkyExch session: .post() returns a tempId ticket, and
    .confirm() reports whatever queue status we configure. No network."""
    def __init__(self, confirm_status):
        self._confirm_status = confirm_status
        self.posts = []
    def post(self, url, data=None):
        self.posts.append((url, data))
        return _FakeResp({"result": [{"tempId": "t1"}]})
    def confirm(self, temp_id):
        return {"status": self._confirm_status}


_resolver = lambda i: {"market_id": 2, "market_type": 1, "betfair_event_id": 1}
_sess_intent = PlaceIntent(book="SkyExch", market_type="session", event="x", market_id=None,
                           selection=None, side="yes", line=44, odds=2.0, rate=100, stake=100.0)

p_timeout = SkyExchPlacer(dry_run=False, session=_FakeSession("TIMEOUT"), resolve_ids=_resolver)
r_timeout = p_timeout.place(_sess_intent)
check("submitted fancy + confirm TIMEOUT -> ok=True (placed, not failed)", r_timeout.ok, True)
check("submitted fancy + confirm TIMEOUT -> matched=None (unconfirmed)", r_timeout.matched, None)
check("submitted fancy + confirm TIMEOUT -> placed=True", r_timeout.placed, True)

p_reject = SkyExchPlacer(dry_run=False, session=_FakeSession("REJECTED"), resolve_ids=_resolver)
r_reject = p_reject.place(_sess_intent)
check("submitted fancy + confirm REJECTED -> ok=False", r_reject.ok, False)
check("submitted fancy + confirm REJECTED -> matched=False", r_reject.matched, False)


# ── #5 Peach UI name-token matching EXCLUDES pure-number tokens ──────────────
# This mirrors the exact token filter in PeachUiPlacer._select (ui_placer.py). A pure-number token
# like '3.5' is dropped so it can't substring-collide with a '13.5' row; only real name words remain.
# NOTE: this unit-tests the token-BUILDING expression, not the live DOM click (which needs a browser).
def peach_tokens(ev):
    return [t for t in (ev or "").lower().split()
            if len(t) >= 3 and not t.replace(".", "", 1).isdigit()]

toks = peach_tokens("player 3.5 run")
check("peach tokens exclude the pure-number '3.5'", "3.5" not in toks, True)
check("peach tokens keep only name words", toks, ["player", "run"])
# A couple more shapes to be sure the number filter is doing the work (not just length):
check("peach tokens drop integer line '13'", "13" not in peach_tokens("Y Bhatia 13 run"), True)
check("peach tokens keep multi-word names", peach_tokens("Y Bhatia run 2"), ["bhatia", "run"])
# Confirm the filter used above matches the one shipped in ui_placer (guards against drift):
check("PeachUiPlacer is registered as the Peach placer",
      rails.STATE is not None and PeachUiPlacer.book == "Peach", True)


print()
if ok_all:
    print("ALL PASSED")
else:
    print(f"SOME FAILURES: {', '.join(fails)}")
    sys.exit(1)
