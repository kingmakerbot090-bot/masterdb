# stack.ps1 -- idempotent "keep the cricket stack alive" script for an always-on machine.
#
# Ensures these are running; starts ONLY what is down (safe to run repeatedly):
#   1. odds_dashboard  (:8501) -- the scraper that writes data/live/live_odds.json
#   2. a browser tab on :8501  -- Streamlit runs the scraper only for a live SESSION;
#                                 this tab keeps that session alive 24/7
#   3. edge_dashboard  (:8530) -- the arbs/analysis UI (optional but cheap)
#   4. price_poller            -- appends live prices to data/processed/price_history.jsonl
#   5. size_feed               -- polls public size JSON -> data/live/live_sizes.json
#
# Run at boot AND every ~5 min from Task Scheduler; it doubles as start + watchdog.
# Logs to ops/logs/stack.log. See ops/README.md for the Task Scheduler setup.
#
# ALERTING: set the env var CRICKET_NTFY_TOPIC to a private random topic name and install
# the ntfy app on your phone. When the stack is unhealthy on two CONSECUTIVE checks, this
# pushes a notification. Without it, a 3am failure is silent -- as one already was.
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
$STATE   = Join-Path $REPO "state"
New-Item -ItemType Directory -Force -Path $LOGDIR | Out-Null
New-Item -ItemType Directory -Force -Path $STATE  | Out-Null

function Log($m) {
    "$(Get-Date -Format 'yyyy-MM-dd HH:mm:ss')  $m" |
        Tee-Object -FilePath (Join-Path $LOGDIR "stack.log") -Append
}

# ---- 0. single instance ----------------------------------------------------
# Two overlapping ticks (a manual run racing a scheduled one) would each see a service
# "down" during its start-up window and launch a SECOND copy. Two price_pollers append
# duplicate rows to price_history.jsonl -- the one dataset we never want to corrupt.
$LOCK = Join-Path $STATE "stack.lock"
if (Test-Path $LOCK) {
    $age = ((Get-Date) - (Get-Item $LOCK).LastWriteTime).TotalSeconds
    $holder = (Get-Content $LOCK -ErrorAction SilentlyContinue | Select-Object -First 1)
    $alive = $false
    if ($holder) { $alive = [bool](Get-Process -Id ([int]$holder) -ErrorAction SilentlyContinue) }
    if ($alive -and $age -lt 240) {
        Log "another stack.ps1 (pid $holder) is running - exiting"
        exit 0
    }
}
"$PID" | Set-Content -Path $LOCK -Encoding ascii

