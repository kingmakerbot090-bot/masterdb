"""Tests for the stale-odds defences (execbot/multi_odds): Sky updateDate freshness, value sanity,
and BookFreshness frozen-book detection. These keep fake arbs (from stale/garbage quotes) out of scan.
KEY: staleness is judged by whether odds are still MOVING, never by edge size (a big edge can be real)."""
from dataclasses import dataclass
from execbot.multi_odds import _sky_quotes_from, _sane, BookFreshness

checks = 0
def ok(name, got, exp):
    global checks; checks += 1
    print(f"{'OK  ' if got==exp else 'FAIL'} {name:<54} got={got} exp={exp}")
    assert got == exp, name


@dataclass
class Q:
    event: str; line: float; side: str; rate: float; book: str; size: float = None


def sky_m(name, ry, rn, oy, on, upd, status=2):
    return {"marketName": name, "runsYes": ry, "runsNo": rn, "oddsYes": oy, "oddsNo": on,
            "updateDate": upd, "status": status, "max": 200}


NOW_MS = 1_000_000_000_000.0

# ── Sky updateDate freshness: a frozen market (old updateDate) is dropped ──────
markets = [
    sky_m("50 Over IREW", 243, 243, 100, 100, NOW_MS - 2_000),     # 2s old -> fresh
    sky_m("46 Over IREW", 210, 210, 90, 110, NOW_MS - 30_000),     # 30s old -> STALE (frozen)
]
q = _sky_quotes_from(markets, max_age_s=12.0, now_ms=NOW_MS)
names = {x.event for x in q}
ok("fresh Sky market kept", "50 Over IREW" in names, True)
ok("stale Sky market (30s) dropped", "46 Over IREW" in names, False)

# ── sanity bounds: garbage values rejected ────────────────────────────────────
ok("sane normal quote", _sane(243, 90), True)
ok("insane rate (match-odds price) rejected", _sane(5, 1984.0), False)
ok("insane negative line rejected", _sane(-5, 90), False)
bad = _sky_quotes_from([sky_m("junk", 5, 5, 5000, 5000, NOW_MS)], now_ms=NOW_MS)
ok("insane Sky market yields no quotes", len(bad), 0)

# ── BookFreshness: a FROZEN book (static while peer moves) is dropped ──────────
bf = BookFreshness(stale_s=18.0, lag_s=8.0)
def peach(line, rate): return Q("50 over runs IRE W", line, "no", rate, "Peach")
def sky(line, rate):   return Q("50 Over IREW", line, "no", rate, "SkyExch")

# t=0: both present -> both fresh (grace)
out, dropped = bf.fresh_quotes("M", [peach(243, 110), sky(243, 100)], now=0.0)
ok("t0 both kept (grace)", dropped, [])
# Peach FROZEN (same values), Sky keeps moving; at t=25s Peach is 25s stale, Sky just changed
bf.fresh_quotes("M", [peach(243, 110), sky(243, 101)], now=5.0)
bf.fresh_quotes("M", [peach(243, 110), sky(243, 102)], now=15.0)
out, dropped = bf.fresh_quotes("M", [peach(243, 110), sky(243, 103)], now=25.0)
ok("frozen Peach dropped while Sky moves", dropped, ["Peach"])
ok("live Sky kept", {q.book for q in out}, {"SkyExch"})

# ── both books MOVING (even to a big gap) -> both trusted (big edge can be real) ─
bf2 = BookFreshness(stale_s=18.0, lag_s=8.0)
bf2.fresh_quotes("M", [peach(243, 110), sky(243, 100)], now=0.0)
bf2.fresh_quotes("M", [peach(243, 130), sky(243, 90)], now=6.0)     # both changed -> both fresh
out, dropped = bf2.fresh_quotes("M", [peach(243, 150), sky(243, 80)], now=12.0)  # wide gap, both moving
ok("both moving -> nothing dropped (big edge allowed)", dropped, [])
ok("both books kept when both live", {q.book for q in out}, {"Peach", "SkyExch"})

# ── both QUIET (a lull) -> both kept (no peer is ahead) ───────────────────────
bf3 = BookFreshness(stale_s=18.0, lag_s=8.0)
bf3.fresh_quotes("M", [peach(243, 110), sky(243, 100)], now=0.0)
out, dropped = bf3.fresh_quotes("M", [peach(243, 110), sky(243, 100)], now=40.0)  # both static, same age
ok("both quiet -> both kept (no false freeze)", dropped, [])

# ── LineStability: gate REAL money on a SETTLED line (volatility = leg risk) ───
from execbot.multi_odds import LineStability
ls = LineStability(window_s=4.0, tol=1.0)
ok("no history -> not stable (don't place)", ls.stable("M", "over_total|ov6|t0", now=10.0), False)
ls.observe("M", "over_total|ov6|t0", 52, now=10.0)
ok("one obs -> still not stable", ls.stable("M", "over_total|ov6|t0", now=10.5), False)
ls.observe("M", "over_total|ov6|t0", 52, now=11.0)
ls.observe("M", "over_total|ov6|t0", 52, now=12.0)
ok("settled line within tol+window -> STABLE", ls.stable("M", "over_total|ov6|t0", now=12.5), True)
# a moving line within the window -> NOT stable
ls.observe("M", "over_total|ov20|t1", 210, now=10.0)
ls.observe("M", "over_total|ov20|t1", 213, now=11.0)   # +3 runs in 1s = volatile
ok("moving line (3>tol) -> NOT stable (hold)", ls.stable("M", "over_total|ov20|t1", now=11.5), False)
# old observations age out of the window
ls.observe("M", "over_total|ov6|t0", 60, now=20.0)     # only this is within 4s of now=21
ok("only recent obs count; <2 in window -> not stable", ls.stable("M", "over_total|ov6|t0", now=21.0), False)
# forget drops vanished markets
ls.forget({("M", "over_total|ov6|t0")})
ok("forget kept the present market", ("M", "over_total|ov6|t0") in ls._hist, True)
ok("forget dropped the absent market", ("M", "over_total|ov20|t1") in ls._hist, False)

print(f"\nALL PASSED ({checks} checks)")
