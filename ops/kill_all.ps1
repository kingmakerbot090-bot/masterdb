# kill_all.ps1 -- one-click teardown of the cricket dashboard + scraper stack.
#
# Kills ONLY this project's processes:
#   - python running the merged dashboard / scraper stack (command line mentions the repo)
#   - Chrome for our keep-alive tab and Peach's CDP browser (:9222) -- matched by profile
#     dir or the debug port, so your NORMAL Chrome and other projects are untouched.
# Then clears the owner/stack locks so the next start_all comes up clean.
#
# Pure ASCII (Windows PowerShell 5.1 mis-parses UTF-8 without a BOM).

$ErrorActionPreference = "SilentlyContinue"
$REPO  = "C:\Users\HP\Downloads\cricketantigravity"
$STATE = Join-Path $REPO "state"

Write-Host "=== cricket dashboard: kill_all ===" -ForegroundColor Cyan

$py = Get-CimInstance Win32_Process |
      Where-Object { $_.Name -match 'python' -and $_.CommandLine -like '*cricketantigravity*' }
$cr = Get-CimInstance Win32_Process |
      Where-Object { $_.Name -eq 'chrome.exe' -and (
          $_.CommandLine -like '*keepalive_profile*' -or
          $_.CommandLine -like '*peach_profile*' -or
          $_.CommandLine -like '*remote-debugging-port=9222*') }

Write-Host ("stopping: python(repo)={0}  chrome(ours)={1}" -f `
    ($py | Measure-Object).Count, ($cr | Measure-Object).Count)

$py | ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }
$cr | ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }

Start-Sleep -Seconds 3
Remove-Item (Join-Path $STATE "scraper_owner.json") -ErrorAction SilentlyContinue
Remove-Item (Join-Path $STATE "stack.lock")        -ErrorAction SilentlyContinue

$p8501 = [bool](Get-NetTCPConnection -LocalPort 8501 -State Listen -ErrorAction SilentlyContinue)
$p9222 = [bool](Get-NetTCPConnection -LocalPort 9222 -State Listen -ErrorAction SilentlyContinue)
Write-Host ("done. 8501 up={0}  9222 up={1}  (both should be False)" -f $p8501, $p9222) -ForegroundColor Green
Start-Sleep -Seconds 2
