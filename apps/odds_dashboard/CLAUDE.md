# Cricket Live Odds Dashboard — Project Guide

Streamlit app that scrapes 5 cricket betting exchanges in parallel and shows their
odds **side by side in one table**, so the same market can be compared across sites.
The hard problem is **normalization**: every site names the same market differently,
and the dashboard must collapse those variants to one row.

## Run / stop / restart

```bash
# Start (always pin the port; open http://localhost:8501)
python -m streamlit run live_dashboard.py --server.headless true --server.port 8501

# Health check
curl http://localhost:8501/_stcore/health      # -> "ok" when up
```

### Merged dashboard — this app + edge_dashboard as two tabs (`apps/dashboard/app.py`)

```bash
# ONE server, two tabs (Live Odds | Edge). Replaces running :8501 and :8530 separately.
python -m streamlit run apps/dashboard/app.py --server.port 8501
```

It imports both apps and calls their render functions inside `st.tabs` — nothing is copied.
`ODDS_EMBED=1` / `EDGE_EMBED=1` stop each app from rendering itself at import (both otherwise
draw on import, which is what makes `streamlit run <their file>` work). Both still run
standalone; the merged entry is additional. Points to know:

- **`_run(configure_page=False)`** when embedded — `st.set_page_config` may run only once per
  page, and the merged entry owns it. Same for edge's `render(configure_page=False)`.
- **Never `st.stop()` in embedded code** — it halts the whole script, taking the *other* tab
  down with it. Edge's empty state `return`s for this reason.
- **Both tab bodies execute on every rerun** (st.tabs hides, it does not skip). Affordable only
  because the live views come from the panel servers, not the Python body.
- **A full page reload resets tabs to the first one.** The "Discovering cricket matches…"
  empty state reloads every 5 s, so it is guarded to fire only while ITS tab is selected —
  otherwise reading the Edge tab threw you back here every 5 s. Any new `location.reload()`
  needs the same guard.
- **CWD matters**: this app writes `venue_cache.json`, `scraper_state/` and debug PNGs relative
  to the working directory, and Streamlit does not chdir to the script's folder. The merged
  entry does `os.chdir()` to this app so those land where they always did.
- **One process** = an Edge crash kills scraping. Run `engine.py` head-less if you want them
  isolated; the owner lock makes that safe.

## Logging in — MANUAL by default

`MANUAL_LOGIN = True` in `config.py`: **no scraper ever types credentials.** On finding a
logged-out session it brings the browser window to the front and waits for you (up to
`MANUAL_LOGIN_TIMEOUT_S`, default 300 s), then saves the session and carries on — no restart.
On timeout it fails loudly and skips that site, and waits for you again next attempt. It never
falls back to credentials.

Why: every automated path was a liability — SkyExch's captcha OCR misreads, Peach's reCAPTCHA
can't be automated at all, and a failed Peach auto-login clobbers the hand-made session in the
shared profile. `MANUAL_LOGIN = False` restores the old credential-filling behaviour exactly.

