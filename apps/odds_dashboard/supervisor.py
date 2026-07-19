"""
supervisor.py — Scraper Watchdog Daemon
=========================================
Monitors the odds dashboard logs for staleness. If the scraper freezes, hangs,
or loses websocket connections during play, this supervisor auto-reboots
the entire stack via Stop/Start scripts.

Usage:
    python supervisor.py --interval 60 --max-stale 300
"""

import os
import sys
import time
import subprocess
from pathlib import Path

# Paths
DASHBOARD_DIR = Path(r"C:\Users\Kanav Chopra\cricket\apps\odds_dashboard")
LOG_FILE = DASHBOARD_DIR / "live_dashboard.log"
STOP_BAT = DASHBOARD_DIR / "Stop-Dashboard.bat"
START_BAT = DASHBOARD_DIR / "Start-Dashboard.bat"
PEACH_WARMUP = DASHBOARD_DIR / "login_peach.py"
VENV_PYTHON = DASHBOARD_DIR / ".venv" / "Scripts" / "python.exe"

def check_log_freshness() -> float:
    """Returns the number of seconds since the log was last written to."""
    if not LOG_FILE.exists():
        return 9999.0
    return time.time() - LOG_FILE.stat().st_mtime

def restart_stack():
    print("🚨 Log staleness detected! Initiating scraper self-healing restart cycle...")
    
    # 1. Stop all dashboards
    print("  Stopping dashboards...")
    subprocess.run([str(STOP_BAT)], shell=True, cwd=str(DASHBOARD_DIR))
    time.sleep(3)
    
    # 2. Run Peach warmup to bypass Cloudflare
    print("  Running Peach warmup script...")
    subprocess.run([str(VENV_PYTHON), str(PEACH_WARMUP)], cwd=str(DASHBOARD_DIR))
    time.sleep(2)
    
    # 3. Start dashboards again
    print("  Restarting dashboards...")
    subprocess.Popen([str(START_BAT)], shell=True, cwd=str(DASHBOARD_DIR))
    print("✅ Restart sequence completed. Monitoring resumed.")

def main():
    import argparse
    parser = argparse.ArgumentParser()
    parser.add_argument("--interval", type=int, default=60, help="Check interval in seconds")
    parser.add_argument("--max-stale", type=int, default=300, help="Max allowed log staleness in seconds")
    parser.add_argument("--dry-run", action="store_true", help="Print status and exit without acting")
    args = parser.parse_args()

    print(f"Watchdog Supervisor active (Interval: {args.interval}s, Max Stale: {args.max_stale}s)")
    print(f"Log monitored: {LOG_FILE}")
    
    if args.dry_run:
        freshness = check_log_freshness()
        print(f"[DRY RUN] Log freshness: {freshness:.1f} seconds stale.")
        if freshness > args.max_stale:
            print("[DRY RUN] Status: STALE (would trigger restart)")
        else:
            print("[DRY RUN] Status: FRESH")
        sys.exit(0)

    while True:
        try:
            freshness = check_log_freshness()
            print(f"[{time.strftime('%H:%M:%S')}] Log is {freshness:.1f}s stale.")
            
            if freshness > args.max_stale:
                restart_stack()
                # Sleep extra after restart to let logs begin writing again
                time.sleep(args.max_stale)
            
        except KeyboardInterrupt:
            print("\nSupervisor stopped by user.")
            sys.exit(0)
        except Exception as e:
            print(f"Error in supervisor loop: {e}")
            
        time.sleep(args.interval)

if __name__ == "__main__":
    main()
