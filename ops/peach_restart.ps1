# peach_restart.ps1 -- the ONLY safe way to restart the stack when Peach is involved.
#
# WHY THIS EXISTS. On 2026-07-10 Peach was down for ~40 minutes across two distinct faults, and
# the manual "just restart it" reflex caused both:
#
#   1. WEDGED. Killing Streamlit while it held the CDP connection to Peach's Chrome left that
#      connection half-open. The next process reconnected to the same wedged Chrome and its first
#      `await ctx.new_page()` never returned. A HANG IS NOT A FAILURE: no exception was raised, so
#      the retry, the WAF backoff and the 3-strike browser restart were all unreachable. Status sat
#      at "opening tab..." for hours while every other book scraped once a second.
#      -> Fix: kill Peach's CHROME first, THEN Streamlit. Chrome dies, the pending CDP call raises,
#         and the normal recovery path runs. (Timeouts now bound this too, but order still matters:
#         a clean shutdown beats a 30s stall.)
#
#   2. WAF COOLDOWN. Each restart re-navigated to Peach immediately, and every one of those requests
#      refreshed Cloudflare's rate rule. The block follows the IP, not the origin -- peachexch.com
#      and its white label allpanelexch9.co 403'd together. Restarting to "fix" a WAF block is what
#      sustains it.
#      -> Fix: the cooldown is now persisted (state/peach_waf_cooldown.json) and survives restarts.
#         This script REFUSES to run while it is active, unless you pass -Force.
#
# Usage:
#   powershell -ExecutionPolicy Bypass -File ops\peach_restart.ps1
#   ... -Force        restart even during a WAF cooldown (you almost never want this)
#   ... -Status       print Peach health and exit, change nothing
#
# Pure ASCII on purpose -- Windows PowerShell 5.1 mis-parses UTF-8 files without a BOM.

param(
    [switch]$Force,
    [switch]$Status
)

$ErrorActionPreference = "SilentlyContinue"

$REPO     = Split-Path -Parent $PSScriptRoot
$ODDS     = Join-Path $REPO "apps\odds_dashboard"
$COOLDOWN = Join-Path $REPO "state\peach_waf_cooldown.json"
$FEED     = Join-Path $REPO "data\live\live_odds.json"
$DLOG     = Join-Path $ODDS "live_dashboard.log"

function Log($m) { "$(Get-Date -Format 'HH:mm:ss')  $m" }

# Match on the PROCESS NAME as well as the command line. Filtering on the command line alone
# matches the shell running this very query -- that predicate killed my own shell twice, and is
# the same defect that made the watchdog report a dead poller as alive.
function Get-Procs([string]$exe, [string]$needle) {
    return @(Get-CimInstance Win32_Process |
        Where-Object { $_.Name -eq $exe -and $_.CommandLine -like "*$needle*" })
}

function Current-Origin {
    # Whatever config.py points PEACH_BASE_URL at right now.
    $cfg = Join-Path $REPO "apps\odds_dashboard\config.py"
    $m = Select-String -Path $cfg -Pattern '^\s*PEACH_BASE_URL\s*=\s*"([^"]+)"' | Select-Object -First 1
    if ($m) { return $m.Matches[0].Groups[1].Value }
    return ""
}

function Cooldown-Remaining {
    # The WAF block is PER-ORIGIN, not per-IP (measured 2026-07-10: allpanelexch9.co 403 while
    # peachexch.com returned 200, same browser, seconds apart). A cooldown recorded against a
    # DIFFERENT origin says nothing about the one we are now pointed at, and honouring it would
    # refuse to restart a perfectly healthy site.
    if (-not (Test-Path $COOLDOWN)) { return 0 }
    try {
        $j = Get-Content $COOLDOWN -Raw | ConvertFrom-Json
        $origin = Current-Origin
        if ($j.origin -and $origin -and $j.origin -ne $origin) { return 0 }
        $epoch = [int][double]::Parse(((Get-Date).ToUniversalTime() - (Get-Date "1970-01-01")).TotalSeconds)
        $left = [int]($j.until - $epoch)
        if ($left -lt 0) { return 0 }
        return $left
    } catch { return 0 }
}

function Peach-BookAge {
    if (-not (Test-Path $FEED)) { return $null }
    $fileAge = ((Get-Date) - (Get-Item $FEED).LastWriteTime).TotalSeconds
    try { $j = Get-Content $FEED -Raw | ConvertFrom-Json } catch { return $null }
    if ($null -eq $j.book_age -or $null -eq $j.book_age.Peach) { return $null }
    # book_age is stamped WHEN THE FILE IS WRITTEN. A frozen file reports frozen (small) ages.
    # Add the file's own age or a dead writer looks perfectly healthy.
    return [math]::Round([double]$j.book_age.Peach + $fileAge, 1)
}

# ---- status ----------------------------------------------------------------
$cool = Cooldown-Remaining
$age  = Peach-BookAge
Log "Peach book_age : $(if ($null -eq $age) { 'absent (never extracted this match)' } else { "$age s" })"
Log "WAF cooldown   : $(if ($cool -gt 0) { "$cool s REMAINING" } else { 'clear' })"
Log "last Peach log : $((Select-String -Path $DLOG -Pattern '\[Peach\]' | Select-Object -Last 1).Line -replace '^.{0,26}', '')"

if ($Status) { exit 0 }

if ($cool -gt 0 -and -not $Force) {
    Log ""
    Log "REFUSING TO RESTART: Peach is in a WAF cooldown with $cool s left."
    Log "A restart re-navigates immediately and REFRESHES Cloudflare's rate rule -- it is what"
    Log "turns a 10-minute block into an hour. The scraper already retries by itself when the"
    Log "cooldown expires. Do nothing, and check back with:  ops\peach_restart.ps1 -Status"
    Log "Override only if you know the cooldown is bogus:    ops\peach_restart.ps1 -Force"
    exit 2
}

# ---- restart, in the ONLY safe order ---------------------------------------
Log "1/4 stopping Peach's Chrome FIRST (so no half-dead CDP connection is left behind)"
foreach ($p in (Get-Procs 'chrome.exe' 'peach_profile')) { Stop-Process -Id $p.ProcessId -Force }
Start-Sleep -Seconds 3

Log "2/4 stopping odds_dashboard"
foreach ($p in (Get-Procs 'python.exe' 'streamlit')) {
    if ($p.CommandLine -like '*live_dashboard*') { Stop-Process -Id $p.ProcessId -Force }
}
Start-Sleep -Seconds 4

Log "3/4 stopping the keep-alive Chrome (stack.ps1 reopens it; a tab pointed at a dead server"
Log "    holds no Streamlit session, so the scraper thread never starts)"
foreach ($p in (Get-Procs 'chrome.exe' 'keepalive_profile')) { Stop-Process -Id $p.ProcessId -Force }
Start-Sleep -Seconds 2

Log "4/4 handing over to stack.ps1 (it starts only what is down)"
& (Join-Path $PSScriptRoot "stack.ps1")

Log ""
Log "Peach re-navigates within ~60-90s (Cloudflare clearance + login + SPA nav)."
Log "Watch it, do NOT restart again:"
Log "    Get-Content '$DLOG' -Wait -Tail 5 | Select-String '\[Peach\]'"
Log "Health at a glance:  ops\peach_restart.ps1 -Status"
