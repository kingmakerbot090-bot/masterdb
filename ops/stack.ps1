# stack.ps1 -- idempotent "keep the cricket stack alive" script for an always-on machine.
#
# Ensures these are running; starts ONLY what is down (safe to run repeatedly):
#   1. odds_dashboard  (:8501) -- the scraper that writes data/live/live_odds.json
#   2. a browser tab on :8501  -- Streamlit runs the scraper only for a live SESSION;
#                                 this tab keeps that session alive 24/7
#   3. edge_dashboard  (:8530) -- the arbs/analysis UI (optional but cheap)
#   4. price_poller            -- appends live prices to data/processed/price_history.jsonl
#
# Run at boot AND every ~5 min from Task Scheduler; it doubles as start + watchdog.
# Logs to ops/logs/stack.log. See ops/README.md for the Task Scheduler setup.
#
# NOTE: pure ASCII on purpose -- Windows PowerShell 5.1 mis-parses UTF-8 files without a
# BOM, so no em-dashes / box-drawing / arrows in this file.

$ErrorActionPreference = "SilentlyContinue"

# ---- config (edit paths if the repo/pythons move) --------------------------
$REPO    = "C:\Users\Kanav Chopra\cricket"
$ODDS    = Join-Path $REPO "apps\odds_dashboard"
$EDGE    = Join-Path $REPO "apps\edge_dashboard"
$ODDS_PY = Join-Path $ODDS ".venv\Scripts\python.exe"
$SYS_PY  = "C:\Python314\python.exe"
$LOGDIR  = Join-Path $REPO "ops\logs"
New-Item -ItemType Directory -Force -Path $LOGDIR | Out-Null

function Log($m) {
    "$(Get-Date -Format 'yyyy-MM-dd HH:mm:ss')  $m" |
        Tee-Object -FilePath (Join-Path $LOGDIR "stack.log") -Append
}
function Port-Up([int]$p) {
    return [bool](Get-NetTCPConnection -LocalPort $p -State Listen -ErrorAction SilentlyContinue)
}
function Proc-Running([string]$needle) {
    return [bool](Get-CimInstance Win32_Process |
        Where-Object { $_.CommandLine -like "*$needle*" })
}
function Feed-Fresh([int]$maxAgeSec = 45) {
    # The DEFINITIVE 'is a scraping session alive' signal: the live export refreshes ~2x/sec
    # only while a browser session is connected. If it is fresh, scraping is happening.
    $f = Join-Path $REPO 'data\live\live_odds.json'
    if (-not (Test-Path $f)) { return $false }
    return (((Get-Date) - (Get-Item $f).LastWriteTime).TotalSeconds -lt $maxAgeSec)
}
function KeepAlive-Chrome {
    # A REAL keep-alive Chrome (not just any process whose args mention the profile).
    return [bool](Get-CimInstance Win32_Process |
        Where-Object { $_.Name -eq 'chrome.exe' -and $_.CommandLine -like '*keepalive_profile*' })
}
function Session-Up {
    # Up if the feed is refreshing (real signal) OR a keep-alive Chrome exists. The old code
    # used Proc-Running 'keepalive_profile', which matched ANY process (even this script) with
    # that string and FALSE-POSITIVED -> it skipped opening the tab -> the whole feed went stale.
    if (Feed-Fresh 45) { return $true }
    return (KeepAlive-Chrome)
}
function Find-Chrome {
    $pf   = $env:ProgramFiles
    $pf86 = [Environment]::GetEnvironmentVariable('ProgramFiles(x86)')
    $la   = $env:LOCALAPPDATA
    $cands = @("$pf\Google\Chrome\Application\chrome.exe",
               "$pf86\Google\Chrome\Application\chrome.exe",
               "$la\Google\Chrome\Application\chrome.exe")
    return ($cands | Where-Object { Test-Path $_ } | Select-Object -First 1)
}

# ---- 1. odds_dashboard :8501 ----------------------------------------------
if (-not (Port-Up 8501)) {
    Log "odds_dashboard DOWN -> starting on :8501"
    Start-Process -FilePath $ODDS_PY `
        -ArgumentList '-m','streamlit','run','live_dashboard.py','--server.port','8501','--server.headless','true' `
        -WorkingDirectory $ODDS -WindowStyle Hidden `
        -RedirectStandardOutput (Join-Path $LOGDIR "odds_out.log") `
        -RedirectStandardError  (Join-Path $LOGDIR "odds_err.log")
    Start-Sleep -Seconds 8
}

# ---- 2. session-holding browser tab on :8501 (triggers + sustains scraping) --
# Streamlit starts the scraper thread only when a real websocket session connects,
# so a plain HTTP hit is NOT enough. We keep a real Chrome tab open and detect it by
# the dedicated profile dir (Chrome keeps --user-data-dir in its main process args; a
# tab's URL is NOT in any command line).
if (-not (Session-Up)) {
    $chrome = Find-Chrome
    if ($chrome) {
        Log "no live :8501 session (feed stale) -> opening keep-alive Chrome tab"
        $kaProfile = Join-Path $REPO 'state\keepalive_profile'
        $kaArgs = @('--new-window','--start-minimized',"--user-data-dir=$kaProfile",'http://localhost:8501')
        Start-Process -FilePath $chrome -ArgumentList $kaArgs
    } else {
        Log "WARN: Chrome not found - scraper session cannot be auto-triggered"
    }
}

# ---- 3. edge_dashboard :8530 ----------------------------------------------
if (-not (Port-Up 8530)) {
    Log "edge_dashboard DOWN -> starting on :8530"
    Start-Process -FilePath $SYS_PY `
        -ArgumentList '-m','streamlit','run','app.py','--server.port','8530','--server.headless','true' `
        -WorkingDirectory $EDGE -WindowStyle Hidden `
        -RedirectStandardOutput (Join-Path $LOGDIR "edge_out.log") `
        -RedirectStandardError  (Join-Path $LOGDIR "edge_err.log")
}

# ---- 4. price_poller (headless capture) -----------------------------------
if (-not (Proc-Running "price_poller.py")) {
    Log "price_poller DOWN -> starting"
    Start-Process -FilePath $SYS_PY -ArgumentList 'price_poller.py' `
        -WorkingDirectory $EDGE -WindowStyle Hidden `
        -RedirectStandardOutput (Join-Path $LOGDIR "poller_out.log") `
        -RedirectStandardError  (Join-Path $LOGDIR "poller_err.log")
}

# ---- 5. size_feed (live fillable-size poller -> data/live/live_sizes.json) --
# Polls the exchanges' PUBLIC size JSON (SkyExch fancy/premium + TomExch dabba) so arbs can be
# sized to real liquidity. Pure requests, no browser/login. shadow_exec reads live_sizes.json.
if (-not (Proc-Running "size_feed.py")) {
    Log "size_feed DOWN -> starting"
    Start-Process -FilePath $SYS_PY -ArgumentList 'size_feed.py' `
        -WorkingDirectory $EDGE -WindowStyle Hidden `
        -RedirectStandardOutput (Join-Path $LOGDIR "size_feed_out.log") `
        -RedirectStandardError  (Join-Path $LOGDIR "size_feed_err.log")
}

Log ("check done | 8501=" + (Port-Up 8501) + " 8530=" + (Port-Up 8530) +
     " session=" + (Session-Up) + " feedFresh=" + (Feed-Fresh 45) +
     " poller=" + (Proc-Running 'price_poller.py') +
     " sizefeed=" + (Proc-Running 'size_feed.py'))
