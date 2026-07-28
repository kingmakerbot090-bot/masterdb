# start_all.ps1 -- one-click bring-up of the merged cricket dashboard + scraper stack.
#
# Starts (only what is down):
#   1. the merged dashboard on :8501  (Live Odds | Edge | Meter tabs, one Streamlit process)
#   2. a keep-alive Chrome tab on :8501 -- Streamlit only scrapes while a real session is
#      connected, so this tab is what actually gets data flowing. Peach's CDP Chrome (:9222)
#      auto-spawns from inside the scraper.
#
# MANUAL LOGIN: the scrapers no longer type credentials (config.MANUAL_LOGIN=True). When a
# book's session is logged out its browser window comes to the front and waits for you to log
# in by hand; scraping resumes the moment you are in. So after this script opens the windows,
# log into Sky / Peach (allpanel) if prompted. TomExch is public (no login).
#
# Pair with kill_all.ps1 to stop everything. Pure ASCII (Windows PowerShell 5.1 mis-parses
# UTF-8 without a BOM).

$ErrorActionPreference = "SilentlyContinue"

$REPO   = "C:\Users\HP\Downloads\cricketantigravity"
$ODDS   = Join-Path $REPO "apps\odds_dashboard"
$MERGED = Join-Path $REPO "apps\dashboard\app.py"
$PY     = Join-Path $ODDS ".venv\Scripts\python.exe"
$LOGDIR = Join-Path $REPO "ops\logs"
$STATE  = Join-Path $REPO "state"
$KAPROF = Join-Path $STATE "keepalive_profile"
New-Item -ItemType Directory -Force -Path $LOGDIR | Out-Null

function Port-Up([int]$p) {
    return [bool](Get-NetTCPConnection -LocalPort $p -State Listen -ErrorAction SilentlyContinue)
}
function Find-Chrome {
    $c = @("$env:ProgramFiles\Google\Chrome\Application\chrome.exe",
           "${env:ProgramFiles(x86)}\Google\Chrome\Application\chrome.exe",
           "$env:LOCALAPPDATA\Google\Chrome\Application\chrome.exe") |
         Where-Object { Test-Path $_ } | Select-Object -First 1
    return $c
}

Write-Host "=== cricket dashboard: start_all ===" -ForegroundColor Cyan

if (-not (Test-Path $PY)) {
    Write-Host "ERROR: venv python not found at $PY" -ForegroundColor Red
    Write-Host "The odds_dashboard .venv is missing or its pyvenv.cfg points at a dead path."
    Read-Host "Press Enter to exit"; exit 1
}

# 1. merged dashboard on :8501
if (Port-Up 8501) {
    Write-Host "dashboard already up on :8501" -ForegroundColor Yellow
} else {
    Write-Host "starting merged dashboard on :8501 ..."
    Remove-Item (Join-Path $STATE "scraper_owner.json") -ErrorAction SilentlyContinue
    Start-Process -FilePath $PY `
        -ArgumentList '-m','streamlit','run',$MERGED,'--server.port','8501','--server.headless','true' `
        -WorkingDirectory $ODDS -WindowStyle Hidden `
        -RedirectStandardOutput (Join-Path $LOGDIR "merged_out.log") `
        -RedirectStandardError  (Join-Path $LOGDIR "merged_err.log")
    # wait for health
    for ($i = 0; $i -lt 20; $i++) {
        Start-Sleep -Seconds 2
        try {
            if ((Invoke-WebRequest -Uri "http://localhost:8501/_stcore/health" -TimeoutSec 3 -UseBasicParsing).StatusCode -eq 200) {
                Write-Host "dashboard healthy on :8501" -ForegroundColor Green; break
            }
        } catch { }
    }
}

# 2. keep-alive Chrome session (triggers + sustains scraping)
$ka = Get-CimInstance Win32_Process |
      Where-Object { $_.Name -eq 'chrome.exe' -and $_.CommandLine -like '*keepalive_profile*' }
if ($ka) {
    Write-Host "keep-alive Chrome already holding a session" -ForegroundColor Yellow
} else {
    $chrome = Find-Chrome
    if (-not $chrome) {
        Write-Host "WARN: Chrome not found -- open http://localhost:8501 in a browser yourself" -ForegroundColor Red
    } else {
        Write-Host "opening keep-alive Chrome on :8501 ..."
        # quote the profile path (it contains no space here, but stay safe)
        Start-Process -FilePath $chrome `
            -ArgumentList '--new-window', "--user-data-dir=`"$KAPROF`"", 'http://localhost:8501'
    }
}

# 3. price_poller -- headless capture of live prices into price_history.jsonl.
# Without this NOTHING is written to history; the dashboard itself does not log. This is
# the durable dataset the research pipeline (CLV, backtests) is built on, so it must run
# whenever the stack is up. -u = unbuffered, so a crash leaves its traceback in the log.
$poller = Get-CimInstance Win32_Process |
          Where-Object { $_.Name -match 'python' -and $_.CommandLine -like '*price_poller.py*' }
if ($poller) {
    Write-Host "price_poller already capturing" -ForegroundColor Yellow
} else {
    Write-Host "starting price_poller (captures live prices -> price_history.jsonl) ..."
    $EDGE = Join-Path $REPO "apps\edge_dashboard"
    Start-Process -FilePath $PY -ArgumentList '-u','price_poller.py' `
        -WorkingDirectory $EDGE -WindowStyle Hidden `
        -RedirectStandardOutput (Join-Path $LOGDIR "poller_out.log") `
        -RedirectStandardError  (Join-Path $LOGDIR "poller_err.log")
}

Write-Host ""
Write-Host "Open http://localhost:8501  (tabs: Live Odds | Edge | Meter)" -ForegroundColor Cyan
Write-Host "If a book shows a login window, log in by hand -- scraping resumes automatically."
Write-Host "Peach CDP Chrome (:9222) spawns on its own once the stack is running."
Write-Host "Prices are being captured to data/processed/price_history.jsonl (poller running)."
Start-Sleep -Seconds 2
