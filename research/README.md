# cricket-research

MVP: one league (IPL), one season's worth of discipline, one dumb agent, real CLV.

The goal is to prove the unglamorous foundation works end-to-end — ingest real
data, compute fair odds, place paper bets with a single hard-coded agent, and
measure closing-line value (CLV) out-of-sample, all leakage-free. No evolution,
no LLMs, no specialists yet.

## Build order (each step gates the next)

1. **Ingest & join** — parse Cricsheet IPL JSON into tidy ball-by-ball; load
   odds; build `state_at(match_id, ball_n)` returning only what was knowable
   *before* that ball. ← **DONE** (`ingest/cricsheet.py`, `ingest/odds.py`,
   `state/point_in_time.py`). Live odds fetch is gated on an API key — see below.
2. **Fair odds** — pre-match win probability (logistic regression) → fair odds.
   ← **DONE** (`fair_odds/prematch_model.py`).
3. **One hard-coded agent + paper betting** — bet on a 5%+ edge, flat stake, log
   every bet.
4. **CLV** — compare entry odds to de-vigged closing odds, out-of-sample.

## Repo structure

```
cricket-research/
├── data/                  # parquet, duckdb, raw zips (gitignored)
├── ingest/
│   ├── cricsheet.py       # Step 1 — DONE
│   ├── betfair.py         # Step 1 — DONE (PRIMARY odds source; needs Betfair files)
│   └── odds.py            # Step 1 — DONE (The Odds API fallback + shared helpers)
├── state/
│   └── point_in_time.py   # state_at() — leakage firewall — DONE
├── fair_odds/
│   └── prematch_model.py  # Step 2 — DONE (Elo + walk-forward logistic regression)
├── agents/
│   └── fixed_agent.py     # Step 3 (TODO)
├── backtest/
│   ├── inplay.py          # In-play strategy backtester — DONE
│   ├── paper_trade.py     # Step 3 (TODO)
│   └── clv.py             # Step 4 (TODO)
├── tests/
│   ├── test_cricsheet.py  # row counts + no future-ball ordering
│   ├── test_no_leakage.py # THE GATE — point-in-time discipline
│   ├── test_odds.py       # odds parse / de-vig / join logic
│   ├── test_betfair.py    # Betfair stream parse + closing-line logic
│   ├── test_prematch_model.py  # Step 2 done-when: beats coin-flip + calibrated
│   └── test_inplay.py     # in-play backtester: P&L math + entry causality
└── README.md
```

## Setup

```bash
pip install -r requirements.txt
```

## Step 1, part 1 — Cricsheet ingest (done)

Get the data by hand (free, no signup):

```bash
# download https://cricsheet.org/downloads/ipl_json.zip and unzip into:
data/ipl_json/*.json
```

Build the tidy tables:

```bash
python -m ingest.cricsheet
```

This writes two Parquet files under `data/`:

* **`ball_by_ball.parquet`** — one row per delivery. Columns: `match_id`,
  `innings`, `innings_team`, `over` (0-indexed, native Cricsheet), `ball`
  (1-indexed within the over, extras included), `delivery_no` (1-indexed
  monotonic sequence within the innings — the point-in-time ordering key),
  `batter`, `bowler`, `non_striker`, `runs_batter`, `runs_extras`,
  `runs_total`, `wicket`, `wicket_kind`, `player_dismissed`.
* **`matches.parquet`** — one row per match: teams, toss, venue, date, season,
  winner, victory margin, and `method` (`"D/L"` for rain-affected matches —
  these have revised targets, so flag them downstream).

### Verification (the "done when")

```bash
python -m pytest tests/test_cricsheet.py -v
```

The tests guard two things: **row counts** (tidy rows == raw JSON deliveries,
per match and overall) and **no delivery references a future ball**
(`delivery_no` is a gapless `1..N` per innings and `(over, ball)` never goes
backwards as `delivery_no` increases).

