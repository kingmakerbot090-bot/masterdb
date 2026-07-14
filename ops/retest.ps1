# retest.ps1 -- periodic "learn over time" job for Task Scheduler.
# Rebuilds the training table, reruns the walk-forward gate, and appends one row to
# data/processed/metrics_history.csv. Schedule it nightly (or weekly). Idempotent.

$ErrorActionPreference = "SilentlyContinue"
$REPO   = "C:\Users\Kanav Chopra\cricketantigravity"
$BT     = Join-Path $REPO "apps\edge_dashboard\backtest"
$SYS_PY = "C:\Python314\python.exe"
$LOGDIR = Join-Path $REPO "ops\logs"
New-Item -ItemType Directory -Force -Path $LOGDIR | Out-Null
$stamp = Get-Date -Format "yyyyMMdd_HHmm"

& $SYS_PY (Join-Path $BT "retest.py") *> (Join-Path $LOGDIR "retest_$stamp.log")
"$(Get-Date -Format 'yyyy-MM-dd HH:mm:ss')  retest done -> metrics_history.csv" |
    Add-Content -Path (Join-Path $LOGDIR "retest.log")

# keep only the last 30 dated retest logs
Get-ChildItem (Join-Path $LOGDIR "retest_*.log") | Sort-Object LastWriteTime -Descending |
    Select-Object -Skip 30 | Remove-Item -Force
