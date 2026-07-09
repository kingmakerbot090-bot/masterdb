# Data-confidence architecture — killing mispricing, finding real value

**Problem.** Every false value flag we hit live (Peach 11 vs 151, SkyExch 24 vs 36/37,
Abhishek flagged after he was out) has one root cause: the pipeline treats every scraped
number as **fresh, active, and trustworthy**. A quote is just `(book, line, rate)` — there's
no "when did this update", "is this market still live", or "how much do I trust this book".
Stale, suspended, and misscraped values are indistinguishable from good ones, so any of them
can masquerade as value.

**Goal.** Give value-lines the same *structural* trust that arbs already have (complementary
Premium↔session pair + line-scale guard), so we surface only **right** value bets.

---

## The core change: a confidence-aware quote

Replace `Cell(yes, no, yes_rate, no_rate)` with a cell that carries:

```
Cell(
  yes, no, yes_rate, no_rate,
  last_changed: float,        # unix ts the scraper last CONFIRMED this value on the page
  state: 'active'|'suspended'|'settled',
  confidence: float,          # derived: fresh + active + consensus-consistent -> high
)
```

Detection (value + arb) consumes **only high-confidence cells**. Everything below flows from
populating these three fields honestly at scrape time and carrying them through the export.

---

## Four pillars (priority order)

### 1. Per-cell freshness — the single biggest fix
- Scraper stamps `last_changed` each cycle: if the value changed, update ts; if unchanged,
  keep the old ts (so a frozen book ages out).
- Export carries `last_changed` per cell. Detection ignores cells older than ~5-8s.
- **Kills stale-value mispricing** (SkyExch 24 that never updated → aged out → ignored).
- Today `stale_s` is hardcoded 0 in `live_bridge.get_snapshot()` — staleness is invisible.
  This is the first thing to fix.

### 2. Market-state awareness — active / suspended / settled
- Exchanges signal state: buttons grey out on suspension, markets close on settlement.
  Capture the state, not just the number.
- Exclude `suspended` (between balls) and `settled` (player out) markets from detection.
- **Kills the dismissed-player problem** (Abhishek's market settles → dropped, not flagged).
- `luckyexch.py` already skips disabled buttons; generalize that to EVERY scraper and carry
  the state to the export (per site, per runner).

### 3. Value from a SHARP reference, not a noisy consensus
- Current "value" = deviation from the median of all books → any bad book poisons it.
- Instead price against the **sharpest source**: the SkyExch **Premium** line (tightest
  market), or later the model. A soft book far from the *sharp* line = real value.
- Premium is far less likely stale/misscraped than a random book → trustworthy anchor.

### 4. Persistence gate — a real edge holds; a glitch doesn't
- Require a deviation to persist across N scrapes / >= ~6-8s before surfacing (same idea as
  `arb_cashable`'s >=12s dwell). Transient stale/garbage values never clear the bar.
- SHIPPED (edge-side, partial): a time-based persistence gate in `odds_source.opportunities`.

### Bonus: capture-time sanity
- At scrape time, if a book's number is a gross outlier vs the forming consensus (Peach 11
  vs ~151), mark it low-confidence / re-scrape rather than trusting it. Catch misscrapes at
  the source, not three layers down.

---

## Why arbs are clean and value isn't (yet)
Arbs already have structural protection: a complementary Premium↔session pair + a line-scale
guard, so a single stale book can't fake one. Value-lines have none of that. Pillars 1-4 give
value-lines the same structural trust.

## Sequencing
- **Shipped (edge-side):** lone-outlier filter + value-line persistence gate. Took value-lines
  from "noisy" to "usually right".
- **Shipped (8501-side, 2026-07-08):** per-cell freshness — done at the EXPORT/merge layer, not
  per-scraper. `_write_live_export` stamps each cell's lag behind its OWN book (element [6] of
  the cell); `live_bridge` (`CELL_FRESH_S=8`) drops cells lagging >= 8s from arb/value detection
  (they still display, marked `stale_s`). This kills stale-value mispricing AND the dismissed-
  player case in one stroke: a settled/suspended runner stops ticking while its live teammates
  move → it lags its book → dropped. Complements the book-level freeze (`stale_sites`), which
  drops a WHOLE frozen book. Tested offline (frozen cell excluded, fresh + legacy 6-elem cells
  kept, book-relative lag flags a settled runner while its teammate stays fresh).
- **Largely subsumed:** explicit market-state capture (greyed/`.disabled` buttons per scraper).
  Per-cell freshness already ages out settled/suspended markets, so a separate state schema is
  now a refinement, not a necessity.
- **Then (Tier 2):** switch value scoring to the Premium sharp-reference; add capture-time sanity.

## Files this touches (post-match refactor)
- `apps/odds_dashboard/scrapers/*.py` — stamp `last_changed` + capture `state` per runner.
- `apps/odds_dashboard/models.py` — extend `RunnerOdds` with ts/state.
- `apps/odds_dashboard/live_dashboard.py` — carry ts/state into `build_data()` + the export.
- `apps/edge_dashboard/live_bridge.py` — parse ts/state into `Cell`.
- `apps/edge_dashboard/odds_source.py` + `hedge_engine.py` — consume confidence in detection.
