"""
live_learn.py — diagnostic over the live-capture logs. TESTS the arb/shadow/value system
and surfaces concrete improvement targets. READ-ONLY on the capture logs (never mutates
arb_history / shadow / price data); only writes its own snapshot + learning journal.

    python live_learn.py                 # full diagnostic to stdout + append to journal
    python live_learn.py --since 1800    # restrict arb sightings to the last N seconds
    python live_learn.py --json          # machine-readable snapshot only (for the monitor loop)

The questions it answers (the whole point of "testing the existing system"):
  1. Are detected arbs *catchable*?          -> shadow survival at 0.5/1/2/3s + cashable dwell
  2. Are they *real* or quote artifacts?      -> line-mismatch %, edge outliers, book-pair skew
  3. Where is the edge concentrated?          -> by market-type and book-pair
  4. Does the directional model beat market?  -> value-bet settled win% / ROI
Each run appends one journal line so improvement over time is visible.
"""
from __future__ import annotations

import argparse
import json
import statistics as st
import time
from pathlib import Path

try:
    from cricketlib.paths import PROCESSED, LIVE
except Exception:                                  # pragma: no cover
    _root = Path(__file__).resolve().parents[3]
    PROCESSED = _root / "data" / "processed"
    LIVE = _root / "data" / "live"

_JOURNAL  = PROCESSED / "report" / "live_learning.md"
_SNAPSHOT = PROCESSED / "report" / "live_learn_snapshot.json"


def _load(p: Path) -> list[dict]:
    if not p.exists():
        return []
    out = []
    for line in p.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            out.append(json.loads(line))
        except Exception:
            pass
    return out


def _num(xs):
    xs = [x for x in xs if x is not None]
    if not xs:
        return {"n": 0}
    return {"n": len(xs), "min": round(min(xs), 2), "med": round(st.median(xs), 2),
            "mean": round(sum(xs) / len(xs), 2), "max": round(max(xs), 2)}


def _mkt_type(event: str) -> str:
    """Bucket an opportunity's market by structure — the axis edge/risk varies most along."""
    e = (event or "").lower()
    if "run" in e and not e[:1].isdigit():
        return "player_runs"          # e.g. "curran 96.5 run"
    if "over" in e:
        return "over_session"         # e.g. "10 over"
    if "wicket" in e or "wkt" in e:
        return "wickets"
    return "other"


def _top(counter: dict, k=6):
    return sorted(counter.items(), key=lambda kv: -kv[1])[:k]


def analyze(since_s: float | None = None) -> dict:
    now = time.time()
    hist = _load(PROCESSED / "arb_history.jsonl")
    cash = _load(PROCESSED / "arb_cashable.jsonl")
    # Only v2 shadow orders: v1 rows re-logged a CONTINUOUSLY-present arb every ~3.35s, so any
    # survival rate computed over them is an average across correlated repeats of the same few
    # arbs (281 rows -> 48 distinct), not across independent opportunities. Abandoned orders were
    # never checked at every horizon, so they'd bias the curve too.
    shadow = [o for o in _load(PROCESSED / "shadow" / "shadow_orders.jsonl")
              if o.get("v", 1) >= 2 and not o.get("abandoned")]
    vb = _load(PROCESSED / "value_bets.jsonl")
    stats_p = PROCESSED / "shadow" / "shadow_stats.json"
    sstats = json.loads(stats_p.read_text(encoding="utf-8")) if stats_p.exists() else {}

    win = [r for r in hist if since_s is None or (now - r["ts"]) <= since_s]

    # ── feed freshness ───────────────────────────────────────────────────────
    live_p = LIVE / "live_odds.json"
    ph_p = PROCESSED / "price_history.jsonl"
    active = "?"
    if live_p.exists():
        try:
            active = json.loads(live_p.read_text(encoding="utf-8")).get("active", "?")
        except Exception:
            pass
    fresh = {
        "active_match": active,
        "live_age_s": round(now - live_p.stat().st_mtime, 1) if live_p.exists() else None,
        "price_age_s": round(now - ph_p.stat().st_mtime, 1) if ph_p.exists() else None,
    }

    # ── arb sightings ────────────────────────────────────────────────────────
    # NOTE: prem lines are X.5, session lines are integers, so a ~0.5 line offset is the
    # CORRECT structural alignment (over 96.5 tiles perfectly against no-97, no gap). We
    # therefore measure the *offset* and flag only genuinely anomalous ones, plus edges
    # that are too-good-to-be-true (likely stale-quote artifacts) for dump verification.
    by_pair, by_type, offsets, anomalies, outliers = {}, {}, [], 0, []
    HIGH_EDGE = 8.0                       # arbs above this are prime stale-quote suspects
    for r in win:
        pair = f'{r["prem"]["book"]} x {r["sess"]["book"]}'
        by_pair[pair] = by_pair.get(pair, 0) + 1
        by_type[_mkt_type(r["event"])] = by_type.get(_mkt_type(r["event"]), 0) + 1
        off = abs(r["sess"]["line"] - r["prem"]["line"])
        offsets.append(round(off, 1))
        # a real arb tiles with offset ~0.5; middles overlap with a larger gap. An offset
        # under 0.5 or a non-half-integer is structurally suspect (possible loss region).
        if r["kind"] == "arb" and (off < 0.4 or off > 1.1):
            anomalies += 1
        if r["edge_pct"] >= HIGH_EDGE:
            outliers.append({"ts": round(r["ts"], 1), "edge": r["edge_pct"], "kind": r["kind"],
                             "event": r["event"], "pair": pair, "dump": r.get("dump")})
    arb = {
        "sightings": len(win),
        "kinds": {k: sum(1 for r in win if r["kind"] == k) for k in ("arb", "middle")},
        "edge_pct": _num([r["edge_pct"] for r in win]),
        "line_offset": _num(offsets),
        "offset_anomalies": anomalies,          # arbs whose legs may NOT tile (real risk)
        "edge_outliers": outliers[:10],         # too-good-to-be-true -> verify vs dump
        "by_book_pair": _top(by_pair),
        "by_market_type": _top(by_type),
        "matches": sorted({r["match"] for r in win if r.get("match")}),
    }

    # ── cashable (dwell >= 12s) ──────────────────────────────────────────────
    cpairs = {}
    for r in cash:
        pair = f'{r["prem"]["book"]} x {r["sess"]["book"]}'
        cpairs[pair] = cpairs.get(pair, 0) + 1
    cashable = {
        "n": len(cash),
        "dwell_s": _num([r["duration_s"] for r in cash]),
        "best_edge_pct": _num([r["best_edge_pct"] for r in cash]),
        "profit10k_total": round(sum(r["stake10k"]["profit"] for r in cash), 0),
        "by_book_pair": _top(cpairs),
    }

    # ── shadow survival (catchability) ───────────────────────────────────────
    horizons = ["0.5", "1.0", "2.0", "3.0"]
    surv = {}
    for h in horizons:
        checked = [o for o in shadow if h in o.get("surv", {})]
        alive = [o for o in checked if o["surv"].get(h) is not None]
        surv[h] = {"checked": len(checked),
                   "survived": len(alive),
                   "pct": round(len(alive) / len(checked) * 100, 1) if checked else None}
    dd = [o for o in shadow if o["surv"].get("1.0") is not None]
    shadow_d = {
        "orders": len(shadow),
        "detected_edge": _num([o["detected_edge"] for o in shadow]),
        "survival": surv,
        "edge_decay_to_1s": (
            {"detected_mean": round(sum(o["detected_edge"] for o in dd) / len(dd), 2),
             "at_1s_mean": round(sum(o["surv"]["1.0"] for o in dd) / len(dd), 2)}
            if dd else None),
        "stats_file": sstats.get("survival_pos") if sstats else None,
    }

    # ── value bets (does the model beat the market?) ─────────────────────────
    settled = [b for b in vb if b.get("result") in ("won", "lost")]
    won = sum(1 for b in settled if b["result"] == "won")
    value = {
        "recorded": len(vb),
        "settled": len(settled),
        "won": won,
        "win_pct": round(won / len(settled) * 100, 1) if settled else None,
        "pending": len(vb) - len(settled),
    }

    return {"ts": now, "window_s": since_s, "freshness": fresh,
            "arb": arb, "cashable": cashable, "shadow": shadow_d, "value": value}


