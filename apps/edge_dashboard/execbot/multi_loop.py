"""Live MULTI-MATCH cross-book shadow loop — the capstone that joins the pieces:

  discover every open match (each Peach game-details tab in the CDP Chrome + its Sky eventId)
    -> each cycle: read BOTH books' session odds (multi_odds), align names (semantic_key_for),
       scan for cross-book edges (xbook_scan.scan) -> track persistence + simulate P&L
    -> log everything so we LEARN the real exchange behaviour: how often books co-quote live, how
       long an edge survives vs the ~6s needed to place, and each market's min/max limits.

It PLACES NOTHING by itself (shadow). It is the measurement rig that tells us whether multi-match
arbs are real + capturable within the exchanges' limits, before any money moves. Placement is a
separate, deliberate step (needs a per-tab Peach session; see xbook_exec).

Run (from apps/edge_dashboard):  python -m execbot.multi_loop [--minutes N] [--interval S] [--floor P]
Log: state/xbook_multi_shadow.jsonl
"""
from __future__ import annotations

import argparse
import asyncio
import json
import re
import time
from pathlib import Path

from execbot.multi_odds import sky_session_quotes, peach_session_quotes
from execbot.xbook_scan import scan, semantic_key_for, candidate_key

try:
    from cricketlib.paths import STATE, LIVE
except Exception:                                  # pragma: no cover
    STATE = Path(__file__).resolve().parents[4] / "state"
    LIVE = Path(__file__).resolve().parents[4] / "data" / "live"

_CDP = "http://127.0.0.1:9222"
_LOG = STATE / "xbook_multi_shadow.jsonl"
_GAME_LINKS = STATE / "peach_game_links.json"
_LIVE_ODDS = LIVE / "live_odds.json"


def _norm(s: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"[^a-z0-9 ]", " ", (s or "").lower())).strip()


def _peach_eid_to_name() -> dict:
    """Peach game-details eid -> match name, from the game-links cache."""
    out = {}
    try:
        d = json.loads(_GAME_LINKS.read_text(encoding="utf-8"))
        for l in d.get("links", []):
            m = re.search(r"/game-details/4/(\d+)", l.get("href", ""))
            if m:
                out[m.group(1)] = l.get("text", "").split(" / ")[0].strip()
    except Exception:
        pass
    return out


def _name_to_sky_eid() -> dict:
    """Normalised match name -> Sky/Betfair eventId, from the export's matches_meta."""
    out = {}
    try:
        d = json.loads(_LIVE_ODDS.read_text(encoding="utf-8"))
        for m in (d.get("matches_meta") or []):
            if m.get("name") and m.get("eid"):
                out[_norm(m["name"])] = str(m["eid"])
    except Exception:
        pass
    return out


async def discover_open_matches(ctx):
    """Every open Peach game-details tab, resolved to (label, peach_eid, sky_eid, page). Skips tabs we
    can't map to a Sky eventId (can't read Sky odds for them)."""
    eid2name = _peach_eid_to_name()
    name2sky = _name_to_sky_eid()
    seen, out = set(), []
    for p in ctx.pages:
        u = p.url or ""
        m = re.search(r"/game-details/4/(\d+)", u)
        if not m:
            continue
        peid = m.group(1)
        if peid in seen:
            continue
        seen.add(peid)
        label = eid2name.get(peid, "")
        sky = name2sky.get(_norm(label)) if label else None
        if not sky:
            continue
        out.append({"label": label, "peach_eid": peid, "sky_eid": sky, "page": p})
    return out


def _log(rec: dict):
    rec["ts"] = round(time.time(), 1)
    with _LOG.open("a", encoding="utf-8") as f:
        f.write(json.dumps(rec, separators=(",", ":")) + "\n")


async def cycle(matches, floor):
    """One read+scan pass over all matches. Returns {label: [candidate dicts]}."""
    result = {}
    for mt in matches:
        try:
            peach = await peach_session_quotes(mt["page"])
        except Exception:
            peach = []
        sky = sky_session_quotes(mt["sky_eid"], mt["label"])
        cands = scan(peach + sky, min_edge_pct=floor, key_fn=semantic_key_for(mt["label"]))
        result[mt["label"]] = {
            "peach_n": len({q.event for q in peach}), "sky_n": len({q.event for q in sky}),
            "cands": [{"key": candidate_key(c), "edge": c.edge_pct, "market": c.market,
                       "no_book": c.no_book, "yes_book": c.yes_book,
                       "no_event": c.no_event, "yes_event": c.yes_event,
                       "no_dec": c.no_dec, "yes_dec": c.yes_dec, "gap": c.line_gap} for c in cands],
        }
    return result


