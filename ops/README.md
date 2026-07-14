# ops/ — run the cricket stack 24/7 on an always-on machine

Goal: keep **data capture** running when your laptop is off, on a home always-on
machine (residential IP — needed because Cloudflare blocks datacenter IPs and headless
Chrome). Two scripts + Windows Task Scheduler do the whole job.

## What runs

| Script | Role | Cadence |
|---|---|---|
| `stack.ps1` | Ensures odds_dashboard(:8501) + a keep-alive browser session + edge_dashboard(:8530) + `price_poller` are all up; starts only what's down | **at boot + every 5 min** (start *and* watchdog) |
| `retest.ps1` | Rebuilds the training table, reruns the walk-forward gate, appends a row to `data/processed/metrics_history.csv` | **nightly** (or weekly) |

Everything logs to `ops/logs/`.

## Shadow-mode arb session (on demand, during a live match)

`shadow_session.ps1` is a **one-command** launcher for collecting auto-execution feasibility
data during a live match. It brings the stack up (via `stack.ps1`) and starts the **shadow
executor** (`apps/edge_dashboard/shadow_exec.py --watch`) in its own window, which detects arbs,
re-confirms them at simulated click-time (0.5 / 1 / 2 / 3 s), and logs whether each survived.
**It places nothing and risks nothing.**

```powershell
powershell -ExecutionPolicy Bypass -File ops\shadow_session.ps1
```

Then open http://localhost:8501 (or :8530), pick the **live** match, and walk away. Survival
data lands in `data/processed/shadow/shadow_orders.jsonl` (+ `shadow_stats.json`). Afterwards,
`python shadow_exec.py --report` (in `apps/edge_dashboard`) prints the survival curve — the
number that decides whether wiring real bet placement is worth it. Stop by closing the shadow
window.

## Honest scope (read this)

- The **pre-match model failed its gate** — running it on a schedule will NOT make edge
  appear. What genuinely compounds here is the **price feed** (`data/processed/price_history.jsonl`),
  which grows continuously and enables the *in-play / book-divergence* angle we haven't
  tested yet. `metrics_history.csv` lets you watch for the day `brier_improve` turns
  positive or a segment edge emerges — a trigger to look again, not an auto-improver.
- **Outcome capture is NOT yet automated.** Prices are logged automatically, but the
  *labels* (`actual_runs` per player) still come from the manually-maintained
  `playertoday_combined_all.csv`. Until we add auto-scorecard capture, `retest.py`
  re-runs on the existing labeled set + whatever you add to that file. Auto-labeling is
  the next build if you want true hands-off outcome learning.
- The **scraper needs a live browser session** — Streamlit only scrapes while a session
  is connected. `stack.ps1` keeps a minimized Chrome tab on :8501 for that; the watchdog
  reopens it if it dies. Keep the machine logged into a desktop session (the headed
  Chrome that beats Cloudflare needs one).

## One-time setup on the always-on machine

1. Copy the repo to the machine (or it's already there). Confirm paths at the top of
   `stack.ps1` / `retest.ps1` match (`$REPO`, `$ODDS_PY`, `$SYS_PY`).
2. Ensure prerequisites exist there: the two `.venv`s / `C:\Python314` with deps
   (`streamlit playwright pandas scikit-learn pyarrow`), the `apps/edge_dashboard/cricsheet`
   data, exchange credentials in `apps/odds_dashboard/config.py`, and Chrome installed.
3. Register two scheduled tasks (PowerShell, as your user, "Run whether logged on or not"
   is fine but the scraper prefers an interactive desktop — see note above):

```powershell
$ps = "powershell.exe"
$stack  = '-NoProfile -ExecutionPolicy Bypass -File "C:\Users\Kanav Chopra\cricketantigravity\ops\stack.ps1"'
$retest = '-NoProfile -ExecutionPolicy Bypass -File "C:\Users\Kanav Chopra\cricketantigravity\ops\retest.ps1"'

# stack: at logon, then every 5 minutes (start + watchdog)
$t1 = New-ScheduledTaskTrigger -AtLogOn
$t2 = New-ScheduledTaskTrigger -Once -At (Get-Date) -RepetitionInterval (New-TimeSpan -Minutes 5) -RepetitionDuration ([TimeSpan]::MaxValue)
Register-ScheduledTask -TaskName "cricket-stack" -Action (New-ScheduledTaskAction -Execute $ps -Argument $stack) -Trigger $t1,$t2 -RunLevel Highest -Force

# retest: nightly at 03:30
$t3 = New-ScheduledTaskTrigger -Daily -At 3:30am
Register-ScheduledTask -TaskName "cricket-retest" -Action (New-ScheduledTaskAction -Execute $ps -Argument $retest) -Trigger $t3 -RunLevel Highest -Force
```

4. Verify: `powershell -File ops\stack.ps1` then check `ops/logs/stack.log` and that
   `data/live/live_odds.json` is refreshing and `price_history.jsonl` is growing.

## Peach / Cloudflare note

Peach needs a warm Chrome session. If the odds dashboard shows Peach blocked after a
reboot, run `apps/odds_dashboard/login_peach.py` once (dashboard stopped) to warm it,
then let `stack.ps1` bring the stack back. Peach CDP Chrome lives on port 9222 and is
left running deliberately.

## Stop / disable

`Unregister-ScheduledTask -TaskName cricket-stack,cricket-retest`, then run
`apps/odds_dashboard/Stop-Dashboard.bat` (or kill the :8501/:8530/poller processes).
