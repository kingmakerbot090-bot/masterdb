"""Tests for the read/execute decoupling (execbot/quote_cache). Pure, deterministic — drives the
reader with tick() and stamps ts explicitly (no wall-clock races). Verifies: cache freshness/staleness
guard, the pause-during-placement contract, and roll-in/out cache hygiene."""
from execbot.quote_cache import QuoteCache, QuoteReader

checks = 0
def ok(name, got, exp):
    global checks; checks += 1
    print(f"{'OK  ' if got==exp else 'FAIL'} {name:<54} got={got} exp={exp}")
    assert got == exp, name


# ── QuoteCache: put/get/age/fresh (staleness guard) ───────────────────────────
c = QuoteCache()
ok("empty get -> None", c.get("A"), None)
ok("empty age -> None", c.age("A"), None)
ok("empty fresh -> None (=> live-read fallback)", c.fresh("A", 2.0), None)

c.put("A", ["q1", "q2"], ts=100.0)
ok("get returns (ts, quotes)", c.get("A"), (100.0, ["q1", "q2"]))
ok("age computed vs now", c.age("A", now=102.5), 2.5)
ok("fresh within max_age -> quotes", c.fresh("A", 3.0, now=102.5), ["q1", "q2"])
ok("fresh beyond max_age -> None", c.fresh("A", 2.0, now=102.5), None)   # 2.5s old, cap 2.0 -> stale
# put returns a COPY (caller mutation can't corrupt the cache)
src = ["x"]; c.put("B", src, ts=100.0); src.append("y")
ok("cache stores a copy, not the caller's list", c.fresh("B", 99, now=100.0), ["x"])
c.drop("A")
ok("drop removes", c.get("A"), None)

# ── QuoteReader: refresh, pause/resume, roll in/out ───────────────────────────
calls = {"A": 0, "B": 0}
def mk(m, val):
    def _fn():
        calls[m] += 1
        return [f"{val}-{calls[m]}"]
    return _fn

cache = QuoteCache()
r = QuoteReader(cache, {"A": mk("A", "a"), "B": mk("B", "b")}, interval=999)
r.tick()
ok("tick reads both matches", (bool(cache.get("A")), bool(cache.get("B"))), (True, True))
ok("A cached value", cache.get("A")[1], ["a-1"])
ok("reads counter", r.reads, 2)

# pause A -> only B refreshes
r.pause("A")
r.tick()
ok("paused match not re-read", calls["A"], 1)     # still 1 (A skipped)
ok("unpaused match re-read", calls["B"], 2)
r.resume("A")
r.tick()
ok("resumed match reads again", calls["A"], 2)

# a read_fn that throws -> counted as error, doesn't crash the pass, other matches still read
def boom(): raise RuntimeError("read failed")
r.set_matches({"A": mk("A", "a"), "C": boom})
before = calls["A"]
r.tick()
ok("error counted", r.errors, 1)
ok("healthy match still read despite sibling error", calls["A"], before + 1)
# set_matches dropped B -> its cache entry is gone
ok("rolled-out match dropped from cache", cache.get("B"), None)

# ── the executor pattern: fresh cache = fast path, stale = fall back to live ──
def fresh_edge_like(cache, match, max_age, now, live_read):
    q = cache.fresh(match, max_age, now=now)
    return ("cache", q) if q is not None else ("live", live_read())
cache.put("M", ["fresh"], ts=1000.0)
ok("fast path when fresh",  fresh_edge_like(cache, "M", 2.0, 1001.0, lambda: ["LIVE"]), ("cache", ["fresh"]))
ok("fallback when stale",   fresh_edge_like(cache, "M", 2.0, 1005.0, lambda: ["LIVE"]), ("live", ["LIVE"]))

print(f"\nALL PASSED ({checks} checks)")
