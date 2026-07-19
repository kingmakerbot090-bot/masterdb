"""Tests for the per-match placement wiring (execbot/multi_exec.MultiMatchExecutor). Fakes only — no
CDP, no browser, nothing placed. Verifies it binds the RIGHT Peach tab + passes the match's Sky eid,
and that the fresh-edge reader re-reads both books for the specific match."""
from dataclasses import dataclass
import execbot.multi_exec as me
from execbot.multi_exec import MultiMatchExecutor
from execbot.xbook_scan import XCandidate, candidate_key, semantic_key_for

checks = 0
def ok(name, got, exp):
    global checks; checks += 1
    print(f"{'OK  ' if got==exp else 'FAIL'} {name:<52} got={got} exp={exp}")
    assert got == exp, name


@dataclass
class Q:
    event: str; line: float; side: str; rate: float; book: str; size: float = None
    @property
    def decimal(self): return round(1.0 + self.rate/100.0, 4)


def cand():
    return XCandidate(market="over_total|ov50|t0", edge_pct=3.0,
                      no_book="Peach", no_line=243, no_dec=2.1, no_event="50 over runs IRE W",
                      yes_book="SkyExch", yes_line=243, yes_dec=2.0, yes_event="50 Over IREW",
                      no_size=None, yes_size=None, line_gap=0.0)


class FakePeach:
    def __init__(self, quotes): self._q = quotes; self.closed = False
    def page(self): return object()
    def run(self, coro):
        try: coro.close()
        except Exception: pass
        return self._q
    def match_slug(self): return "4/540736571"
    def close(self): self.closed = True


# ── execute() binds the match's Peach tab + passes its Sky eid to the executor ─
mm = MultiMatchExecutor(dry_run=True, min_edge_pct=1.0)
fake_peach = FakePeach([])
mm._peach["PE99"] = fake_peach                       # pre-seed so no CDP connect
rec = {}
def spy(c, match, present_s=None, sky_eid=None, peach_eid=None):
    rec.update(sky_eid=sky_eid, peach_eid=peach_eid, match=match, peach=mm.exec.bot.peach, present_s=present_s)
    return {"event_type": "stub"}
mm.exec.execute = spy
out = mm.execute(cand(), "Ireland W v West Indies W", sky_eid="SK42", peach_eid="PE99", present_s=99)
ok("passes the match Sky eid", rec["sky_eid"], "SK42")
ok("passes the match Peach eid (alignment)", rec["peach_eid"], "PE99")
ok("binds the match Peach tab", rec["peach"] is fake_peach, True)
ok("forwards the match label", rec["match"], "Ireland W v West Indies W")
ok("dry -> no Sky browser opened", mm._sky, None)

# ── _fresh_edge_for re-reads BOTH books for THIS match and re-scans ───────────
me.sky_session_quotes = lambda eid, match: [
    Q("50 Over IREW", 243, "yes", 100, "SkyExch"), Q("50 Over IREW", 243, "no", 100, "SkyExch")]
peach_q = [Q("50 over runs IRE W", 243, "yes", 90, "Peach"),
           Q("50 over runs IRE W", 243, "no", 110, "Peach")]
fp = FakePeach(peach_q)
mm2 = MultiMatchExecutor(dry_run=True, min_edge_pct=0.5)
fresh = mm2._fresh_edge_for("Ireland W v West Indies W", "SK42", fp)
c = cand()
found = fresh(c.market)
ok("fresh-edge finds the live candidate", found is not None, True)
ok("fresh-edge keeps cross-book legs", {found.no_book, found.yes_book} if found else set(), {"Peach", "SkyExch"})
# a key that isn't live -> None
ok("fresh-edge None for absent key", fresh("no_such_market"), None)

# ── close() tears down cached sessions ────────────────────────────────────────
mm3 = MultiMatchExecutor(dry_run=True)
fp2 = FakePeach([]); mm3._peach["X"] = fp2
mm3.close()
ok("close() closes peach sessions", fp2.closed, True)
ok("close() clears the cache", len(mm3._peach), 0)

print(f"\nALL PASSED ({checks} checks)")