Current dataset: **1,243 matches → 295,732 deliveries** (seasons 2007/08–2026).
Hand-checks against scorecards reconcile, and as an independent cross-check,
**545/558** matches won "by runs" have a parsed `innings1 − innings2` margin
that exactly equals the recorded victory margin. The 13 that differ are all
`method = D/L` (rain-shortened) matches — expected, not a parsing error.

## Step 1, part 2 — point-in-time state + odds (done)

### `state/point_in_time.py` — the leakage firewall

`state_at(match_id, ball_n)` returns everything knowable **strictly before**
global delivery `ball_n` (1-based across the match): innings, batting/bowling
team, score/wickets, overs bowled, balls remaining, run rate, and (innings 2+)
target / required run rate. It exposes **no** outcome field — winner, margin and
`method` never enter here. Every feature in later steps must be derived through
this function (see `.claude/skills/no-leakage-discipline`).

```python
from state.point_in_time import StateProvider
sp = StateProvider.load()
sp.state_at("1082591", 126)   # first ball of the chase: 0/0, target 208
```

### Odds — `ingest/betfair.py` (primary) + `ingest/odds.py` (helpers/fallback)

Match-winner (MATCH_ODDS) prices over time, joined to Cricsheet matches and
de-vigged into one common schema, whatever the source.

