@echo off
title Cricket Odds Dashboard - stop
echo Stopping dashboards (8501, 8530, 8520)...
powershell -NoProfile -Command "foreach($p in 8501,8530,8520){$c=Get-NetTCPConnection -LocalPort $p -State Listen -ErrorAction SilentlyContinue | Select-Object -First 1; if($c){Stop-Process -Id $c.OwningProcess -Force -ErrorAction SilentlyContinue; Write-Host ('  stopped ' + $p)} else {Write-Host ('  ' + $p + ' not running')}}"
echo.
echo Done. (Peach Chrome on 9222 is left running to keep its Cloudflare warm-up.)
timeout /t 3 /nobreak >nul
