"""execbot monitor — watch live matches for ACTIONABLE conditions and surface them.

This is the standing "keep an eye out" loop. Each cycle it checks the live feed + Tom's catalogue for
the things that gate the remaining work, and it EXITS (so a supervising caller is re-invoked) the
moment something actionable appears — otherwise it logs a heartbeat and keeps watching.

Conditions it watches for:
  * PLACEABLE ARB   — an arb whose BOTH legs are on ready books (SkyExch / Peach) => could be fired.
  * COQUOTE         — a base row carrying BOTH a SkyExch(Prem) and a Peach quote (cross-book overlap;
                      the precondition for a Sky-prem x Peach-session arb).
  * TOM_FANCY       — a live Tom event exposing FANCY / FANCY-BOOKMAKER markets (the safe, flat-stake
                      Tom market type for arbs; sparse, only popular matches).
  * LIQUID_PREMIUM  — a SkyExch premium leg whose feed size is large (a chance at a MATCHED fill to
                      finish the #5 partial-fill detection).

It PLACES NOTHING. Run: `python -m execbot.monitor [--minutes N] [--interval S] [--once]`.
Findings -> state/execbot_monitor.jsonl.
"""
from __future__ import annotations

import argparse
import json
import time
from pathlib import Path

import live_bridge
from hedge_engine import find_arbs_aligned, match_started

try:
    import requests
except Exception:                                  # pragma: no cover
    requests = None

from .placer import book_ready

try:
    from cricketlib.paths import STATE, LIVE
except Exception:                                  # pragma: no cover
    STATE = Path(__file__).resolve().parents[4] / "state"
    LIVE = Path(__file__).resolve().parents[4] / "data" / "live"

_LOG = STATE / "execbot_monitor.jsonl"
_TOM_CAT = "https://oddsapi.tomexch.me/list-markets/v2"
_TOM_H = {"User-Agent": "Mozilla/5.0", "Accept": "application/json, text/plain, */*",
          "Content-Type": "application/json", "Origin": "https://www.tomexch.com",
          "Referer": "https://www.tomexch.com/"}


def _log(rec: dict):
    rec["ts"] = round(time.time(), 1)
    with _LOG.open("a", encoding="utf-8") as f:
        f.write(json.dumps(rec, separators=(",", ":")) + "\n")


def _check_feed() -> list[dict]:
    """Placeable arbs + Sky-prem×Peach co-quoted rows from the current snapshot/export."""
    finds = []
    snap = live_bridge.get_snapshot()
    if snap and match_started(getattr(snap, "score", ""), getattr(snap, "overs", "")):
        for h in find_arbs_aligned(snap.premiums, snap.sessions, min_edge_pct=0.0):
            if h.edge_pct > 0 and book_ready(h.premium.book) and book_ready(h.session.book):
                finds.append({"kind": "PLACEABLE_ARB", "match": snap.match, "event": h.event,
                              "edge": round(h.edge_pct, 2), "prem": h.premium.book,
                              "sess": h.session.book})
    try:
        d = json.loads((LIVE / "live_odds.json").read_text(encoding="utf-8"))
        for base, cols in d.get("data", {}).items():
            if cols.get("SkyExch(Prem)") and cols.get("Peach"):
                finds.append({"kind": "COQUOTE", "match": d.get("active"), "base": base})
    except Exception:
        pass
    return finds


