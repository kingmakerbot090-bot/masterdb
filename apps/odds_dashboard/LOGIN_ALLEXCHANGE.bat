@echo off
cd /d "C:\Users\Kanav Chopra\dash"
echo.
echo ============================================
echo   PeachExch - One-Time Login
echo ============================================
echo.
echo This runs ONCE. After this the dashboard
echo stays logged in automatically forever.
echo.
echo Close ALL Chrome windows first, then press any key...
pause >nul
echo.
echo Logging in to peachexch.com...
.\.venv\Scripts\python.exe save_session.py allexchange
echo.
echo Done! Start the dashboard normally now.
pause
