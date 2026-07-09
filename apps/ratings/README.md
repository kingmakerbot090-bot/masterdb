# Toy T20 Match Simulator — a miniature "Starlizard for cricket"

A working, four-layer quantitative cricket model built on **136,598 real
ball-by-ball deliveries from 577 IPL matches (2008–2016, Cricsheet data)**.
It is a teaching-scale version of how professional betting syndicates and
team-analytics firms model the game.

## The four layers (mirrors how the real operations work)

| Layer | File | What it does |
|-------|------|--------------|
| 1. Data | `parse_data.py` | Flattens Cricsheet YAML into one row per ball |
| 2. Ratings | `ratings.py` | Per-player, per-phase outcome distributions with Bayesian shrinkage |
| 3. Simulation | `simulator.py` | Ball-by-ball Monte Carlo: blend baseline × batter × bowler, play 20 overs, repeat 5,000× |
| 4. Pricing | `simulator.py` + `run_demo.py` | Win % → fair odds → edge vs market odds → Kelly stake |

## Run it

```bash
pip install pandas numpy pyyaml
python parse_data.py <folder_of_cricsheet_yaml> deliveries.csv   # Layer 1
python ratings.py                                                # Layer 2
python run_demo.py                                               # Layers 3+4
```

`deliveries.csv`, `baseline.csv`, `batter_ratings.csv` and
`bowler_ratings.csv` are already included, so you can jump straight to
`run_demo.py`. Fresh data (up to today, all formats, free) is at
cricsheet.org — the parser reads it unchanged.

## How each layer works

**Ratings.** Every legal ball has one of 7 outcomes: 0,1,2,3,4,6,W.
For each player we count outcomes *per phase* (powerplay / middle / death)
and shrink toward the league average by `n/(n+300)` — so a 25-ball sample
barely moves a player off "average", while a 3,000-ball sample dominates.
Sanity check it passes: the model's top death-overs hitter is AB de
Villiers, with MS Dhoni combining elite scoring and the lowest dismissal
rate on a 1,000-ball sample.

**Simulation.** For each delivery:
`P(outcome) ∝ baseline(phase) × batterEffect × bowlerEffect`, renormalised,
then sampled. Strike rotation, wickets, and end-of-over swaps are tracked.
Two innings make a match; 5,000 matches make a probability.

**Pricing.** If the model says P(win)=52.5%, fair odds are 1/0.525 = 1.90.
If a bookmaker offers 2.10, expected value is +10.3% per unit staked and the
Kelly criterion sizes the bet. Real syndicates win not by being right about
one match but by being slightly better calibrated than the market over
thousands of bets.

## Where this toy falls short of the real thing (= your extension list)

1. **Venue & pitch effects** — add a venue multiplier learned from data
2. **Toss, dew, chase pressure** — condition the second innings on target
3. **Dynamic batting order** — promote hitters when behind the rate
4. **Realistic bowling changes** — captains react to match state
5. **Time-weighted form** — recent balls should count more than 2008 balls
6. **Wides/no-balls** — currently ignored (~5% of deliveries)
7. **Calibration testing** — backtest: of matches the model called 60/40,
   did the favourite really win ~60%? This is THE professional discipline.
8. **In-play repricing** — re-run the sim from the current match state

## The honest disclaimer

This is for learning data science, not for betting. Real syndicates have
proprietary data, decades of calibration, and execution infrastructure you
don't — the market price already contains their information, which is why
naive models lose money after the bookmaker's margin. (Also, real-money
betting on cricket is illegal in most of India.) As an analytics portfolio
project, though, this is genuinely strong material — the same skills are
what IPL franchise analytics departments hire for.
