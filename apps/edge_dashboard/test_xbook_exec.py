"""Tests for the cross-book session executor's ORCHESTRATION (execbot/xbook_exec.py).
Fake placers — nothing real is placed. Covers sizing, gates, Sky-first ordering, arm-gating,
match-shape, persistence, and legging->halt."""
import os
from execbot.xbook_scan import XCandidate
from execbot.placer import PlaceResult, PlaceIntent
from execbot import rails, xbook_exec

# TEST ISOLATION: redirect the kill/arm switches to a throwaway dir. These tests write AND unlink them,
# and rails reads them as live module globals — without this, a test run would clobber the REAL
# state/execbot_KILL, silently clearing a live safety halt (this actually happened once).
import tempfile as _tf, pathlib as _pl
_TSTATE = _pl.Path(_tf.mkdtemp(prefix="execbot_test_state_"))
rails._KILL_FILE = _TSTATE / "execbot_KILL"
rails._ARMED_FILE = _TSTATE / "execbot_ARMED"

checks = 0
def ok(name, got, exp):
    global checks; checks += 1
    print(f"{'OK  ' if got==exp else 'FAIL'} {name:<54} got={got} exp={exp}")
    assert got == exp, name


def cand(edge=3.0, no_book="SkyExch", yes_book="Peach"):
    return XCandidate(market="66 over ind", edge_pct=edge,
                      no_book=no_book, no_line=248, no_dec=2.1, no_event="66 over ind",
                      yes_book=yes_book, yes_line=248, yes_dec=2.0, yes_event="66 over ind w 2",
                      no_size=None, yes_size=None, line_gap=0.0)


class FakePlacer:
    def __init__(self, book, results):
        self.book = book
        self.results = list(results)
        self.calls = []
    def place(self, intent: PlaceIntent):
        self.calls.append(("place", intent.side, intent.stake))
        return self.results.pop(0)
    def hedge_exit(self, intent: PlaceIntent):
        self.calls.append(("hedge", intent.side, intent.stake))
        return self.results.pop(0)


def make_exec(sky_results, peach_results, dry=True, edge_floor=1.0):
    ex = xbook_exec.XBookExecutor(dry_run=dry, total_stake_inr=200.0, min_edge_pct=edge_floor,
                                  reopen_gap_s=0.0, min_present_s=2.0)
    sky = FakePlacer("SkyExch", sky_results)
    peach = FakePlacer("Peach", peach_results)
    ex.bot._placer_for = lambda book, d, session, eid: sky if book == "SkyExch" else peach
    ex.bot._ensure_live_session = lambda m: None
    ex.bot._ensure_peach_session = lambda: _FakePeachSess()
    ex._fresh_edge = lambda key: cand()          # edge still valid unless a test overrides
    return ex, sky, peach


class _FakePeachSess:
    def match_slug(self): return "4/999"         # a match tab (alignment passes when peach_eid=None)


def arm_live():
    """Force rails.resolved_mode()==LIVE for a test (real-money path)."""
    rails._ARMED_FILE.write_text("test-arm", encoding="utf-8")
    os.environ["EXECBOT_LIVE"] = "1"

def disarm():
    os.environ.pop("EXECBOT_LIVE", None)
    if rails._ARMED_FILE.exists(): rails._ARMED_FILE.unlink()

def make_exec_live(sky_results, peach_results, edge_floor=1.0):
    arm_live()
    ex, sky, peach = make_exec(sky_results, peach_results, dry=False, edge_floor=edge_floor)
    return ex, sky, peach


R_OK = lambda m=True: PlaceResult(True, True, "accepted", matched=m, latency_ms=10)
R_FAIL = PlaceResult(False, False, "rejected", matched=False, latency_ms=10)
PRESENT = 99.0          # bypass the persistence window in most tests

disarm()                # clean slate: no stray arm file / EXECBOT_LIVE from a prior run
if rails._KILL_FILE.exists(): rails._KILL_FILE.unlink()

# ── sizing equalises the return ───────────────────────────────────────────────
ex, _, _ = make_exec([], [])
sn, sy = ex.sizes(cand())
ok("stakes sum to total", round(sn+sy, 2), 200.0)
ok("returns equalised (no*dec==yes*dec)", round(sn*2.1, 1), round(sy*2.0, 1))

