@echo off
cd /d "%~dp0"

echo Stopping any existing dashboard instances...
for /f "tokens=2" %%i in ('tasklist /FI "IMAGENAME eq python.exe" /FO TABLE /NH 2^>nul') do (
    wmic process where "ProcessId=%%i" get CommandLine 2>nul | findstr /i "live_dashboard" >nul && taskkill /F /PID %%i >nul 2>&1
)
timeout /t 1 /nobreak >nul

echo Starting Dashboard...
start "Dashboard" /B .venv\Scripts\streamlit.exe run live_dashboard.py --server.port 8501 --server.headless true

timeout /t 6 /nobreak >nul

echo.
echo Dashboard ready: http://localhost:8501
echo.
start http://localhost:8501
