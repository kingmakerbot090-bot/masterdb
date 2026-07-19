"""
size_feed.py — LIVE fillable-size feed for the arb sizer. Standalone poller (own process).

For the currently-active match it polls the exchanges' PUBLIC (cookieless) JSON every ~2.5s and
writes data/live/live_sizes.json: a flat list of book markets, each carrying the book's published
max-stake cap for that market. That cap is the binding constraint on how large an arb can be sized.

WHICH ENDPOINTS (all verified 200 with a bare requests.get — NO browser, NO login, NO cookies):
  • SkyExch SESSION caps  (THE binding cap for session legs):
        GET  bxawscf.skyexchange.club/.../queryFancyBetMarkets?eventId=&eventType=4
        -> fancyBetMarkets[].{marketName, min, max}         (max = per-market stake cap)
  • SkyExch(Prem) premium sportsbook cap:
        GET  .../querySportsBookEvent?eventId=&eventType=4&apiSiteType=2
        -> top-level {min, max}  (uniform per-market; 125000 — effectively non-binding)
  • TomExch SESSION caps:
        GET  oddsapi.tomexch.me/listMarketCatalogueDabba?eventId=
        -> [ {name, maxbet, minbet, betType} ]              (maxbet = per-market stake cap)

NOT wired live (documented, not faked):
  • LuckyExch  api/exchange/odds/event/{token}/4/{eventId} publishes clean per-runner back/lay
    SIZES, but the endpoint 403s (AUTH9105) cookieless AND on a same-origin page fetch — it needs
    an app-signed header the SPA injects (or a logged-in session, which is out of bounds). Headless
    passive interception returned 0 hits in 30s. Left unpopulated -> matcher returns None (safe).
  • TomExch Betfair WS ladders — the dabba REST above already gives TomExch caps without a socket.

Never raises; each source is independently fail-safe; writes a heartbeat every cycle.

Run (system python — needs only `requests`):
    python size_feed.py                 # resolves the active match, polls forever
    python size_feed.py --once          # single poll, print the file, exit (for verification)
    python size_feed.py --event-id 35795000
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
from pathlib import Path

import requests

try:
    from cricketlib.paths import LIVE  # type: ignore
except Exception:                                        # pragma: no cover
    LIVE = Path(__file__).resolve().parents[2] / "data" / "live"

sys.path.insert(0, str(Path(__file__).resolve().parent))
import size_matcher                                       # noqa: E402

LIVE = Path(LIVE)
LIVE_ODDS  = LIVE / "live_odds.json"
LIVE_SIZES = LIVE / "live_sizes.json"
EVENT_MAP  = LIVE / "live_event_map.json"                 # cached normalised-name -> eventId

POLL_S = 2.5
SKY_FANCY_OPEN = 2        # queryFancyBetMarkets status for a live, priced fancy market (NOT 1)
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36")

SKY_BASE = "https://bxawscf.skyexchange.club/exchange/member/playerService/"
SKY_H = {"User-Agent": UA, "Accept": "application/json, text/plain, */*",
         "Referer": "https://bxawscf.skyexchange.club/"}
TOM_DABBA = "https://oddsapi.tomexch.me/listMarketCatalogueDabba"
TOM_H = {"User-Agent": UA, "Accept": "application/json",
         "Origin": "https://www.tomexch.com", "Referer": "https://www.tomexch.com/"}


def _norm(name: str) -> str:
    return re.sub(r"\s+", " ", (name or "").strip().lower())


def _log(msg: str) -> None:
    print(f"[size_feed {time.strftime('%H:%M:%S')}] {msg}", flush=True)


# ── active match + eventId resolution ────────────────────────────────────────
def active_match() -> str:
    try:
        return json.loads(LIVE_ODDS.read_text(encoding="utf-8")).get("active", "") or ""
    except Exception:
        return ""


def _load_event_map() -> dict:
    try:
        return json.loads(EVENT_MAP.read_text(encoding="utf-8"))
    except Exception:
        return {}


def _save_event_map(m: dict) -> None:
    try:
        EVENT_MAP.write_text(json.dumps(m, indent=2), encoding="utf-8")
    except Exception:
        pass


def event_id_from_feed(match: str) -> str | None:
    """The eventId the odds_dashboard's own SkyExch discovery already resolved for this match.

    Exported as matches_meta[].eid. Before this existed the ONLY sources were a manual --event-id,
    an env var, or a hand-seeded cache — so every new match idled at "awaiting_event_id", no arb
    ever carried a fillable size, and three sessions of shadow P&L stayed an unprovable upper
    bound. The producer knew the id the whole time.
    """
    try:
        d = json.loads(LIVE_ODDS.read_text(encoding="utf-8"))
    except Exception:
        return None
    want = _norm(match)
    for m in d.get("matches_meta") or []:
        if _norm(m.get("name", "")) == want:
            eid = str(m.get("eid") or "").strip()
            if eid.isdigit() and int(eid) > 0:
                return eid
    return None


def resolve_event_id(match: str, override: str | None) -> str | None:
    """override -> env -> live feed -> cache. The shared Betfair eventId (same on SkyExch & TomExch).

    The live feed is preferred over the cache: the cache is a fallback for when discovery has not
    run yet, and a stale name->eid entry from a previous match must never win over a fresh one.
    """
    if override:
        return str(override)
    env = os.environ.get("SIZE_FEED_EVENTID")
    if env:
        return str(env)
    fed = event_id_from_feed(match)
    if fed:
        return fed
    m = _load_event_map()
    hit = m.get(_norm(match))
    if hit:
        return str(hit if not isinstance(hit, dict) else hit.get("eventId"))
    return None


# ── per-source pollers (each returns a list of market dicts; never raises) ────
def _mk(book, name, mx, mn=None, extra=None):
    sig = size_matcher.market_signature(name)
    d = {"book": book, "name": name, "max": mx, "min": mn,
         "sig": size_matcher.sig_to_dict(sig)}
    if extra:
        d.update(extra)
    return d


def poll_sky_fancy(eid: str) -> list[dict]:
    r = requests.get(SKY_BASE + "queryFancyBetMarkets", headers=SKY_H,
                     params={"eventId": eid, "eventType": 4}, timeout=12)
    body = r.json()
    out = []
    for m in body.get("fancyBetMarkets", []):
        # `status` 2 is the OPEN state, not 1. Measured against the live API for eventId 35791867
        # (Washington Freedom v LAKR): 83 fancy markets, 32 of them carrying an actual line/price
        # (runsYes or oddsYes set) -- and ALL 32 were status=2. The only two status=1 markets were
        # 'LAKR' and 'WF', both with runsYes=0 and oddsYes=null, i.e. listed but never priced.
        # The old `status != 1` filter therefore kept exactly those two dead shells and threw away
        # every live market, which is why SkyExch session caps never reached the sizer.
        if m.get("status") != SKY_FANCY_OPEN:
            continue
        # A market can be listed long before it is priced (SkyExch lists 'S Smith Runs' hours
        # early with no line). An unpriced market has no tradeable cap, so it is not a size.
        if m.get("oddsYes") is None and not m.get("runsYes"):
            continue
        out.append(_mk("SkyExch", m.get("marketName", ""), m.get("max"), m.get("min"),
                       {"marketId": m.get("marketId"), "marketType": m.get("marketType")}))
    return out


def poll_sky_premium(eid: str) -> list[dict]:
    r = requests.get(SKY_BASE + "querySportsBookEvent", headers=SKY_H,
                     params={"eventId": eid, "eventType": 4, "apiSiteType": 2}, timeout=12)
    body = r.json()
    mx = body.get("max")
    if mx is None:
        return []
    # event-level uniform cap; the matcher joins any premium leg to this single entry.
    return [_mk("SkyExch(Prem)", "__event__", mx, body.get("min"),
                {"n_markets": len(body.get("sportsBookMarket", []) or [])})]


def poll_tom_dabba(eid: str) -> list[dict]:
    r = requests.get(TOM_DABBA, headers=TOM_H, params={"eventId": eid}, timeout=12)
    body = r.json()
    out = []
    for m in body if isinstance(body, list) else []:
        if str(m.get("status", "")).upper() not in ("OPEN", ""):
            continue
        out.append(_mk("TomExch", m.get("name", ""), m.get("maxbet"), m.get("minbet"),
                       {"betType": m.get("betType")}))
    return out


SOURCES = [("SkyExch", poll_sky_fancy),
           ("SkyExch(Prem)", poll_sky_premium),
           ("TomExch", poll_tom_dabba)]


def poll_once(eid: str) -> dict:
    """Poll every source independently; a failure in one never blocks the others."""
    markets: list[dict] = []
    sources: dict = {}
    for label, fn in SOURCES:
        t0 = time.time()
        try:
            got = fn(eid)
            markets.extend(got)
            sources[label] = {"ok": True, "n": len(got), "ms": round((time.time() - t0) * 1000)}
        except Exception as ex:                            # fail-safe per source
            sources[label] = {"ok": False, "n": 0, "err": f"{type(ex).__name__}: {ex}"[:160]}
    # documented, deliberately-empty sources so downstream sees WHY they are absent
    sources["LuckyExch"] = {"ok": False, "n": 0, "note": "403 AUTH9105 cookieless; not wired"}
    return {"markets": markets, "sources": sources}


def write_sizes(match: str, eid: str | None, res: dict, status: str) -> None:
    payload = {
        "updated": time.time(),
        "updated_hh": time.strftime("%H:%M:%S"),
        "active": match,
        "event_id": eid,
        "status": status,
        "n_markets": len(res.get("markets", [])),
        "sources": res.get("sources", {}),
        "markets": res.get("markets", []),
    }
    tmp = LIVE_SIZES.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(payload, separators=(",", ":")), encoding="utf-8")
    tmp.replace(LIVE_SIZES)


def run(once: bool, override: str | None) -> None:
    LIVE.mkdir(parents=True, exist_ok=True)
    _log(f"starting — writing {LIVE_SIZES}")
    warned = None
    while True:
        match = active_match()
        eid = resolve_event_id(match, override)
        if not eid:
            if warned != match:
                _log(f"no eventId for active match {match!r} — set --event-id / SIZE_FEED_EVENTID "
                     f"or seed {EVENT_MAP.name}. Idling.")
                warned = match
            write_sizes(match, None, {"markets": [], "sources": {}}, "awaiting_event_id")
            if once:
                return
            time.sleep(POLL_S)
            continue
        res = poll_once(eid)
        ok = any(s.get("ok") for s in res["sources"].values())
        write_sizes(match, eid, res, "ok" if ok else "all_sources_failed")
        hb = "  ".join(f"{k}:{v.get('n') if v.get('ok') else 'x'}"
                       for k, v in res["sources"].items() if k in ("SkyExch", "SkyExch(Prem)", "TomExch"))
        _log(f"{match} [{eid}] markets={res and len(res['markets'])}  {hb}")
        # Opportunistically persist the resolution so a restart (or a window where discovery has
        # not repopulated yet) resolves instantly. Cache any eid that actually POLLED OK — a
        # feed-resolved one is exactly as trustworthy as a hand-supplied one once it has returned
        # markets, and caching it is what stops "awaiting_event_id" recurring after every restart.
        if ok and _load_event_map().get(_norm(match)) != eid:
            mp = _load_event_map(); mp[_norm(match)] = eid; _save_event_map(mp)
        if once:
            return
        time.sleep(POLL_S)


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description="Live fillable-size feed (standalone, cookieless).")
    ap.add_argument("--once", action="store_true", help="single poll then exit")
    ap.add_argument("--event-id", default=None, help="force the Betfair eventId (skips resolution)")
    args = ap.parse_args()
    try:
        run(args.once, args.event_id)
    except KeyboardInterrupt:
        _log("stopped")
