---
name: dashboard
description: Start, stop, restart, or check the cricket odds dashboard (live_dashboard.py). Use whenever the user says "start/stop/restart/run/open the dashboard" or asks why it isn't loading or showing data. Applies to the project at c:\Users\Kanav Chopra\dash.
---

# Dashboard lifecycle

The app is a Streamlit script, `live_dashboard.py`, served on **port 8501**. It also
runs an internal data server on **8765** and a Peach CDP Chrome on **9222**.

## Start

```bash
python -m streamlit run live_dashboard.py --server.headless true --server.port 8501
```

Run it in the background. Then wait for health before declaring it up:

```bash
until curl -s -o /dev/null -w "%{http_code}" http://localhost:8501/_stcore/health 2>/dev/null | grep -q 200; do sleep 1; done; echo "server up"
```

Then open it: `Start-Process "http://localhost:8501"` (PowerShell). Tell the user to
**select a match** — scrapers only spin up once a match is chosen.

## Stop

Stop the background task (TaskStop with its id). Note: the Peach Chrome on 9222 is
intentionally left running to keep the Cloudflare clearance warm for next start —
only kill it if the user explicitly asks.

## Restart (after a code change)

Stop the running task, then start again (commands above). A restart is required for any
change to `live_dashboard.py` or `scrapers/`. `player_aliases.json` is hot-reloaded and
needs no restart.

## Diagnosing "not working" / "no data" / "code showing"

1. Read the Streamlit task output file and `live_dashboard.log` (in project root).
2. **Raw JSON / "code" on the page** → port conflict; the data server must be on 8765,
   never 8501/8502 (Windows lets `127.0.0.1:PORT` shadow Streamlit's `0.0.0.0:PORT`).
3. **"No market data" / empty table** → usually innings break or rain delay; exchanges
   suspend fancy markets. Confirm via the log: scrapers will show `Extracted 0 markets`.
   Not a bug if the match is interrupted.
4. **Peach column empty** → either the match isn't listed on Peach, or Cloudflare. Check
   the log for `spawn_cdp_chrome` / `CDP connected`; `login_peach.py` warms it manually.
5. To inspect the live table without a browser, fetch the data server:
   `http://127.0.0.1:8765/` returns `{"html": "..."}` — the rendered table.

## Verifying a normalization fix on live data

The rendered HTML at `http://127.0.0.1:8765/` shows pretty labels, not base keys. To see
which site columns a row fills, parse the `<td class="td-lbl">` label + the value cells.
Prefer proving fixes with `python test_drummond.py` (ALL PASSED), which doesn't need a
running app or a selected match.
