"""
price_logger.py — append live exchange prices to a durable history so we can, in
time, measure REAL EV instead of win-rate-vs-assumed-vig.

The opening-line log (playertoday) has lines + outcomes but NO strike price, so every
edge estimate today rests on an assumed ~52.5% break-even. Six months of priced lines
fixes that. This logs every real (non-sample) snapshot the 8530 app renders.

Output: data/processed/price_history.jsonl (append-only, one JSON object per line).
Persisted under data/processed (not gitignored live/) because it is slowly-accumulating
proprietary data we never want to lose. De-duplicated: a (match, market, site) row is
written only when its line or price actually changes, so movements are captured without
spamming every rerun. First sighting of a line is flagged opening=True.

Safe by construction: every failure is swallowed — logging must never break the app.
"""
from __future__ import annotations

import json
import time
from pathlib import Path

try:
    from cricketlib.paths import PROCESSED
    _OUT = PROCESSED / "price_history.jsonl"
except Exception:                       # pragma: no cover - never break the app
    _OUT = Path(__file__).parent / "price_history.jsonl"

# (match, market, site) -> last (yes, no, yes_rate, no_rate); persists across reruns
_last: dict[tuple, tuple] = {}


def _rows(snap):
    """Yield loggable dicts from a live Snapshot (session + premium cells)."""
    for r in getattr(snap, "rows", []) or []:
        for site, c in (r.cells or {}).items():
            is_prem = site.endswith("(Prem)")
            rec = {
                "market": r.market, "section": r.section, "site": site,
                "yes": c.yes, "no": c.no,
                "kind": "prem" if is_prem else "session",
            }
            if not is_prem:
                rec["yes_rate"] = c.yes_rate
                rec["no_rate"] = c.no_rate
            # Liquidity / max-stake (optional). Only logged when the book exposed a size
            # for this cell, so history stays lean for the majority of size-less rows.
            _sz = getattr(c, "size", None)
            if _sz is not None:
                rec["size"] = _sz
            yield rec


def log_snapshot(snap) -> int:
    """Append changed priced rows for a real snapshot. Returns rows written."""
    try:
        if snap is None or getattr(snap, "is_sample", True):
            return 0
        match = getattr(snap, "match", "") or ""
        fmt = getattr(snap, "fmt", "") or ""
        ts = time.time()
        out_lines = []
        for rec in _rows(snap):
            if rec["yes"] is None and rec["no"] is None:
                continue
            key = (match, rec["market"], rec["site"])
            sig = (rec["yes"], rec["no"], rec.get("yes_rate"), rec.get("no_rate"))
            prev = _last.get(key)
            if prev == sig:
                continue                       # unchanged -> skip
            rec["opening"] = key not in _last   # first time we've seen this line
            _last[key] = sig
            rec["ts"] = ts
            rec["match"] = match
            rec["fmt"] = fmt
            out_lines.append(json.dumps(rec, separators=(",", ":")))
        if out_lines:
            _OUT.parent.mkdir(parents=True, exist_ok=True)
            with _OUT.open("a", encoding="utf-8") as f:
                f.write("\n".join(out_lines) + "\n")
        return len(out_lines)
    except Exception:
        return 0
