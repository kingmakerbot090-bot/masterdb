"""
arb_logger.py — append every +EV arb/middle opportunity to a durable history, AND dump
the full market state (every book's odds) at the moment of each opportunity so it can be
independently verified later.

- arb_history.jsonl : one line per opportunity sighting (deduped on legs+odds).
- arb_dumps/<ts>.json : the exact snapshot (all rows/premiums/sessions across books) the
  arb was computed from, referenced by each arb record's "dump" field.

Only edge > 0 (truly profitable) is recorded. Never raises — must not break the poller.
"""
from __future__ import annotations

import json
import time
from pathlib import Path

from hedge_engine import find_arbs_aligned, match_started

try:
    from cricketlib.paths import PROCESSED
except Exception:                              # pragma: no cover
    PROCESSED = Path(__file__).resolve().parents[3] / "data" / "processed"
_OUT = PROCESSED / "arb_history.jsonl"
_CASHABLE = PROCESSED / "arb_cashable.jsonl"
_DUMPS = PROCESSED / "arb_dumps"

_last: dict[tuple, tuple] = {}
# lifecycle tracking for "cashable" (persisted long enough to punch both legs)
_active: dict[tuple, dict] = {}
BANKROLL = 10000.0
CASHABLE_SECS = 12.0          # an arb must stay +EV this long to be realistically placeable


def _finalize(key: tuple, a: dict) -> None:
    """An arb disappeared — if it lasted >= CASHABLE_SECS, record it as cashable."""
    dur = a["last"] - a["first"]
    if dur < CASHABLE_SECS:
        return
    h = a["h"]; ss = h.stake_split(BANKROLL)
    rec = {
        "first_ts": a["first"], "last_ts": a["last"], "duration_s": round(dur, 1),
        "sightings": a["n"], "match": a["match"], "event": h.event, "kind": h.kind,
        "best_edge_pct": round(a["best"], 2), "min_edge_pct": round(a["min"], 2),
        "prem": {"book": h.premium.book, "side": h.premium.side,
                 "line": h.premium.line, "decimal": h.premium.decimal},
        "sess": {"book": h.session.book, "side": h.session.side,
                 "line": h.session.line, "rate": h.session.rate,
                 "decimal": round(h.session.decimal, 3)},
        "stake10k": {"prem": ss["premium_stake"], "sess": ss["session_stake"],
                     "profit": ss["profit"], "profit_pct": ss["profit_pct"]},
    }
    _CASHABLE.parent.mkdir(parents=True, exist_ok=True)
    with _CASHABLE.open("a", encoding="utf-8") as f:
        f.write(json.dumps(rec, separators=(",", ":")) + "\n")


def _dump_markets(snap, stamp: str) -> str:
    """Serialize the full market state at opportunity time -> arb_dumps/<stamp>.json."""
    rows = []
    for r in getattr(snap, "rows", []) or []:
        cells = {}
        for site, c in (r.cells or {}).items():
            cells[site] = {"yes": c.yes, "no": c.no,
                           "yes_rate": getattr(c, "yes_rate", None),
                           "no_rate": getattr(c, "no_rate", None)}
        rows.append({"market": r.market, "section": r.section, "cells": cells})
    dump = {
        "ts": time.time(), "match": getattr(snap, "match", ""),
        "score": getattr(snap, "score", ""),
        "rows": rows,
        "premiums": [{"event": p.event, "line": p.line, "side": p.side,
                      "decimal": p.decimal, "book": p.book} for p in snap.premiums],
        "sessions": [{"event": s.event, "line": s.line, "side": s.side,
                      "rate": s.rate, "book": s.book} for s in snap.sessions],
    }
    _DUMPS.mkdir(parents=True, exist_ok=True)
    path = _DUMPS / f"{stamp}.json"
    path.write_text(json.dumps(dump, separators=(",", ":")), encoding="utf-8")
    return f"arb_dumps/{stamp}.json"


def _rec(h, match, ts):
    ss = h.stake_split(BANKROLL)
    return {
        "ts": ts, "match": match, "event": h.event, "kind": h.kind,
        "edge_pct": round(h.edge_pct, 2),
        "prem": {"book": h.premium.book, "side": h.premium.side,
                 "line": h.premium.line, "decimal": h.premium.decimal},
        "sess": {"book": h.session.book, "side": h.session.side,
                 "line": h.session.line, "rate": h.session.rate,
                 "decimal": round(h.session.decimal, 3)},
        "stake10k": {"prem": ss["premium_stake"], "sess": ss["session_stake"],
                     "profit": ss["profit"], "profit_pct": ss["profit_pct"]},
    }


def log_arbs(snap) -> int:
    """Log new/changed +EV arbs (+ market dump); track persistence -> arb_cashable.jsonl."""
    try:
        if snap is None or getattr(snap, "is_sample", True):
            return 0
        if not match_started(getattr(snap, "score", ""), getattr(snap, "overs", "")):
            # pre-match / innings break: clear stale state so nothing carries into live play
            _last.clear()
            _active.clear()
            return 0
        arbs = find_arbs_aligned(snap.premiums, snap.sessions, min_edge_pct=0.0)
        match = getattr(snap, "match", "") or ""
        ts = time.time()

        cur = {}
        for h in arbs:
            if h.edge_pct <= 0:
                continue
            key = (match, h.event, h.kind, h.premium.side, round(h.premium.line, 1),
                   h.session.book, h.session.side, round(h.session.line, 1))
            cur[key] = h

        # ── history: append new/changed sightings + one market dump for the cycle ──
        recs = []
        for key, h in cur.items():
            sig = (round(h.premium.decimal, 3), round(h.session.decimal, 3), round(h.edge_pct, 2))
            if _last.get(key) == sig:
                continue
            _last[key] = sig
            recs.append(_rec(h, match, ts))
        if recs:
            stamp = f"{int(ts)}_{int((ts % 1) * 1000):03d}"
            try:
                dump_ref = _dump_markets(snap, stamp)
            except Exception:
                dump_ref = None
            _OUT.parent.mkdir(parents=True, exist_ok=True)
            with _OUT.open("a", encoding="utf-8") as f:
                for rec in recs:
                    rec["dump"] = dump_ref
                    f.write(json.dumps(rec, separators=(",", ":")) + "\n")

        # ── lifecycle: update active arbs, finalize the ones that just disappeared ──
        for key, h in cur.items():
            a = _active.get(key)
            if a is None:
                _active[key] = {"first": ts, "last": ts, "best": h.edge_pct,
                                "min": h.edge_pct, "n": 1, "h": h, "match": match}
            else:
                a["last"] = ts; a["n"] += 1; a["h"] = h
                a["best"] = max(a["best"], h.edge_pct); a["min"] = min(a["min"], h.edge_pct)
        for key in [k for k in _active if k not in cur]:
            _finalize(key, _active.pop(key))

        return len(recs)
    except Exception:
        return 0
