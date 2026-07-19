@echo off
title Cricket Odds Dashboard - launcher
set PYTHONUTF8=1
echo ============================================
echo   Starting Cricket Odds Dashboards...
echo ============================================
echo.

REM --- dash (main dashboard) on port 8501 ---
start "dash 8501" /MIN /D "C:\Users\Kanav Chopra\dash" ".venv\Scripts\python.exe" -m streamlit run live_dashboard.py --server.headless true --server.port 8501

REM --- newdash (arbs + predictions) on port 8530 ---
start "newdash 8530" /MIN /D "C:\Users\Kanav Chopra\newdash" "C:\Users\Kanav Chopra\dash\.venv\Scripts\python.exe" -m streamlit run app.py --server.headless true --server.port 8530

echo Servers launching in two minimized windows.
echo Waiting for them to come up...
timeout /t 10 /nobreak >nul

start "" http://localhost:8501
start "" http://localhost:8530

echo.
echo Done. Two browser tabs should open:
echo   - http://localhost:8501  (main dashboard)
echo   - http://localhost:8530  (arbs + predictions)
echo.
echo To STOP: run Stop-Dashboard, or just close the two
echo minimized "dash 8501" / "newdash 8530" windows.
timeout /t 4 /nobreak >nul