# ── happy path: Sky first, then Peach, dry -> XARB_BUILT ───────────────────────
ex, sky, peach = make_exec([R_OK(True)], [R_OK(True)], dry=True)
rec = ex.execute(cand(), "England W v India W", present_s=PRESENT)
ok("dry lock -> XARB_BUILT", rec["event_type"], "XARB_BUILT")
ok("Sky leg placed FIRST", sky.calls[0][:2], ("place", "no"))
ok("Peach leg placed after", peach.calls[0][:2], ("place", "yes"))

# ── ARM GATE: want_live but NOT armed -> stays dry (no real send) ──────────────
if rails._KILL_FILE.exists(): rails._KILL_FILE.unlink()
ex, sky, peach = make_exec([R_OK(True)], [R_OK(True)], dry=False)   # dry_run=False = want_live
rec = ex.execute(cand(), "m", present_s=PRESENT)
ok("unarmed want_live -> live flag False", rec["live"], False)
ok("unarmed -> XARB_BUILT not LOCKED", rec["event_type"], "XARB_BUILT")

# ── PERSISTENCE: below min_present_s -> not placed ────────────────────────────
ex, sky, peach = make_exec([R_OK()], [R_OK()])
rec = ex.execute(cand(), "m", present_s=0.5)
ok("not persisted -> not_persisted", rec["event_type"], "not_persisted")
ok("no Sky call when not persisted", len(sky.calls), 0)

# ── SHAPE: two non-Sky+Peach books -> refuse ──────────────────────────────────
ex, sky, peach = make_exec([R_OK()], [R_OK()])
rec = ex.execute(cand(no_book="SkyExch", yes_book="TomExch"), "m", present_s=PRESENT)
ok("wrong shape (Sky+Tom) -> refuse", rec["event_type"], "wrong_shape")

# ── below floor -> nothing placed ─────────────────────────────────────────────
ex, sky, peach = make_exec([R_OK()], [R_OK()])
rec = ex.execute(cand(edge=0.2), "m", present_s=PRESENT)
ok("below floor -> no placement", rec["event_type"], "below_floor")
ok("no Sky call when below floor", len(sky.calls), 0)

# ── Sky fails -> Peach NOT placed (no naked leg) ──────────────────────────────
ex, sky, peach = make_exec([R_FAIL], [R_OK()])
rec = ex.execute(cand(), "m", present_s=PRESENT)
ok("sky fail -> sky_failed", rec["event_type"], "sky_failed")
ok("peach NOT placed after sky fail", len(peach.calls), 0)
ok("in_flight released on sky fail", ex.bot.state.in_flight, 0.0)

# ── Sky UNCERTAIN (LIVE) -> kill switch engaged, Peach not placed, exposure HELD ──
if rails._KILL_FILE.exists(): rails._KILL_FILE.unlink()
ex, sky, peach = make_exec_live([PlaceResult(False, False, "timeout", uncertain=True, latency_ms=9000)], [R_OK()])
rec = ex.execute(cand(), "m", present_s=PRESENT)
ok("live sky uncertain -> sky_UNCERTAIN", rec["event_type"], "sky_UNCERTAIN")
ok("kill switch engaged on live uncertain", rails._KILL_FILE.exists(), True)
ok("peach not placed on uncertain", len(peach.calls), 0)
ok("exposure HELD on uncertain (>0)", ex.bot.state.in_flight > 0, True)
disarm(); rails._KILL_FILE.unlink()

# ── DRY uncertain must NOT engage the kill switch (no real position) ───────────
if rails._KILL_FILE.exists(): rails._KILL_FILE.unlink()
ex, sky, peach = make_exec([PlaceResult(False, False, "timeout", uncertain=True, latency_ms=9000)], [R_OK()])
rec = ex.execute(cand(), "m", present_s=PRESENT)
ok("dry uncertain -> sky_UNCERTAIN", rec["event_type"], "sky_UNCERTAIN")
ok("dry uncertain does NOT kill", rails._KILL_FILE.exists(), False)

# ── kill switch present -> refuse ─────────────────────────────────────────────
rails._KILL_FILE.write_text("test")
ex, sky, peach = make_exec([R_OK()], [R_OK()])
rec = ex.execute(cand(), "m", present_s=PRESENT)
ok("kill file -> killed", rec["event_type"], "killed")
ok("nothing placed under kill", len(sky.calls), 0)
rails._KILL_FILE.unlink()

