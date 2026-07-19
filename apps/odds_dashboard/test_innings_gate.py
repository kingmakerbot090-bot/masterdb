"""Tests for the settled-market (innings-epoch) gate on SkyExch Premium quotes.

Run: python test_innings_gate.py   (exits 1 on failure, so a hook/CI can gate on it)

REGRESSION 2026-07-09, England v India. The premium book kept publishing first-innings
markets throughout India's chase — "1st innings - Salt, Phil total: over 42.5" for a batter
whose score had been final since the interval. Paired against a session book showing the same
stale line, the detector logged a 5.65% "arb" with a PERFECTLY stable edge at every survival
checkpoint (0.5/1.0/2.0/3.0s), because a dead market's price never moves. Nine of 21 shadow
arbs came from settled markets: +182.9 of +388.1 net, 47% of the night, none of it tradeable.

Neither freshness gate can see this: CELL_FRESH_S asks whether the price changed (a settled
price never changes -> looks maximally fresh) and BOOK_FRESH_S asks whether the book is
scraping (it is). Only the innings tag distinguishes them.

The market names below are copied verbatim from live_dashboard.log.
"""
import os
import sys
import types
import unittest.mock as mock

os.chdir(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, '.')

# Minimal stubs so live_dashboard's module level loads without Streamlit (same trick as test_base.py)
st = types.ModuleType('streamlit')
st.cache_resource = lambda *a, **kw: (lambda f: f) if not a else a[0]
st.session_state = {}
for attr in ['set_page_config', 'title', 'markdown', 'columns', 'checkbox', 'button',
             'sidebar', 'empty', 'rerun', 'stop', 'write', 'info', 'warning', 'error',
             'metric', 'selectbox', 'multiselect', 'spinner', 'expander', 'container',
             'subheader', 'header', 'caption', 'text', 'code', 'json', 'dataframe',
             'plotly_chart', 'image', 'progress', 'balloons', 'snow', 'experimental_rerun']:
    setattr(st, attr, mock.MagicMock())
sys.modules['streamlit'] = st

# The bottom of live_dashboard.py calls _run() unless STANDALONE_MODE — the same flag engine.py
# uses to drive the stack headlessly. Set it and the UI never renders; no source rewriting needed.
os.environ["ODDS_STANDALONE"] = "1"

src = open('live_dashboard.py', encoding='utf-8').read()
src_safe = src.replace('\nif __name__', '\n# if __name__')
# The module must be REGISTERED in sys.modules, not just exec'd into a bare dict: @dataclass
# resolves its own class's __module__ through sys.modules, and blows up on None otherwise.
_mod = types.ModuleType('__test__')
_mod.__file__ = os.path.abspath('live_dashboard.py')
sys.modules['__test__'] = _mod
glb = _mod.__dict__
try:
    exec(compile(src_safe, 'live_dashboard.py', 'exec'), glb)
except SystemExit:
    pass

_prem_innings = glb['_prem_innings']
_stale = glb['_prem_innings_is_stale']

ok_all = True
fails = []


def check(name, got, exp):
    global ok_all
    ok = got == exp
    ok_all = ok_all and ok
    if not ok:
        fails.append(name)
    print(("OK  " if ok else "FAIL") + f" {name:58} got={got!r} exp={exp!r}")


INN1 = {"inning": 1}
INN2 = {"inning": 2}

# ── reading the innings off the market name ──────────────────────────────────
check("player total, 1st innings",  _prem_innings("1st innings - Salt, Phil total"), 1)
check("over market, 1st innings",   _prem_innings("1st innings over 9 - England total"), 1)
check("2nd innings over market",    _prem_innings("2nd innings over 9 - India total"), 2)
check("range market, 1st innings",  _prem_innings("1st innings over 10 - England run range"), 1)
check("3rd/4th innings (Tests)",    _prem_innings("4th innings - Root, Joe total"), 4)
check("untagged market -> None",    _prem_innings("Will there be a tie"), None)
check("empty name -> None",         _prem_innings(""), None)
check("None name -> None",          _prem_innings(None), None)

# ── the gate ─────────────────────────────────────────────────────────────────
# REGRESSION: the exact quotes that fabricated +182.9 of phantom P&L.
check("REGRESSION Salt 1st-inn total during the chase",
      _stale("1st innings - Salt, Phil total", INN2), True)
check("REGRESSION Brook 1st-inn total during the chase",
      _stale("1st innings - Brook, Harry total", INN2), True)
check("REGRESSION '10 over eng' 1st-inn during the chase",
      _stale("1st innings over 10 - England total", INN2), True)

# Current-innings markets must survive untouched.
check("current innings kept (1st inn, inning=1)",
      _stale("1st innings - Salt, Phil total", INN1), False)
check("current innings kept (2nd inn, inning=2)",
      _stale("2nd innings over 9 - India total", INN2), False)

# A FUTURE innings is not settled — 2nd-innings lines quoted during the 1st are real,
# tradeable pre-innings markets. Dropping them would be a detection outage.
check("future innings kept (2nd inn quoted during 1st)",
      _stale("2nd innings over 9 - India total", INN1), False)

# ── fail-open: a missing signal must never delete real markets ───────────────
check("untagged market always kept",       _stale("Will there be a tie", INN2), False)
check("no live_score -> keep",             _stale("1st innings - Salt, Phil total", None), False)
check("empty live_score -> keep",          _stale("1st innings - Salt, Phil total", {}), False)
check("inning=None -> keep",               _stale("1st innings - Salt, Phil total", {"inning": None}), False)
check("inning=0 (pre-match) -> keep",      _stale("1st innings - Salt, Phil total", {"inning": 0}), False)
check("inning non-numeric -> keep",        _stale("1st innings - Salt, Phil total", {"inning": "?"}), False)
check("inning as str '2' -> still gates",  _stale("1st innings - Salt, Phil total", {"inning": "2"}), True)

# Tests: a 1st-innings market is settled once the 3rd innings is underway.
check("Test: 1st inn settled during 3rd",  _stale("1st innings - Root, Joe total", {"inning": 3}), True)
check("Test: 3rd inn live during 3rd",     _stale("3rd innings - Root, Joe total", {"inning": 3}), False)

print()
if ok_all:
    print("ALL PASSED")
else:
    print(f"SOME FAILURES: {', '.join(fails)}")
    sys.exit(1)