async def main():
    ap = argparse.ArgumentParser(description="Live multi-match cross-book shadow loop (no placement).")
    ap.add_argument("--minutes", type=float, default=15)
    ap.add_argument("--interval", type=float, default=4)
    ap.add_argument("--floor", type=float, default=0.5)
    args = ap.parse_args()
    STATE.mkdir(parents=True, exist_ok=True)

    from playwright.async_api import async_playwright
    pw = await async_playwright().start()
    browser = await pw.chromium.connect_over_cdp(_CDP)
    ctx = browser.contexts[0]
    matches = await discover_open_matches(ctx)
    print(f"[multi-loop] watching {len(matches)} match(es): "
          f"{', '.join(m['label'] for m in matches) or '(none — open Peach tabs first)'}", flush=True)
    _log({"kind": "start", "matches": [{"label": m["label"], "peach_eid": m["peach_eid"],
                                        "sky_eid": m["sky_eid"]} for m in matches]})
    if not matches:
        print("[multi-loop] no mappable open matches; exiting.", flush=True); return

    deadline = time.time() + args.minutes * 60 if args.minutes else None
    live: dict = {}            # key -> episode {first,last,samples,max_edge,best}
    episodes: list = []
    n_cycles = 0
    while True:
        n_cycles += 1
        now = time.time()
        res = await cycle(matches, args.floor)
        seen = set()
        for label, r in res.items():
            for c in r["cands"]:
                k = f"{label}|{c['key']}"
                seen.add(k)
                ep = live.get(k)
                if ep is None:
                    live[k] = {"first": now, "last": now, "samples": 1, "max_edge": c["edge"], "best": c, "label": label}
                    print(f"  [{time.strftime('%H:%M:%S')}] OPEN {c['edge']:+.2f}% [{label[:22]}] "
                          f"{c['no_event'][:24]} NO@{c['no_book']} x YES@{c['yes_book']}", flush=True)
                    _log({"kind": "open", "label": label, **c})
                else:
                    ep["last"] = now; ep["samples"] += 1
                    if c["edge"] > ep["max_edge"]:
                        ep["max_edge"] = c["edge"]; ep["best"] = c
        for k in [k for k in live if k not in seen]:
            ep = live.pop(k)
            ep["life_s"] = round(ep["last"] - ep["first"], 1)
            episodes.append(ep)
            _log({"kind": "close", "label": ep["label"], "life_s": ep["life_s"],
                  "samples": ep["samples"], "max_edge": ep["max_edge"], "best": ep["best"]})
            print(f"  [{time.strftime('%H:%M:%S')}] CLOSE {ep['max_edge']:+.2f}% lived {ep['life_s']}s "
                  f"[{ep['label'][:22]}]", flush=True)
        # heartbeat with per-match co-quote health
        hb = " | ".join(f"{l[:14]}:P{r['peach_n']}/S{r['sky_n']}/{len(r['cands'])}c" for l, r in res.items())
        print(f"  [{time.strftime('%H:%M:%S')} c{n_cycles}] {hb}", flush=True)
        if deadline and now >= deadline:
            break
        await asyncio.sleep(args.interval)

    for ep in live.values():
        ep["life_s"] = round(ep["last"] - ep["first"], 1); episodes.append(ep)
    cap = [e for e in episodes if e["life_s"] >= 6.0]
    STAKE = 200.0
    summary = {"kind": "summary", "cycles": n_cycles, "episodes": len(episodes),
               "capturable_ge_6s": len(cap),
               "max_edge_any": round(max((e["max_edge"] for e in episodes), default=0.0), 2),
               "sim_net_upper_inr": round(sum(STAKE * e["max_edge"] / 100.0 for e in cap), 2)}
    _log(summary)
    print("\n=== MULTI-MATCH SHADOW SUMMARY ===", flush=True)
    print(json.dumps(summary, indent=2), flush=True)


if __name__ == "__main__":
    asyncio.run(main())
