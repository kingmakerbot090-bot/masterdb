# Cricket Arbitrage & Prediction Monorepo Rules

This file defines the project-specific rules, directory layouts, and execution guidelines for Google Antigravity agents working on the `cricketantigravity` monorepo.

---

## 1. Directory Structure & Rules

- **Single Source of Truth**: All data shared between sibling applications must be read and written via the shared data layer: `data/` and `state/`.
- **Absolute Paths Prohibited**: Never hardcode relative or absolute paths inside apps to read sibling assets. Always resolve shared directories via the canonical `cricketlib.paths` library.
  ```python
  from cricketlib.paths import LIVE, REFERENCE, PEACH_PROFILE, STATE, SESSIONS
  ```
- **File Categories**:
  - `data/raw/`: cricsheet JSONs, raw scraped feeds (gitignored)
  - `data/reference/`: Player alias lists, team configurations (versioned)
  - `data/processed/`: Parsed stats, ratings, delivery logs (versioned)
  - `data/live/`: Live odds snapshots, match request configurations (gitignored)
  - `state/`: Shared browser profiles and active exchange logins (gitignored)

---

## 2. Codebase Commands & Environments

### A. Odds Dashboard (`apps/odds_dashboard`)
Scrapes live match odds across exchanges and serves normalised side-by-side tables.
- **Python Environment**: Uses `.venv` under `apps/odds_dashboard`.
- **Run commands**:
  - Headless service: `python engine.py` (Preferred for backend; runs scrapers + ports 8765 and 8530 export writer).
  - Streamlit UI: `python -m streamlit run live_dashboard.py --server.port 8501`.
  - Live data stream port: `8765` (internal data server). Keep it distinct from 8501 to prevent Windows port shadowing.
- **Warming up Peach (Cloudflare Bypass)**:
  - Run standalone Chrome warm-up: `python login_peach.py` (Ensure the main dashboard is stopped during warm-up).
- **Run tests**:
  - Normalization test suite: `python test_drummond.py` (Must be run and pass completely before committing changes to `_base()` in `live_dashboard.py`).

### B. Edge Dashboard (`apps/edge_dashboard`)
Computes arbs and player predictions against Cricsheet statistical models.
- **Python Environment**: System python (e.g., `C:\Python314\python.exe`) or shared dependencies.
- **Run command**:
  - `python -m streamlit run app.py --server.port 8530`
- **Shadow Mode Verification**:
  - Simulated execution checks: `powershell -File ops/shadow_session.ps1`
  - Generate feasibility report: `python shadow_exec.py --report`

### C. Match Simulator (`apps/ratings`)
- **Run demo**: `python run_demo.py` (calculates fair odds via Monte Carlo, estimates Kelly sizes).

---

## 3. Style and Normalization Constraints

- **Normalization Rules**:
  - Normalization maps raw names to canonical matching keys inside the `_base()` helper of `live_dashboard.py`.
  - Player runs mapping: Normalise names down to surname or look up entries in `player_aliases.json` (keys are lowercase, values are canonical surnames).
  - Wickets: Drop the team token, including women's tags (e.g., "W" or "w").
  - Over sessions: Respell `indw` -> `ind w` to keep team grouping consistent.
  - Balls faced: Normalize variation labels to `[surname] ball`.
- **Data Confidence Gates**:
  - Exclude cells with low-confidence tags.
  - Ignore cell quotes older than 8 seconds (derived from book-specific write timestamps).
  - Suspend and exclude closed/suspended markets immediately.
- **Writing Files**:
  - Always write JSON cache files using Python's native file operations or standard write tools. **Do not redirect PowerShell outputs to create files** (to avoid UTF-8 BOM corruption).

---

## 4. Betting Strategy & Value Heuristics

- **Runs vs. Balls Priority on Difficult Wickets**: On low-scoring, slow, used, or spin-friendly pitches, always prioritize runs lay bets (Under) over balls faced lay bets. Because of the strike rate drag, a batsman is highly likely to play defensively and block out deliveries (causing a balls lay to fail) while scoring very few runs (causing a runs lay to win).
- **Pitch and Weather Research Priority**: Always perform deep research on pitch, surface wear, and weather conditions (including humidity, cloud cover, temperature, and rain risk) before generating predictions for any match. These parameters are critical for determining fair runs/balls margins, new-ball swing decay rates, and in-play scoring profiles.


