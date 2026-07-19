"""Tests for the cross-book P&L ledger (execbot/pnl). Fake order log via a tempfile — no real state.
The bar: guaranteed profit is booked ONLY when both legs matched; unconfirmed Sky fills and naked legs
are quarantined (never counted as booked); test fixtures + dry builds are excluded."""
import json, tempfile, pathlib
from execbot import pnl

checks = 0
def ok(name, got, exp):
    global checks; checks += 1
    print(f"{'OK  ' if got==exp else 'FAIL'} {name:<52} got={got} exp={exp}")
    assert got == exp, name


def rec(**kw):
    base = dict(event_type="XARB_LOCKED", live=True, match="Surrey v Essex", market="over_total|ov6|t1",
                edge=3.614, stake_no=96.39, stake_yes=103.61, sky_matched=True, peach_matched=True, ts=0)
    base.update(kw); return base


rows = [
    rec(),                                                            # confirmed lock
    rec(sky_matched=None, market="pship_bnd|wk2|t1"),                # unconfirmed (Sky not verified)
    rec(sky_matched=True, peach_matched=None),                       # unconfirmed (Peach unknown)
    {"event_type": "LEGGED_NAKED", "live": True, "match": "Surrey v Essex", "edge": 2.44, "ts": 0,
     "detail": "edge collapsed", "naked": {"book": "SkyExch", "side": "no", "event": "11 Over ESS",
                                           "line": 83.0, "stake": 97.56}},
    rec(live=True, match="m", market="66 over ind"),                 # TEST fixture -> excluded
    {"event_type": "XARB_BUILT", "live": False, "match": "Surrey v Essex", "edge": 3.0,
     "stake_no": 50, "stake_yes": 50, "ts": 0},                      # dry build -> excluded from booking
]

fp = pathlib.Path(tempfile.mkdtemp()) / "orders.jsonl"
fp.write_text("\n".join(json.dumps(r) for r in rows), encoding="utf-8")
led = pnl.build(fp)

ok("one confirmed lock",            len(led.confirmed), 1)
ok("two unconfirmed locks",         len(led.unconfirmed), 2)
ok("one naked leg",                 len(led.naked), 1)
ok("dry build counted separately",  led.dry_built, 1)
ok("test fixture (match=m) excluded from all",
   len(led.confirmed)+len(led.unconfirmed)+len(led.naked), 4)   # 1+2+1, NOT 5

# guaranteed-profit identity: total 200 * 3.614% = 7.23 (only the confirmed one is booked)
ok("booked = confirmed guaranteed only", led.booked_profit, 7.23)
ok("unconfirmed profit quarantined (2x7.23)", led.unconfirmed_profit, 14.46)
ok("unconfirmed NOT in booked",          led.booked_profit == 7.23 and len(led.unconfirmed) == 2, True)
ok("naked at risk = stake",              led.naked_at_risk, 97.56)

# an empty / missing log must not crash
empty = pnl.build(pathlib.Path(tempfile.mkdtemp()) / "nope.jsonl")
ok("missing log -> empty ledger", (len(empty.confirmed), empty.booked_profit), (0, 0.0))

# report() renders without error and mentions the key sections
txt = pnl.report(fp)
ok("report has CONFIRMED section", "CONFIRMED locks" in txt, True)
ok("report has NAKED section",     "NAKED / legged" in txt, True)

print(f"\nALL PASSED ({checks} checks)")