# ── LEGGED (LIVE): Sky matched, Peach fails -> HALT (kill) + naked hold, NO hedge ─
ex, sky, peach = make_exec_live([R_OK(True)], [R_FAIL])
rec = ex.execute(cand(), "m", present_s=PRESENT)
ok("live sky ok + peach fail -> LEGGED_NAKED", rec["event_type"], "LEGGED_NAKED")
ok("kill engaged on live legged", rails._KILL_FILE.exists(), True)
ok("NO hedge placed (halt not hedge)", len([c for c in sky.calls if c[0]=="hedge"]), 0)
ok("naked position recorded", rec["naked"]["book"], "SkyExch")
ok("in_flight released on legged", ex.bot.state.in_flight, 0.0)
disarm(); rails._KILL_FILE.unlink()

# ── LEGGED (DRY): nothing placed -> would_leg_dry, NO kill (the phantom-kill bug) ─
ex, sky, peach = make_exec([R_OK(True)], [R_FAIL])
rec = ex.execute(cand(), "m", present_s=PRESENT)
ok("dry sky ok + peach fail -> would_leg_dry", rec["event_type"], "would_leg_dry")
ok("dry legged does NOT kill the run", rails._KILL_FILE.exists(), False)
ok("in_flight released on dry legged", ex.bot.state.in_flight, 0.0)

# ── edge collapses AFTER Sky matched (dry) -> would_leg_dry, Peach not placed ──
ex, sky, peach = make_exec([R_OK(True)], [R_OK()])
seq = [cand(), None]                              # pre-Sky ok; post-Sky edge gone
ex._fresh_edge = lambda key: seq.pop(0)
rec = ex.execute(cand(), "m", present_s=PRESENT)
ok("edge collapse post-Sky (dry) -> would_leg_dry", rec["event_type"], "would_leg_dry")
ok("peach NOT placed when edge gone", len(peach.calls), 0)
if rails._KILL_FILE.exists(): rails._KILL_FILE.unlink()

# ── edge gone BEFORE Sky -> nothing placed ────────────────────────────────────
ex, sky, peach = make_exec([R_OK()], [R_OK()])
ex._fresh_edge = lambda key: None
rec = ex.execute(cand(), "m", present_s=PRESENT)
ok("edge gone pre-Sky -> edge_gone_pre", rec["event_type"], "edge_gone_pre")
ok("no Sky placement when edge gone pre", len(sky.calls), 0)

# ── EXPOSURE cap: pre-loaded in_flight blocks a new Sky leg ────────────────────
ex, sky, peach = make_exec([R_OK()], [R_OK()])
ex.bot.state.in_flight = ex.bot.cfg.max_in_flight   # already at ceiling
rec = ex.execute(cand(), "m", present_s=PRESENT)
ok("at exposure ceiling -> exposure_cap", rec["event_type"], "exposure_cap")
ok("no Sky placement at ceiling", len(sky.calls), 0)

# ── SESSION cap: bets_this_session at max blocks ──────────────────────────────
ex, sky, peach = make_exec([R_OK()], [R_OK()])
ex.bot.state.bets_this_session = ex.bot.cfg.max_bets_per_session
rec = ex.execute(cand(), "m", present_s=PRESENT)
ok("at session cap -> session_cap", rec["event_type"], "session_cap")

# ── presence tracking helper ──────────────────────────────────────────────────
ex, _, _ = make_exec([], [])
ex.note_presence(["a|x>y"], now=100.0)
ok("present_s grows from first-seen", ex.present_s("a|x>y", now=105.0), 5.0)
ex.note_presence([], now=110.0)                  # vanished -> forgotten
ok("presence reset when absent", ex.present_s("a|x>y", now=115.0), 0.0)

# ── liquidity capping: stakes scale down to fit both legs' max, keeping the ratio ─
ex, _, _ = make_exec([], [])
c = cand()
c.no_size, c.yes_size = 40.0, 1000.0        # NO leg max ₹40 is the binding cap
sn, sy = ex._cap_to_liquidity(c, *ex.sizes(c))
ok("capped NO stake <= its max", sn <= 40.0 + 0.01, True)
ok("cap preserves equalised ratio", round(sn*c.no_dec, 1), round(sy*c.yes_dec, 1))
c2 = cand()
c2.no_size = c2.yes_size = None             # no caps -> unchanged
ok("no caps -> stakes unchanged", ex._cap_to_liquidity(c2, 97.5, 102.5), (97.5, 102.5))

if rails._KILL_FILE.exists(): rails._KILL_FILE.unlink()
print(f"\nALL PASSED ({checks} checks)")
