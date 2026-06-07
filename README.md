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
│   ├── paper_trade.py     # Step 3 (TODO)
│   └── clv.py             # Step 4 (TODO)
├── tests/
│   ├── test_cricsheet.py  # row counts + no future-ball ordering
│   ├── test_no_leakage.py # THE GATE — point-in-time discipline
│   ├── test_odds.py       # odds parse / de-vig / join logic
│   ├── test_betfair.py    # Betfair stream parse + closing-line logic
│   └── test_prematch_model.py  # Step 2 done-when: beats coin-flip + calibrated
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

## Not in the MVP

Evolution, mutation, leaderboards, trait vectors, LLM data-layer, specialist
teams, ball-by-ball Monte Carlo, multiple leagues, Kelly sizing. All of it comes
after Step 4 works.
