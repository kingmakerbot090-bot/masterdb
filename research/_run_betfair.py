"""One-off runner: build odds.parquet from the Betfair tar at its real location.

The tar lives at C:\\masterdb\\BT\\data\\ (not the repo default), so we pass the
path explicitly rather than copy 525 MB. Everything else is betfair.main().
"""
from pathlib import Path

from ingest import betfair

TAR = Path(r"C:\masterdb\BT\data\data5yearbasic.tar")

if __name__ == "__main__":
    betfair.main(tar_path=TAR)
