"""
refresh.py — re-download Cricsheet league data and rebuild the stats cache.

Run daily (scheduled task) so player form / matchups stay current. Self-contained:
uses urllib + zipfile, no curl dependency.

    python refresh.py
"""
from __future__ import annotations

import io
import sys
import time
import urllib.request
import zipfile
from datetime import datetime

import cricsheet_stats as cs

BASE = "https://cricsheet.org/downloads/{}_json.zip"


def refresh() -> None:
    t0 = time.time()
    print(f"[{datetime.now():%Y-%m-%d %H:%M}] refresh start")
    for lg in cs.LEAGUES:
        try:
            raw = urllib.request.urlopen(BASE.format(lg), timeout=180).read()
            z = zipfile.ZipFile(io.BytesIO(raw))
            out = cs.DATA / lg
            out.mkdir(parents=True, exist_ok=True)
            z.extractall(out)
            print(f"  {lg}: {len(z.namelist())} files")
        except Exception as exc:
            print(f"  {lg}: FAILED — {exc}")
    c = cs.build_cache()
    print(f"  cache: {c['meta']['matches_in_window']} matches in 12mo window")
    print(f"[done in {time.time()-t0:.0f}s]")


if __name__ == "__main__":
    try:
        refresh()
    except Exception as exc:
        print("refresh error:", exc)
        sys.exit(1)
