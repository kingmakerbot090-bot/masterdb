"""
value_bets.py — record directional value bets (the sim's player-runs leans) and settle
them against the final scorecard at match end, for a win/loss %.

  record(...)         -> append a bet to data/processed/value_bets.jsonl (deduped)
  settle(scores)      -> fill actual runs, mark won/lost, print win% + P&L
  python value_bets.py settle scores.json   (scores.json = {"surname": runs, ...})

Settlement rule (matches the betting log): a LAY wins iff actual < line; equal = LOSS.
The complementary BACK wins iff actual >= line. Win% is directional accuracy; P&L uses the
recorded lay/back rate when present, else even money.
"""
from __future__ import annotations

import json
import sys
import time
from pathlib import Path

try:
    from cricketlib.paths import PROCESSED
except Exception:
    PROCESSED = Path(__file__).resolve().parents[2] / "data" / "processed"
LOG = PROCESSED / "value_bets.jsonl"


def _load() -> list[dict]:
    if not LOG.exists():
        return []
    return [json.loads(l) for l in LOG.read_text(encoding="utf-8").splitlines() if l.strip()]


def record(match, player, cric_name, side, line, sim_p, sim_med,
           market="player runs", book=None, rate=None) -> bool:
    """Append a directional bet. Deduped on (match, player, market, side, line)."""
    key = (match, player, market, side, round(float(line), 1))
    for b in _load():
        if (b["match"], b["player"], b["market"], b["side"], round(b["line"], 1)) == key:
            return False                        # already recorded
    rec = {"ts": time.time(), "match": match, "player": player, "cric_name": cric_name,
           "market": market, "side": side, "line": float(line),
           "sim_p_under": round(float(sim_p), 3), "sim_median": round(float(sim_med), 1),
           "book": book, "rate": rate, "actual": None, "result": None}
    LOG.parent.mkdir(parents=True, exist_ok=True)
    with LOG.open("a", encoding="utf-8") as f:
        f.write(json.dumps(rec, separators=(",", ":")) + "\n")
    return True


def _won(side: str, actual: float, line: float) -> bool:
    return actual < line if side == "LAY" else actual >= line   # lay: under; back: over/equal


def settle(scores: dict) -> dict:
    """scores: {surname_lower: final_runs}. Fills results, rewrites the log, prints summary."""
    bets = _load()
    settled = pending = won = 0
    pnl = 0.0
    for b in bets:
        if b.get("result") in ("won", "lost"):
            settled += 1; won += (b["result"] == "won"); continue
        sur = b["player"].split()[-1].lower()
        actual = scores.get(sur, scores.get(b["player"].lower()))
        if actual is None:
            pending += 1; continue
        b["actual"] = actual
        w = _won(b["side"], actual, b["line"])
        b["result"] = "won" if w else "lost"
        settled += 1; won += w
        dec = 1.0 + (b["rate"] / 100.0 if b.get("rate") else 1.0)   # even money if no rate
        pnl += (dec - 1) if w else -1                              # 1-unit stake
    LOG.write_text("\n".join(json.dumps(b, separators=(",", ":")) for b in bets) + "\n",
                   encoding="utf-8")
    n = won + (settled - won)
    print(f"\n=== VALUE-BET SETTLEMENT ({b['match'] if bets else ''}) ===")
    print(f"settled: {settled} | pending (no score): {pending}")
    if settled:
        print(f"WON {won}/{settled} = {won/settled*100:.1f}% win rate")
        print(f"P&L (1u stakes): {pnl:+.2f} units  ({pnl/settled*100:+.1f}% ROI)")
    print("\nper-bet:")
    for b in bets:
        if b.get("actual") is not None:
            print(f"  {b['player']:16} {b['side']:4} {b['line']:>5} | actual {b['actual']:>3} -> {b['result']}")
    return {"settled": settled, "won": won, "pending": pending, "pnl": pnl}


if __name__ == "__main__":
    if len(sys.argv) >= 3 and sys.argv[1] == "settle":
        scores = json.loads(Path(sys.argv[2]).read_text(encoding="utf-8"))
        settle({k.lower(): v for k, v in scores.items()})
    else:
        bets = _load()
        print(f"{len(bets)} value bets recorded in {LOG}")
        for b in bets:
            print(f"  {b['player']:16} {b['side']:4} {b['market']} {b['line']} "
                  f"(simP {b['sim_p_under']}) -> {b.get('result') or 'pending'}")