**Betfair historical (chosen source).** Betfair ships Exchange Stream files
(bz2 NDJSON of market-change messages). `betfair.parse_market_stream` carries
the running market definition + last-traded price forward into a tidy
price-over-time table; `closing_price` returns the last *pre-off* traded price
(in-play prices excluded — that's the CLV benchmark) and `entry_price` the price
at the bet time.

```bash
# put downloaded IPL MATCH_ODDS files under data/betfair/ (.bz2), then:
python -m ingest.betfair        # -> data/odds.parquet (joined to match_id)
```

**Shared, source-agnostic logic in `ingest/odds.py`** (tested, no key/data
needed): `normalize_team` (franchise renames), `devig` / `devig_two_way`,
`map_events_to_matches` (date + team-set join), `pick_snapshot_price`. It also
contains a The Odds API v4 client as a fallback (`ODDS_API_KEY`).

**Honest limitation:** real prices require the actual data — Betfair historical
files (paid account) or an Odds API key (historical is paid, ~2020+). Nothing
is fabricated; the parsers/logic are fully tested against synthetic fixtures, so
Step 4 CLV runs the moment real files are dropped in. CLV is measurable only on
matches with odds coverage.

### The leakage gate

```bash
python -m pytest tests/test_no_leakage.py   # run after ANY feature/state change
```

Its centerpiece corrupts every delivery at/after `ball_n` and asserts
`state_at` is unchanged — a direct proof the state reads only the past. Plus an
independent reference recomputation, monotonicity, empty-start, no-outcome-field,
and final-reconciliation checks. **26 tests pass across the suite.**

## Step 2 — pre-match fair-odds model (done)

`fair_odds/prematch_model.py` predicts P(team batting first wins) with logistic
regression on three pre-match features, then `fair odds = 1 / P`:

* `elo_diff` — chronological **Elo** (team-strength proxy), each team's rating
  *before* this match. Computed by walking matches in date order, so it can only
  reflect earlier results (the leakage test corrupts future results and asserts
  a match's Elo is unchanged).
* `a_won_toss` — did the bats-first team win the toss.
* `home_adv` — +1/-1/0 from a static franchise→home-city map (structural).

Validation is **walk-forward**: for each season `n`, fit only on seasons `< n`
and predict `n` (never shuffled across time; the scaler is fit on the training
fold only).

```bash
python -m fair_odds.prematch_model     # prints Brier table, writes predictions + plot
```

### Result (honest)

| metric | value |
|---|---|
| Brier (model, walk-forward, n=1045) | **0.2490** |
| Brier (coin-flip) | 0.2500 ← the bar |
| Brier (base rate) | 0.2482 |
| Accuracy | 0.545 |

The model **beats coin-flip** and is **well-calibrated in the dense bins**
(`data/calibration.png`). The headline finding is honest: with simple
team-strength features, IPL pre-match is **close to a coin flip** — no Elo
setting (K 16–80, any season-regression) exceeds ~53% directional accuracy. The
single strongest pre-match signal is the **chasing advantage**: the team batting
first wins only **45.3%** of the time, so "back the chaser" alone scores ~0.248
Brier. Elo/toss/home add little on top. This is exactly the "~50% is fine,
measure it honestly" outcome the MVP anticipates; the value is a calibrated,
leakage-free probability to compare against the market in Steps 3–4.

## In-play strategy backtester (`backtest/inplay.py`)

A general engine for testing in-play price-action strategies on the Betfair
MATCH_ODDS path. **Key data constraint:** Cricsheet has no per-ball timestamps,
so we can't align "ball N ↔ odds at time T". Instead strategies run on the
timestamped Betfair stream and settle on the final result.

`build_inplay_ticks` produces one off-anchored, de-vigged tick table for every
covered match. `minutes` is measured from the **off** (first in-play quote) —
knowable live, unlike a fraction-of-total-match (which needs the end time and
would be look-ahead).

A `Strategy` is declarative: **selection** (`pre_fav`/`pre_dog`/`bats_first`/
`bowls_first`) → **pre-off filter** → **entry trigger** (`odds`/`drift_mult`/
`prob` ≥/≤ value) → **side** (back/lay) → **time window** → optional
**exit/cash-out** (close hedged at the first post-entry tick meeting an exit
trigger, instead of holding to settlement). The engine enters at the first
qualifying tick using only data up to that instant, so it's leakage-safe by
construction (`test_inplay.py` corrupts all future ticks and asserts the entry
doesn't move).

Engine functions: `backtest` (bet log) · `evaluate` (win%, Wilson CI, ROI) ·
`run_strategies` (ranked table + max-drawdown) · `equity_curve` / `max_drawdown`
(risk) · `by_segment` (per-season stability) · `sweep` (robustness across
thresholds) · `save_betlog` (audit).

```bash
python -m backtest.inplay --rebuild               # build ticks + rank strategies
python -m backtest.inplay --slippage 0.05         # stress execution
```

### Example results (266 matches, 2022–2025, 5% commission)

Originating idea — *lay an opening favourite (≤1.8) that drifts during innings 1*:

| strategy | bets | win% | 95% CI | pnl/bet | breakeven% |
|---|---|---|---|---|---|
| lay_fav_drift_1.4× | 84 | 72.6 | 62–81 | +0.26u | 61.8 |
| lay_drifting_fav ≥2.50 | 46 | 71.7 | 58–83 | +0.24u | 61.5 |
| lay_drifting_fav ≥2.30 | 55 | 69.1 | 56–80 | +0.23u | 58.4 |
| back_drifting_fav ≥2.30 *(control)* | 55 | 30.9 | 20–44 | −0.28u | 58.4 |

The lay-drift family is consistently +EV across thresholds and **holds up under
slippage** (still +0.19–0.22u/bet at 5% slippage). The contrarian `back` control
is the exact mirror image (−0.28u) — a settlement sanity check.

**Per-season stability is not uniform**, though: for `lay_fav_drift_1.4×` the
edge is concentrated in 2022 (+0.42u/bet) and 2025 (+0.55u), while **2023 was
negative (−0.10u)**. With ~20 bets/season the per-season noise is large — more
reason to treat this as a research signal, not a proven edge.

**Honest caveats:** small samples (wide CIs); 2022–2025 IPL only; fills assumed
at the *traded* price (real laying faces the spread + ~5s in-play bet delay —
`--slippage` stresses this); thresholds not exhaustively swept. This is a
research signal, not advice.

## Not in the MVP

Evolution, mutation, leaderboards, trait vectors, LLM data-layer, specialist
teams, ball-by-ball Monte Carlo, multiple leagues, Kelly sizing. All of it comes
after Step 4 works.
