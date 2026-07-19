# cricket — unified monorepo

One repo for all cricket odds/prediction work. Data flows through a single
shared `data/` layer so any app can use another's output — no copying files
between project folders.

## Layout

```
cricket/
├── data/            SINGLE source of truth (imported via cricketlib.paths)
│   ├── raw/         cricsheet ipl_json, raw feeds            (gitignored)
│   ├── reference/   player_aliases, venues, team maps        (versioned)
│   ├── processed/   cricsheet_stats, ratings, enrich outputs (versioned)
│   ├── live/        scraped odds snapshots, live scores       (gitignored)
│   └── db/          odds.db, ipl_odds.db                      (gitignored)
├── state/           shared runtime state (gitignored)
│   ├── peach_profile/   the ONE Chrome profile for Peach/Cloudflare
│   └── sessions/        exchange login sessions
├── libs/cricketlib/ shared code — paths.py is the key file
└── apps/
    ├── dashboard/       BOTH dashboards as tabs of one app    (port 8501) ← start here
    ├── edge_dashboard/  arb + hedge + Cricsheet predictions   (port 8530, was newdash)
    ├── odds_dashboard/  live odds across all exchanges        (port 8501, dash+googledash merged)
    └── ratings/         player rating model / simulator       (was tonybloom)
```

## Running the dashboards

```bash
# One server, two tabs (Live Odds | Edge) — the normal way in
apps/odds_dashboard/.venv/Scripts/python -m streamlit run apps/dashboard/app.py --server.port 8501
```

`apps/dashboard/` owns no UI: it imports the other two and renders each in a tab. Both still
run standalone on their own ports — see `apps/odds_dashboard/CLAUDE.md` for the embedding
contract (`ODDS_EMBED` / `EDGE_EMBED`, no `st.stop()`, page-reload guards).

**Logging in is manual** (`MANUAL_LOGIN = True` in `apps/odds_dashboard/config.py`): scrapers
never type credentials — they wait for you in the browser window, then save the session.

**Environment note:** the `.venv` in `apps/odds_dashboard` needs CPython **3.14.3** (its wheels
are `cp314`). `pyvenv.cfg` must point `home` at a real 3.14.3 install, and `cricketlib` is an
editable install whose finder module hardcodes an absolute path — both break if the repo is
copied between machines. `ops/stack.ps1` hardcodes `$REPO`/`$SYS_PY` too.

## The rule

Apps never read from a sibling app's folder. They read and write `data/` via
`cricketlib.paths`:

```python
from cricketlib.paths import LIVE, REFERENCE, PEACH_PROFILE
```

## Migration status

- [x] Phase 1 — scaffold (this structure)
- [~] Phase 2 — move shared data into `data/`, consolidate peach_profile + sessions
      (done: peach_profile, sessions, peach caches, live channel → `state/`+`data/live/`;
       TODO: hoist edge_dashboard's `cricsheet/` → `data/raw/`, `enrich*/`+stats → `data/processed/`)
- [~] Phase 3 — repoint each app to `cricketlib.paths`
      (done: `odds_dashboard`, `edge_dashboard`/`live_bridge.py`; TODO: `ratings`)
- [~] Phase 4 — move apps under `apps/`, merge dash + googledash
      (done: `edge_dashboard` moved in from `cricketproject/newdash`, running on :8530;
       TODO: delete leftover `apps/googledash` duplicate)
- [ ] Phase 5 — delete old copies, `git init`

## Peach Cloudflare warmup

Peach needs a warm Chrome session before the odds dashboard uses it. Run the
warmup **with the odds dashboard stopped** (it fights over CDP port 9222):
`login_peach.py` → wait for `READY` → then start the dashboard.
