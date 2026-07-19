# newdash — live edge dashboard (arbs + predictions)

Single-page dashboard reading live odds from the `dash` project and turning them into
**Premium↔session arbs** and **player-runs/balls predictions** grounded in real
Cricsheet data, batter-vs-bowler matchups, and pitch conditions.

## Run

```bash
cd "C:\Users\Kanav Chopra\newdash"
python -m streamlit run app.py --server.port 8530      # http://localhost:8530
```
Requires the `dash` project running (it writes the live-odds export this reads).

## Pipeline
1. **Live odds** ← dash export (`scraper_state/live_odds.json`); match dropdown drives dash.
2. **Arbs** — Premium decimal vs session line-as-decimal, same-event, line-scale guarded.
3. **Predictions** per key batter:
   - **fair line** = median of last ~16 innings (6mo, 12mo fallback) from Cricsheet
   - **× matchup** = real batter-vs-bowler H2H vs the opposition attack
   - **× pitch** = innings-specific (bat-first par vs 2nd-innings par) + venue history + preview
   - **runs vs balls** — recommends the tighter/condition-appropriate market
   - vs the **live exchange line** → BACK / LAY / HOLD with confidence
4. **Daily auto-refresh** of the Cricsheet cache (background, in-app).

## Data
`refresh.py` downloads Cricsheet (MLC/SA20/ILT20/IPL/T20s/CPL) and rebuilds the cache
(`python cricsheet_stats.py`). The raw data + cache are gitignored.

## Files
`app.py` · `hedge_engine.py` · `live_bridge.py` · `odds_source.py` · `research.py`
(intel/venue/pitch) · `cricsheet_stats.py` (real stats) · `model.py` (predictions) ·
`refresh.py` · `test_hedge_engine.py`

## Status
Engine + predictions verified; odds are live when dash feeds them (else sample).
**Directional, not financial advice** — predictions are leans, only arbs are price-locked;
small-sample / new-venue reads are flagged.
