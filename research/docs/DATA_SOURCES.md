# Data sources

Two raw inputs feed the whole pipeline. Both are gitignored (kept under `data/`
or the repo root); this doc records where they come from and what we derive.

## 1. Match data (scorecards / ball-by-ball) — **Cricsheet**

- **Source:** https://cricsheet.org — IPL JSON download:
  https://cricsheet.org/downloads/ipl_json.zip
- **Access:** free, no signup. Attribute Cricsheet per the terms on their site.
- **Format:** one JSON file per match — `meta`, `info` (teams, toss, venue,
  dates, outcome, players, `season`), and `innings` → `overs` → `deliveries`
  (batter, bowler, runs, extras, wickets). **No per-ball timestamps** — only
  delivery order. (This is *why* in-play backtests align on the odds clock, not
  the ball clock.)
- **Coverage in our copy:** seasons 2007/08 → 2026, **1,243 matches**.
- **Get it:**
  ```bash
  # download ipl_json.zip and unzip into:
  data/ipl_json/*.json
  python -m ingest.cricsheet      # -> data/ball_by_ball.parquet, data/matches.parquet
  ```
- Other Cricsheet leagues (BBL, internationals, etc.) use the same format if we
  expand beyond IPL later.

## 2. Odds data — **Betfair historical (BASIC plan)**

- **Source:** Betfair Historical Data service — https://historicdata.betfair.com
  (requires a Betfair account; the **BASIC** tier is free to download).
- **Our file:** `data5yearbasic.tar` in the repo root (~526 MB, gitignored).
- **Format:** a TAR of per-market `bz2` files, each an Exchange Stream API feed
  (newline-delimited `mcm` JSON messages). Path layout:
  `BASIC/<YEAR>/<Mon>/<Day>/<EVENTID>/<MARKETID>.bz2`. BASIC contains the market
  definition (runners, `marketType`, `marketTime`, `inPlay`) + **last traded
  price (`ltp`)** and traded volume, at ~1-minute cadence. No full back/lay
  ladder (that's the Advanced/Pro tiers).
- **What we keep:** only `MATCH_ODDS` markets, only on IPL match dates, joined to
  Cricsheet `match_id` by date + team set.
- **Coverage in our copy:** cricket events 2021–2026; after the IPL join,
  **276 matches** with a price path (dense for 2022–2024 ≈ 97%, partial 2021/
  2025, none 2026). The gaps are real archive holes, not parse errors.
- **Build it:**
  ```bash
  python -m ingest.betfair        # streams the tar -> data/odds.parquet
  ```
- **Alternative source:** The Odds API (`ingest/odds.py`), key-gated; historical
  is paid and ~2020+ only. Betfair is the primary source.

## Derived parsed files (all under `data/`, gitignored)

| file | builder | rows | what |
|---|---|---|---|
| `ball_by_ball.parquet` | `ingest.cricsheet` | 295,732 | one row per delivery |
| `matches.parquet` | `ingest.cricsheet` | 1,243 | one row per match (teams, toss, winner, `method`) |
| `odds.parquet` | `ingest.betfair` | 708,553 | tidy MATCH_ODDS price quotes, joined to `match_id` |
| `inplay_ticks.parquet` | `backtest.inplay` | 320,024 | off-anchored, de-vigged tick table (266 matches) |
| `closing_lines.parquet` | `ingest.betfair.build_closing_lines` | 266 | per-match opening/closing odds + de-vigged closing probs |
| `prematch_predictions.parquet` | `fair_odds.prematch_model` | 1,045 | walk-forward P(win) + fair odds |

### Rebuild everything
```bash
python -m ingest.cricsheet
python -m ingest.betfair
python -m backtest.inplay --rebuild
python -c "from ingest.betfair import build_closing_lines; build_closing_lines()"
python -m fair_odds.prematch_model
```
