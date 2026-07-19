"""Shadow the cross-book session scanner against the LIVE feed — measure, place nothing.

The one question shadow must answer before we risk money: do these cross-book session edges PERSIST
long enough to place both legs? Placing the slow leg (Sky fancy) first and confirming takes ~5-8s;
Peach is instant after. So an edge that lives <5s is not capturable no matter how large. This logs
each candidate's LIFETIME (first_seen -> last continuous sample above the floor) so we can see the
distribution of edge x persistence, not just that edges exist.

Run: python -m execbot.xbook_shadow [--minutes N] [--interval S] [--floor PCT]
Log: state/xbook_shadow.jsonl  (one record per candidate episode when it ENDS, plus a final summary)
"""
from __future__ import annotations

import argparse
import json
import time
from pathlib import Path

import live_bridge
from hedge_engine import match_started

from .xbook_scan import scan, candidate_key, as_dict

try:
    from cricketlib.paths import STATE
except Exception:                                  # pragma: no cover
    STATE = Path(__file__).resolve().parents[4] / "state"

_LOG = STATE / "xbook_shadow.jsonl"


def _log(rec: dict):
    with _LOG.open("a", encoding="utf-8") as f:
        f.write(json.dumps(rec, separators=(",", ":")) + "\n")


def main():
    ap = argparse.ArgumentParser(description="Shadow-measure cross-book session arbs (no placement).")
    ap.add_argument("--minutes", type=float, default=10)
    ap.add_argument("--interval", type=float, default=3)
    ap.add_argument("--floor", type=float, default=0.5, help="min edge%% to count as a candidate")
    args = ap.parse_args()
    STATE.mkdir(parents=True, exist_ok=True)

    deadline = time.time() + args.minutes * 60 if args.minutes else None
    # key -> episode {first, last, samples, max_edge, best}  (an "episode" = a continuous run above floor)
    live: dict = {}
    episodes: list = []            # closed episodes (for the summary)
    n_samples = 0
    print(f"[xbook-shadow] measuring (floor={args.floor}%, interval={args.interval}s, "
          f"max={args.minutes}m). NOTHING placed.", flush=True)

    while True:
        now = time.time()
        snap = live_bridge.get_snapshot()
        started = snap and match_started(getattr(snap, "score", ""), getattr(snap, "overs", ""))
        cands = scan(snap.sessions, min_edge_pct=args.floor) if started else []
        n_samples += 1
        seen = set()
        for c in cands:
            k = candidate_key(c)
            seen.add(k)
            ep = live.get(k)
            if ep is None:
                live[k] = {"key": k, "first": now, "last": now, "samples": 1,
                           "max_edge": c.edge_pct, "best": as_dict(c)}
                print(f"  [{time.strftime('%H:%M:%S')}] OPEN  {c.edge_pct:+.2f}%  {c.market}  "
                      f"NO@{c.no_book}({c.no_dec}) YES@{c.yes_book}({c.yes_dec}) gap={c.line_gap}",
                      flush=True)
            else:
                ep["last"] = now
                ep["samples"] += 1
                if c.edge_pct > ep["max_edge"]:
                    ep["max_edge"] = c.edge_pct
                    ep["best"] = as_dict(c)
        # close episodes that vanished this cycle
        for k in [k for k in live if k not in seen]:
            ep = live.pop(k)
            ep["life_s"] = round(ep["last"] - ep["first"], 1)
            rec = {"kind": "episode", "life_s": ep["life_s"], "samples": ep["samples"],
                   "max_edge": ep["max_edge"], "best": ep["best"]}
            episodes.append(rec)
            _log(rec)
            print(f"  [{time.strftime('%H:%M:%S')}] CLOSE {ep['max_edge']:+.2f}% "
                  f"lived {ep['life_s']}s ({ep['samples']} samples)  {ep['best']['market']}", flush=True)

        if deadline and now >= deadline:
            break
        time.sleep(args.interval)

    # flush any still-open episodes
    for ep in live.values():
        ep["life_s"] = round(ep["last"] - ep["first"], 1)
        episodes.append({"kind": "episode", "life_s": ep["life_s"], "samples": ep["samples"],
                         "max_edge": ep["max_edge"], "best": ep["best"]})

    # ── summary: the numbers that decide go/no-go ─────────────────────────────
    capturable = [e for e in episodes if e["life_s"] >= 6.0]     # >= ~one place-both-legs window
    # Simulated net IF each capturable episode were placed at its max edge with a fixed total stake and
    # BOTH legs filled at detection prices. For an equalised session arb, net = stake * edge/100 exactly
    # (stake_no*no_dec == stake_yes*yes_dec). This is an UPPER BOUND — it ignores legging + slippage,
    # which only real placement reveals; it answers "is the paper edge big enough to bother?".
    STAKE = 200.0
    net_upper = round(sum(STAKE * e["max_edge"] / 100.0 for e in capturable), 2)
    summary = {"kind": "summary", "samples": n_samples, "episodes": len(episodes),
               "capturable_ge_6s": len(capturable),
               "max_edge_any": round(max((e["max_edge"] for e in episodes), default=0.0), 2),
               "max_edge_capturable": round(max((e["max_edge"] for e in capturable), default=0.0), 2),
               "median_life_s": round(sorted(e["life_s"] for e in episodes)[len(episodes)//2], 1) if episodes else 0.0,
               "sim_net_upper_inr": net_upper, "sim_stake_inr": STAKE}
    _log(summary)
    print("\n=== SHADOW SUMMARY ===", flush=True)
    print(json.dumps(summary, indent=2), flush=True)
    print("Interpretation: capturable_ge_6s = edges that lived long enough to place both legs. "
          "If that's 0, the edges are real but too fleeting to trade at current latency.", flush=True)


if __name__ == "__main__":
    main()