| Site | Where you log in | "Logged in" signal |
|---|---|---|
| SkyExch | its Playwright window — click Login in the nav | `_LOGGED_IN_JS` (balance/account UI, session cookie) |
| Peach | the real CDP Chrome on :9222 (`login_peach.py` or the dashboard's) | login form gone |
| TomExch | `python save_session.py tomexch` | you press Enter |

Shared helper: `BaseScraper._await_manual_login(page, is_logged_in, ...)` — polls every 2 s and
**treats poll errors as "not yet"**, because the redirect that follows a successful login
destroys the execution context and would otherwise look like failure.

TomExch is public, but the scraper now *loads* a saved session if one exists (it used to discard
it, which made a TomExch login pointless). No session file = same anonymous browsing as before.

### Head-less 24/7: `engine.py` (recommended for always-on)

```bash
cd apps/odds_dashboard
python engine.py        # sets ODDS_STANDALONE=1; runs scrapers + 8765 + 8530 export writer
```

`engine.py` runs the whole stack in a **plain process — no Streamlit, no browser to
bootstrap**, so a process-manager restart self-heals (no manual tab-opening). The Streamlit
UI becomes an **optional viewer**. A cross-process owner lock (`state/scraper_owner.json`,
pid + 15 s heartbeat) guarantees only ONE scraper stack runs — engine **or** a Streamlit
session, whichever claims first; the other stays a viewer, and a dead owner's stale lock is
auto-taken-over. Pick the match from the **8530** dropdown (writes `match_request.json`,
honoured by the export writer) — the engine needs no UI. Set `ODDS_STANDALONE=1` before any
`import live_dashboard` if you drive it yourself; `_get_G()` then uses a plain process global
(under Streamlit it stays `st.cache_resource`, since Streamlit re-executes the module each rerun).

- **Port 8501** = the Streamlit UI. Use this URL.
- **Port 8765** = internal data server (`_LIVE_DATA_PORT`) that streams the live
  table HTML to the page via JS polling (avoids Streamlit reruns / table blink).
  Do **NOT** move it onto 8501/8502 — see "Windows port shadowing" gotcha.
- **Port 9222** = real Chrome with CDP for Peach (Cloudflare bypass).
- After any code change to `live_dashboard.py` or `scrapers/`, the app must be
  **restarted** to pick it up. `player_aliases.json` is the exception — hot-reloaded.

## Layout

| Path | Role |
|---|---|
| `live_dashboard.py` | Everything: discovery, `_base()` normalization, table render, scraper orchestration, live HTTP server |
| `config.py` | Match list, credentials, `HEADLESS`, session/profile paths |
| `models.py` | `MarketOdds`, `RunnerOdds`, `SiteSnapshot` |
| `scrapers/` | One file per site: `peach`, `skyexch`, `tomexch`, `luckyexch`, `allexchange`; `base.py` shared |
| `login_peach.py` | Standalone Peach Cloudflare warm-up; spawns CDP Chrome |
| `player_aliases.json` | First-name → surname map (hot-reloaded); fixes split player rows |
| `test_drummond.py` | Normalization test suite (70+ cases) — run after every `_base()` change |
| `scraper_state/` | App-local debug dumps only (`debug_*.json`) |

### Shared paths (via `cricketlib.paths` — never hardcode these)

Runtime state and cross-app data live in the monorepo's `data/`+`state/` layers, not
in this app folder. Import the location, join the filename:

| Constant | Location | Holds |
|---|---|---|
| `PEACH_PROFILE` | `state/peach_profile/` | the ONE shared Chrome profile |
| `STATE` | `state/` | `peach_game_links.json`, `peach_chrome.pid` — shared by `login_peach.py` + the dashboard's Peach scraper |
| `SESSIONS` | `state/sessions/` | saved exchange cookies (`<site>.json`) |
| `LIVE` | `data/live/` | `live_odds.json` raw-odds export + `match_request.json` channel to newdash |

## Normalization — `_base()` in live_dashboard.py

This is the core. It maps a raw runner name to a canonical key; equal keys merge
into one table row. Patterns built so far (each has test cases in `test_drummond.py`):

- **Player runs** → surname. 2/3-word dedup, hyphenated names (`bell-drummond`→`drummond`),
  long→short (`virat kohli`→`v kohli`), `player_aliases.json` for first-name→surname.
- **Wicket markets**: strip the team token *including* the women's "W" (Peach `Ind W`
  vs SkyExch `Indw`) anywhere in the name → `1 wkt`, `1 wkt caught out`, etc.
- **Over sessions / team totals**: respell `indw`→`ind w` (keep the team, so the SAME
  team merges but *different* teams like `45 over afg` vs `45 over ind` stay separate).
- **Over totals**: drop a descriptive `run`/`runs` token between the over count and team
  (`11 Over Run Ind W` == `11 Over Ind W`).
- **Balls faced**: every spelling of the acronym (`h m b`, `h.m.b`, `hmb`, `how many balls`)
  + team decoration → `[surname] ball`, lands in the Balls section (not Other).

**Display vs key:** `_pretty_label()` re-adds words for display — e.g. any `N over` is
shown as "N Over Session", and `wkt`→"Wicket". So two rows with an *identical label*
usually differ by a token the label hides (`run`/`runs`, team spelling). Debug at the
key level, not the label.

**Workflow for a normalization bug:** reproduce the two raw names → add them to
`test_drummond.py` with the expected merged key → fix `_base()` → `python test_drummond.py`
must be ALL PASSED (never break existing cases) → restart dashboard.

## Architecture notes

- **Tab pooling**: one browser per site, one tab per selected match. Switching matches
  must use `_navigate_to_match` — **never restart the browser on a match switch**.
- **Peach + Cloudflare**: a plain Playwright launch gets WAF-blocked. The fix is a real
  Chrome subprocess (no automation fingerprint) on CDP 9222 via `spawn_cdp_chrome()`
  in `scrapers/peach.py`. The dashboard auto-spawns it if not running; `login_peach.py`
  can warm it manually. `spawn_cdp_chrome()` checks the port first and kills any
  profile-locked Chrome without CDP, so it never piles up Chrome processes.
- **Match discovery** (`_discover_matches`, every 5 min): scrapes SkyExch listings.
  Finished matches are dropped when they started >3h ago AND aren't on the in-play page;
  in-play matches are always kept (covers multi-day Tests) and sorted first.
- **Live render**: `ThreadingHTTPServer` on 8765 serves the table HTML; the page polls it.

## Gotchas

- **Windows port shadowing**: binding `127.0.0.1:PORT` *succeeds* even when Streamlit
  holds `0.0.0.0:PORT`, and the specific bind wins — the page then serves raw JSON
  instead of the app. Keep the data server far from 8501 (it's on 8765).
- **PowerShell `Out-File` adds a UTF-8 BOM** that breaks JSON reads. Write JSON cache
  files with the Write tool or Python, not PowerShell redirection.
- **Innings break / rain delay**: exchanges suspend fancy/session markets, so an empty
  table can be normal, not a bug. The empty-state message distinguishes
  "scrapers connected but markets suspended" from "no data".
- **`_base()` changes need a restart; `player_aliases.json` does not.**

## Adding a player alias (no code/restart)

Use the **Player Aliases** expander in the dashboard sidebar, or edit
`player_aliases.json` directly: `"shefali": "verma"` (key = what a site shows, lowercase;
value = canonical surname). Hot-reloads on save.
