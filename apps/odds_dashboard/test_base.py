import sys, os
os.chdir(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, '.')

# Minimal stubs so live_dashboard constants load without streamlit
import types, unittest.mock as mock
st = types.ModuleType('streamlit')
st.cache_resource = lambda *a, **kw: (lambda f: f) if not a else a[0]
st.session_state = {}
for attr in ['set_page_config','title','markdown','columns','checkbox','button',
             'sidebar','empty','rerun','stop','write','info','warning','error',
             'metric','selectbox','multiselect','spinner','expander','container',
             'subheader','header','caption','text','code','json','dataframe',
             'plotly_chart','image','progress','balloons','snow','experimental_rerun']:
    setattr(st, attr, mock.MagicMock())
sys.modules['streamlit'] = st

# Patch loguru so its remove() works
from loguru import logger  # already installed

# Now load only the module-level constants + _base
# The bottom of live_dashboard.py calls _run() unless STANDALONE_MODE — the same flag engine.py
# uses to drive the stack headlessly. Setting it keeps the Streamlit UI from rendering. The old
# `src.replace('\n_run()\n', ...)` never matched: that call is INDENTED under `if not
# STANDALONE_MODE:` and carries a trailing comment, so _run() executed and blew up on
# st.components. The exception was then swallowed below and the suite died with
# "COULD NOT LOAD _base" — testing nothing at all.
os.environ["ODDS_STANDALONE"] = "1"

src = open('live_dashboard.py', encoding='utf-8').read()
src_safe = src.replace('\nif __name__', '\n# if __name__')

# The module must be REGISTERED in sys.modules, not exec'd into a bare dict: @dataclass resolves
# its class's __module__ through sys.modules and raises AttributeError on None.
_mod = types.ModuleType('__test__')
_mod.__file__ = os.path.abspath('live_dashboard.py')
sys.modules['__test__'] = _mod
glb = _mod.__dict__
try:
    exec(compile(src_safe, 'live_dashboard.py', 'exec'), glb)
except SystemExit:
    pass

_base = glb.get('_base')
if not _base:
    print("COULD NOT LOAD _base"); sys.exit(1)

cases = [
    ("Cooper Connolly",     "connolly run"),
    ("C Connolly",          "connolly run"),
    ("C. Connolly",         "connolly run"),
    ("Cooper Connolly Aus", "connolly run"),
    ("Josh Inglis",         "inglis run"),
    ("J Inglis",            "inglis run"),
    ("Josh Inglis.",        "inglis run"),
    ("45 Over AFG",         "45 over afg"),
    ("45 Over IND",         "45 over ind"),
    ("Rahmat Shah",         "rahmat run"),
    ("Rahmanullah Gurbaz",  "gurbaz run"),
    ("Rohit Sharma",        "rohit run"),
    ("Steve Smith",         "smith run"),
    ("S Smith",             "smith run"),
    ("New Zealand",         "new zealand"),
    ("India Total",         "india total"),
    ("1st Wkt AFG",         "1 wkt afg"),
    # Hyphenated surname normalization
    ("Daniel Bell-Drummond Ken", "drummond run"),
    ("Daniel Bell-Drummond",     "drummond run"),
    ("Drummond",                 "drummond run"),
    ("D Bell-Drummond",          "drummond run"),
]

all_ok = True
for name, expected in cases:
    got = _base(name)
    status = "OK  " if got == expected else "FAIL"
    if "FAIL" in status:
        all_ok = False
    print(f"{status} {name!r:30} -> {got!r}   (expected {expected!r})")

print()
if all_ok:
    print("ALL PASSED")
else:
    # Exit non-zero so a hook/CI can gate on this, exactly as test_hedge_engine.py does. Printing
    # "SOME FAILURES" and exiting 0 means every gate sees green on a red run.
    print("SOME FAILURES — check above")
    sys.exit(1)