try {

function Port-Up([int]$p) {
    return [bool](Get-NetTCPConnection -LocalPort $p -State Listen -ErrorAction SilentlyContinue)
}
function Proc-Running([string]$needle) {
    # Must be a PYTHON process whose command line mentions the script. The old predicate
    # matched ANY process containing the needle -- including the powershell/bash process
    # running this very query, and any editor with the file open. It therefore reported
    # a DEAD poller as alive, permanently, and the watchdog never restarted it.
    return [bool](Get-CimInstance Win32_Process |
        Where-Object { $_.Name -match 'python' -and $_.CommandLine -like "*$needle*" })
}
function Http-Ok([string]$url) {
    # A hung Streamlit still holds its port, so LISTEN is not liveness.
    try {
        $r = Invoke-WebRequest -Uri $url -TimeoutSec 5 -UseBasicParsing
        return ($r.StatusCode -eq 200)
    } catch { return $false }
}
function Feed-Fresh([int]$maxAgeSec = 45) {
    # Process-liveness only: the export writer rewrites live_odds.json ~2x/sec whether or
    # not the scrapers are producing anything. A fresh mtime means the writer thread is
    # alive; it does NOT mean scraping is happening. See Scrapers-Alive.
    $f = Join-Path $REPO 'data\live\live_odds.json'
    if (-not (Test-Path $f)) { return $false }
    return (((Get-Date) - (Get-Item $f).LastWriteTime).TotalSeconds -lt $maxAgeSec)
}
function Scrapers-Alive([int]$maxAgeSec = 25) {
    # The real signal. The export now carries book_age: seconds since each book's last
    # SUCCESSFUL extract. If the freshest book is stale, the browsers are wedged even
    # though the writer keeps stamping the file.
    $f = Join-Path $REPO 'data\live\live_odds.json'
    if (-not (Test-Path $f)) { return $false }
    try { $j = Get-Content -Raw -Path $f | ConvertFrom-Json } catch { return $false }
    if ($null -eq $j.book_age) { return (Feed-Fresh 45) }   # pre-book_age feed: fall back
    $ages = @()
    foreach ($p in $j.book_age.PSObject.Properties) { $ages += [double]$p.Value }
    if ($ages.Count -eq 0) { return $false }
    $min = ($ages | Measure-Object -Minimum).Minimum
    return ($min -lt $maxAgeSec)
}
function KeepAlive-Chrome {
    # A REAL keep-alive Chrome (not just any process whose args mention the profile).
    return (Get-CimInstance Win32_Process |
        Where-Object { $_.Name -eq 'chrome.exe' -and $_.CommandLine -like '*keepalive_profile*' })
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
function Notify([string]$msg) {
    $topic = $env:CRICKET_NTFY_TOPIC
    if (-not $topic) { return $false }
    try {
        Invoke-RestMethod -Method Post -Uri "https://ntfy.sh/$topic" -Body $msg -TimeoutSec 10 | Out-Null
        return $true
    } catch { return $false }
}

# ---- 1. odds_dashboard :8501 ----------------------------------------------
if (-not (Port-Up 8501)) {
    Log "odds_dashboard DOWN -> starting on :8501"
    Start-Process -FilePath $ODDS_PY `
        -ArgumentList '-m','streamlit','run','live_dashboard.py','--server.port','8501','--server.headless','true' `
        -WorkingDirectory $ODDS -WindowStyle Hidden `
        -RedirectStandardOutput (Join-Path $LOGDIR "odds_out.log") `
        -RedirectStandardError  (Join-Path $LOGDIR "odds_err.log")
    Start-Sleep -Seconds 12
} elseif (-not (Http-Ok 'http://localhost:8501/_stcore/health')) {
    Log "WARN: :8501 is LISTENing but not healthy (hung Streamlit?) - leaving it; manual restart may be needed"
}

# ---- 2. session-holding browser tab on :8501 (triggers + sustains scraping) --
# Streamlit starts the scraper thread only when a real websocket session connects, so a
# plain HTTP hit is NOT enough. We keep a real Chrome tab open, detected by its dedicated
# profile dir (a tab's URL is not in any command line).
#
# A keep-alive Chrome that exists but is NOT holding a session (it landed on
# "connection refused" because Streamlit had not bound its port yet) used to keep
# Session-Up true forever, so the feed stayed dead and was never remediated. If the
# scrapers are not alive, the tab is not doing its job: kill it and reopen.
$kaProfile = Join-Path $REPO 'state\keepalive_profile'
if (-not (Scrapers-Alive)) {
    $ka = KeepAlive-Chrome
    if ($ka) {
        Log "keep-alive Chrome exists but scrapers are stale -> killing it to force a fresh session"
        foreach ($p in $ka) { Stop-Process -Id $p.ProcessId -Force -ErrorAction SilentlyContinue }
        Start-Sleep -Seconds 2
    }
    $chrome = Find-Chrome
    if ($chrome) {
        Log "no live :8501 scraping session -> opening keep-alive Chrome tab"
        # The profile path contains a space ("Kanav Chopra"), and CreateProcess splits the
        # argument string on spaces. Unquoted, Chrome received "--user-data-dir=C:\Users\Kanav"
        # plus junk, silently fell back to the DEFAULT profile, and handed the URL to the
        # user's ordinary browser. state\keepalive_profile was therefore never created, and
        # KeepAlive-Chrome (which matches on that path) never saw the tab it had just opened.
        # Quote the value so the path survives as one argument.
        $kaArgs = @('--new-window','--start-minimized',"--user-data-dir=`"$kaProfile`"",'http://localhost:8501')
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

# ---- 6. health verdict + alert on two consecutive failures ------------------
$p8501  = Port-Up 8501
$p8530  = Port-Up 8530
$fresh  = Feed-Fresh 45
$scrape = Scrapers-Alive
$poll   = Proc-Running 'price_poller.py'
$sizef  = Proc-Running 'size_feed.py'
$healthy = ($p8501 -and $fresh -and $scrape -and $poll)

Log ("check done | 8501=" + $p8501 + " 8530=" + $p8530 +
     " feedFresh=" + $fresh + " scrapersAlive=" + $scrape +
     " poller=" + $poll + " sizefeed=" + $sizef + " healthy=" + $healthy)

# One bad check can just be a start-up window; two in a row is a real outage.
$FLAG = Join-Path $STATE "stack_unhealthy.count"
if ($healthy) {
    Remove-Item $FLAG -ErrorAction SilentlyContinue
} else {
    $n = 0
    if (Test-Path $FLAG) { $n = [int](Get-Content $FLAG -ErrorAction SilentlyContinue | Select-Object -First 1) }
    $n = $n + 1
    "$n" | Set-Content -Path $FLAG -Encoding ascii
    if ($n -eq 2) {
        $msg = "cricket stack UNHEALTHY: 8501=$p8501 feedFresh=$fresh scrapersAlive=$scrape poller=$poll"
        if (Notify $msg) { Log "ALERT sent to ntfy" }
        else { Log "ALERT: $msg  (set CRICKET_NTFY_TOPIC to get this on your phone)" }
    }
}

} finally {
    Remove-Item $LOCK -ErrorAction SilentlyContinue
}