def _fmt(d: dict) -> str:
    f, a, c, s, v = d["freshness"], d["arb"], d["cashable"], d["shadow"], d["value"]
    L = []
    L.append(f"LIVE-LEARN  {time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(d['ts']))}"
             + (f"  (window {int(d['window_s'])}s)" if d["window_s"] else ""))
    L.append(f"  feed: active={f['active_match']!r}  live_age={f['live_age_s']}s  "
             f"price_age={f['price_age_s']}s")
    L.append(f"  ARBS: {a['sightings']} sightings  arb/mid={a['kinds']['arb']}/{a['kinds']['middle']}  "
             f"edge {a['edge_pct']}")
    L.append(f"        line-offset {a['line_offset']}  offset-anomalies={a['offset_anomalies']}  "
             f"edge-outliers(>=8%)={len(a['edge_outliers'])}  types={a['by_market_type']}")
    L.append(f"        top book-pairs={a['by_book_pair']}")
    for o in a["edge_outliers"]:
        L.append(f"          ! {o['edge']:+.2f}% {o['kind']:6} {o['event']!r} [{o['pair']}] dump={o['dump']}")
    L.append(f"  CASHABLE(>=12s): {c['n']}  dwell {c['dwell_s']}  "
             f"best_edge {c['best_edge_pct']}  profit/10k=+{c['profit10k_total']:.0f}")
    L.append(f"  SHADOW: {s['orders']} orders  survival "
             + " ".join(f"{h}s:{s['survival'][h]['pct']}%({s['survival'][h]['checked']})"
                        for h in ("0.5", "1.0", "2.0", "3.0"))
             + (f"  decay {s['edge_decay_to_1s']}" if s["edge_decay_to_1s"] else ""))
    L.append(f"  VALUE: {v['recorded']} rec / {v['settled']} settled  "
             f"win%={v['win_pct']}  pending={v['pending']}")
    return "\n".join(L)


def main() -> None:
    ap = argparse.ArgumentParser(description="Diagnostic over live-capture logs.")
    ap.add_argument("--since", type=float, default=None, help="restrict arb sightings to last N seconds")
    ap.add_argument("--json", action="store_true", help="print JSON snapshot only")
    args = ap.parse_args()
    d = analyze(args.since)
    _SNAPSHOT.parent.mkdir(parents=True, exist_ok=True)
    _SNAPSHOT.write_text(json.dumps(d, separators=(",", ":")), encoding="utf-8")
    if args.json:
        print(json.dumps(d, indent=2))
        return
    txt = _fmt(d)
    print(txt)
    with _JOURNAL.open("a", encoding="utf-8") as fh:
        fh.write(txt + "\n\n")


if __name__ == "__main__":
    main()