def _check_health() -> list[dict]:
    """Operational health of the feed — a STALE export or a silently DEAD book is the repo's
    recurring 'unknown treated as healthy' failure: the bot would keep trusting frozen odds. Surface
    it. (feed age > 30s => stack likely down; a book_age >= 60s => that scraper died.)"""
    alerts = []
    try:
        f = LIVE / "live_odds.json"
        age = time.time() - f.stat().st_mtime
        if age > 30:
            alerts.append({"kind": "HEALTH", "issue": "feed_stale", "age_s": round(age)})
        d = json.loads(f.read_text(encoding="utf-8"))
        book_age = d.get("book_age") or {}
        for site, a in book_age.items():
            if a is not None and float(a) >= 60:
                alerts.append({"kind": "HEALTH", "issue": "book_dead", "book": site, "age_s": round(float(a))})
        # A book in stale_sites has UNCHANGING cell values, which is ambiguous: a dead socket looks
        # identical to genuinely static odds (a match lull). Disambiguate with book_age exactly the
        # way live_bridge does — a low book_age means the scraper is still extracting fine, so the
        # values are merely static (benign, `odds_static`); only when the scraper has ALSO gone
        # quiet (age unknown or >= 10s, live_bridge.BOOK_FRESH_S) is the tab actually frozen. Without
        # this split, an alive-but-quiet book cries "stale" every cycle and masks a real freeze.
        for site in (d.get("stale_sites") or []):
            a = book_age.get(site)
            alive = a is not None and float(a) < 10
            alerts.append({"kind": "HEALTH",
                           "issue": "odds_static" if alive else "book_stale",
                           "book": site, "age_s": round(float(a)) if a is not None else None})
    except Exception as exc:
        alerts.append({"kind": "HEALTH", "issue": "feed_unreadable", "err": repr(exc)})
    return alerts


def _check_tom_fancy() -> list[dict]:
    """Live Tom events exposing FANCY markets (the flat-stake type usable for arbs)."""
    if requests is None:
        return []
    try:
        groups = requests.post(_TOM_CAT, headers=_TOM_H, json={"page": 0}, timeout=12).json()
    except Exception:
        return []
    out = []
    for g in (groups if isinstance(groups, list) else [groups]):
        for m in (g.get("markets") or []):
            mt = ((m.get("description", {}) or {}).get("marketType") or "").upper()
            if "FANCY" in mt:
                out.append({"kind": "TOM_FANCY", "event": (m.get("event", {}) or {}).get("name"),
                            "eventId": m.get("eventId"), "market": m.get("marketName")})
    return out[:5]


def cycle() -> list[dict]:
    finds = []
    for name, fn in (("feed", _check_feed), ("tom", _check_tom_fancy), ("health", _check_health)):
        try:
            finds += fn()
        except Exception as exc:
            _log({"kind": "error", "where": name, "err": repr(exc)})
    return finds


def main():
    ap = argparse.ArgumentParser(description="Watch live matches for actionable execbot conditions.")
    ap.add_argument("--minutes", type=float, default=30, help="max run time before exiting (0=forever)")
    ap.add_argument("--interval", type=float, default=90, help="seconds between checks")
    ap.add_argument("--once", action="store_true", help="one check then exit")
    args = ap.parse_args()
    STATE.mkdir(parents=True, exist_ok=True)
    deadline = time.time() + args.minutes * 60 if args.minutes else None
    print(f"[monitor] watching (interval={args.interval}s, max={args.minutes}m). Nothing placed.", flush=True)
    while True:
        finds = cycle()
        actionable = [f for f in finds if f["kind"] in ("PLACEABLE_ARB", "TOM_FANCY")]
        if finds:
            for f in finds:
                _log(f)
        if actionable:
            print(f"[monitor] ACTIONABLE at {time.strftime('%H:%M:%S')}:", flush=True)
            for f in actionable:
                print("   ", json.dumps(f), flush=True)
            return
        n_coq = sum(1 for f in finds if f["kind"] == "COQUOTE")
        health = [f for f in finds if f["kind"] == "HEALTH"]
        hs = (" | HEALTH: " + "; ".join(f"{h['issue']}{('/'+h['book']) if h.get('book') else ''}"
                                        for h in health)) if health else ""
        print(f"[monitor {time.strftime('%H:%M:%S')}] no actionable (coquote rows={n_coq}){hs}; watching...",
              flush=True)
        if args.once or (deadline and time.time() >= deadline):
            print("[monitor] window elapsed — exiting (relaunch to keep watching).", flush=True)
            return
        time.sleep(args.interval)


if __name__ == "__main__":
    main()
