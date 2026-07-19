"""ARMED autonomous multi-match cross-book capture runner.

Discovers every open match (each Peach game-details tab + its Sky eventId), and each cycle reads BOTH
books (Peach tab DOM + Sky API), aligns names (semantic key), scans, tracks persistence, and — when a
candidate clears the edge floor — hands it to MultiMatchExecutor, which places it (Sky fancy first,
then the instant Peach leg on that match's own tab). Edges live only seconds, so it places ITSELF; no
per-arb approval.

Safety (all in the hardened executor): tiny stake, kill switch (state/execbot_KILL halts instantly),
edge floor, persistence window, per-book min + liquidity max, exposure + session-bet caps, fresh-price
re-validation before each leg, LEGGED => kill+halt. DRY unless --arm AND state/execbot_ARMED +
EXECBOT_LIVE=1. Run:  python -m execbot.multi_run --arm [--minutes N] [--stake 200] [--floor 1.5]
"""
from __future__ import annotations

import argparse
import json
import os
import re
import time
from pathlib import Path

from playwright.sync_api import sync_playwright

from .multi_odds import sky_session_quotes, peach_session_quotes, BookFreshness, LineStability
from .xbook_scan import scan, semantic_key_for, candidate_key
from .multi_exec import MultiMatchExecutor
from .quote_cache import QuoteCache, QuoteReader
from . import rails

try:
    from cricketlib.paths import STATE, LIVE
except Exception:                                  # pragma: no cover
    STATE = Path(__file__).resolve().parents[4] / "state"
    LIVE = Path(__file__).resolve().parents[4] / "data" / "live"

_CDP = "http://127.0.0.1:9222"
_LOG = STATE / "xbook_multi_run.jsonl"
_GAME_LINKS = STATE / "peach_game_links.json"
_LIVE_ODDS = LIVE / "live_odds.json"
_NOISE = ("below_floor", "not_persisted", "reopen_gap", "edge_gone_pre", "wrong_shape", "session_cap")


def _confident(c, min_edge: float, max_gap: float,
               place_player_props: bool = False, player_edge: float = 3.0) -> bool:
    """'Place real only where confident.' A confident cross-book arb has a CLEAR edge (buffer over the
    ~0.8% Sky-delay/slippage risk), is a SAME-LINE pure rate lock (not a middle, whose settlement is
    messier), and is a STRUCTURED market type (over/wkt signature — a 'raw|' fallback is a fuzzy
    name match, lower trust). Everything else is shadow-logged, not bet.

    PLAYER PROPS (player_runs|/player_bnd|) are a SEPARATE, more-conservative tier: they settle on one
    batter and can be VOIDED (did-not-bat / retired-hurt) under rules that differ across books, so a
    'locked' pair can turn into a naked leg. They are OFF by default; enabling them (--place-player-props)
    requires a fatter edge (player_edge, default 3%) to absorb the occasional void-leg, still same-line."""
    if c.line_gap > max_gap or c.market.startswith("raw|"):
        return False
    if c.market.startswith("player_"):
        return place_player_props and c.edge_pct >= player_edge
    return c.edge_pct >= min_edge


def _norm(s):
    return re.sub(r"\s+", " ", re.sub(r"[^a-z0-9 ]", " ", (s or "").lower())).strip()


def _tab_urls() -> list[str]:
    """Current Peach browser tab URLs via the CDP HTTP endpoint — ALWAYS fresh, independent of any
    held Playwright connection. (A held connect_over_cdp view does NOT reliably see tabs opened by a
    DIFFERENT client — e.g. auto_tabs — so we must not discover from it or new matches are invisible.)"""
    try:
        import requests
        r = requests.get(_CDP + "/json", timeout=5)
        return [t.get("url", "") for t in r.json() if t.get("type") == "page"]
    except Exception:
        return []


def _discover(urls):
    """Open Peach game-details tab URLs -> [(label, peach_eid, sky_eid)] via the game-links +
    matches_meta caches. `urls` is a list of URL strings (see _tab_urls)."""
    eid2name, name2sky = {}, {}
    try:
        for l in json.loads(_GAME_LINKS.read_text(encoding="utf-8")).get("links", []):
            m = re.search(r"/game-details/4/(\d+)", l.get("href", ""))
            if m:
                eid2name[m.group(1)] = l.get("text", "").split(" / ")[0].strip()
    except Exception:
        pass
    try:
        for m in (json.loads(_LIVE_ODDS.read_text(encoding="utf-8")).get("matches_meta") or []):
            if m.get("name") and m.get("eid"):
                name2sky[_norm(m["name"])] = str(m["eid"])
    except Exception:
        pass
    out, seen = [], set()
    for url in urls:
        m = re.search(r"/game-details/4/(\d+)", url or "")
        if not m or m.group(1) in seen:
            continue
        seen.add(m.group(1))
        label = eid2name.get(m.group(1), "")
        sky = name2sky.get(_norm(label)) if label else None
        if label and sky:
            out.append((label, m.group(1), sky))
    return out


def _log(rec):
    rec["ts"] = round(time.time(), 1)
    with _LOG.open("a", encoding="utf-8") as f:
        f.write(json.dumps(rec, separators=(",", ":")) + "\n")


def main():
    ap = argparse.ArgumentParser(description="Armed autonomous multi-match cross-book capture.")
    ap.add_argument("--arm", action="store_true", help="place REAL money (else dry)")
    ap.add_argument("--minutes", type=float, default=60)
    ap.add_argument("--interval", type=float, default=4)
    ap.add_argument("--stake", type=float, default=200.0, help="total ₹ per arb (split across legs)")
    ap.add_argument("--floor", type=float, default=1.5, help="min edge %%")
    ap.add_argument("--present", type=float, default=3.0, help="min persistence seconds")
    ap.add_argument("--reopen", type=float, default=30.0)
    ap.add_argument("--conf-edge", type=float, default=3.0, dest="conf_edge",
                    help="min edge %% to place REAL (else shadow-log only). Default 3.0 is EMPIRICAL: "
                    "on 2026-07-13 the 3.61%% edges LOCKED cleanly while every 2.44%% edge LEGGED (Sky "
                    "matched, edge collapsed in its ~5-8s match window before the Peach leg). Below 3%% "
                    "the edge too often doesn't survive Sky's latency = naked leg + kill-halt.")
    ap.add_argument("--conf-gap", type=float, default=0.5, dest="conf_gap",
                    help="max line gap to place REAL (same-line only)")
    ap.add_argument("--place-player-props", action="store_true", dest="place_player_props",
                    help="also place individual-player props (runs/boundaries). OFF by default: they "
                    "can be VOIDED (DNB/retired-hurt) with book-differing rules = void-leg risk.")
    ap.add_argument("--conf-edge-player", type=float, default=3.0, dest="conf_edge_player",
                    help="min edge %% to place a player prop (fatter buffer for the void-leg risk)")
    ap.add_argument("--stable-window", type=float, default=4.0, dest="stable_window",
                    help="a market's LINE must hold within --stable-tol over this many s to place REAL "
                    "(volatile/moving lines collapse the edge during Sky's ~8s = legging). 0 disables.")
    ap.add_argument("--stable-tol", type=float, default=1.0, dest="stable_tol",
                    help="max runs the line may move within --stable-window and still count as settled")
    ap.add_argument("--read-interval", type=float, default=1.5, dest="read_interval",
                    help="background quote-reader refresh interval (s) — keeps the cache fresh")
    ap.add_argument("--max-cache-age", type=float, default=2.5, dest="max_cache_age",
                    help="max age (s) the fresh-edge re-check trusts the cache; older => live re-read")
    ap.add_argument("--only", type=str, default="", help="watch only matches whose label contains this "
                    "(case-insensitive) — fewer tabs = faster cycle = catches fast-toggling edges")
    args = ap.parse_args()
    STATE.mkdir(parents=True, exist_ok=True)

    if args.arm:
        rails._ARMED_FILE.write_text(
            f"armed for multi-match cross-book capture (stake Rs.{args.stake:.0f}/arb, "
            f"floor {args.floor}%)", encoding="utf-8")
        os.environ["EXECBOT_LIVE"] = "1"
    mode = rails.resolved_mode()
    print(f"[multi-run] mode={mode} arm={args.arm} stake=₹{args.stake:.0f} floor={args.floor}% "
          f"present>={args.present}s. Kill: touch {rails._KILL_FILE}", flush=True)

    print(f"[multi-run] CONFIDENCE gate for REAL bets: edge>={args.conf_edge}% AND gap<={args.conf_gap} "
          f"AND structured market. Below that = shadow only.", flush=True)
    print(f"[multi-run] player props: {'PLACE @ edge>=%.1f%%' % args.conf_edge_player if args.place_player_props else 'SHADOW-ONLY (void-leg risk)'}.", flush=True)
    # READ/EXECUTE DECOUPLING: a background reader continuously refreshes both books into `cache`, so
    # detection AND the executor's fresh-edge re-check read memory instantly instead of re-scraping —
    # the re-check stays current even while a placement blocks on Sky's ~8s match window.
    cache = QuoteCache()
    reader = QuoteReader(cache, {}, interval=args.read_interval)
    mm = MultiMatchExecutor(dry_run=not args.arm, total_stake_inr=args.stake,
                            min_edge_pct=args.floor, reopen_gap_s=args.reopen, min_present_s=args.present,
                            quote_cache=cache, reader=reader, max_cache_age=args.max_cache_age)

    def make_read_fn(peid, seid, label):
        def _read():
            peach = mm.peach_session(peid)
            try:
                pq = peach.run(peach_session_quotes(peach.page()))
            except Exception:
                pq = []
            return pq + sky_session_quotes(seid, label)
        return _read

    placed = []
    shadow_seen: set = set()
    fresh = BookFreshness()            # drops a FROZEN book's quotes (stale-odds / fake-arb guard)
    stability = LineStability(window_s=args.stable_window, tol=args.stable_tol)  # gate money on a settled line
    with sync_playwright() as pw:
        browser = pw.chromium.connect_over_cdp(_CDP)
        ctx = browser.contexts[0]
        def discover_now():
            ms = _discover(_tab_urls())              # fresh tab list via CDP HTTP (sees other clients' tabs)
            if args.only:
                ms = [m for m in ms if args.only.lower() in m[0].lower()]
            return ms
        def read_fns_for(ms):
            return {l: make_read_fn(pe, se, l) for l, pe, se in ms}
        matches = discover_now()
        print(f"[multi-run] initial matches: {', '.join(l for l, _, _ in matches) or '(none)'}", flush=True)
        _log({"kind": "start", "mode": mode, "matches": [l for l, _, _ in matches], "stake": args.stake})
        reader.set_matches(read_fns_for(matches))
        reader.tick()                          # warm the cache once before the first detect
        reader.start()                         # then refresh continuously in the background

        deadline = time.time() + args.minutes * 60 if args.minutes else None
        n = 0
        prev_labels = {l for l, _, _ in matches}
        while True:
            n += 1
            if rails.kill_engaged():
                print("[multi-run] KILL switch engaged — stopping.", flush=True); break
            # ALWAYS-ON: re-discover open Peach tabs each cycle so matches roll in/out as they start/end
            # (a new tab appears -> watched next cycle; a match ends + tab closes -> dropped).
            matches = discover_now()
            cur_labels = {l for l, _, _ in matches}
            if cur_labels != prev_labels:
                added, gone = sorted(cur_labels - prev_labels), sorted(prev_labels - cur_labels)
                if added: print(f"  [{time.strftime('%H:%M:%S')}] +MATCH {added}", flush=True)
                if gone:  print(f"  [{time.strftime('%H:%M:%S')}] -MATCH {gone}", flush=True)
                _log({"kind": "match_set", "matches": sorted(cur_labels)})
                reader.set_matches(read_fns_for(matches))     # reader tracks the live set (drops gone)
                prev_labels = cur_labels
            if not matches:
                print(f"  [{time.strftime('%H:%M:%S')}] (no live-on-both matches — waiting)", flush=True)
                if deadline and time.time() >= deadline:
                    break
                time.sleep(args.interval * 2); continue
            now = time.time()
            per_match, all_keys, seen_markets = [], set(), set()
            for label, peid, seid in matches:
                try:                                     # consume the background reader's cache — the
                    entry = cache.get(label)             # reader does the actual (slow) book reads
                    raw = entry[1] if entry else []
                    combined, dropped = fresh.fresh_quotes(label, raw, now)   # drop frozen books
                    if dropped:
                        _log({"kind": "stale_drop", "label": label, "books": dropped})
                        print(f"  [{time.strftime('%H:%M:%S')}] STALE-DROP {dropped} [{label[:18]}] "
                              f"(frozen book — quotes withheld)", flush=True)
                    cands = scan(combined, min_edge_pct=args.floor, key_fn=semantic_key_for(label))
                    pn = len({q.event for q in raw if getattr(q, "book", "") == "Peach"})
                    sn = len({q.event for q in raw if getattr(q, "book", "") == "SkyExch"})
                    per_match.append((label, peid, seid, cands, pn, sn))
                    for c in cands:
                        all_keys.add(f"{label}|{candidate_key(c)}")
                        stability.observe(label, c.market, c.no_line, now)   # track line movement -> volatility gate
                        seen_markets.add((label, c.market))
                except Exception as exc:
                    _log({"kind": "match_err", "label": label, "err": repr(exc)})
                    print(f"  [{time.strftime('%H:%M:%S')}] match_err [{label[:18]}] {str(exc)[:60]}", flush=True)
            mm.note_presence(all_keys)
            stability.forget(seen_markets)   # drop line-history for markets no longer present
            shadow_seen &= all_keys          # forget vanished edges so a return re-logs

            for label, peid, seid, cands, pn, sn in per_match:
                for c in cands:
                    dkey = f"{label}|{candidate_key(c)}"
                    conf = _confident(c, args.conf_edge, args.conf_gap,
                                      place_player_props=args.place_player_props,
                                      player_edge=args.conf_edge_player)
                    if dkey not in shadow_seen:               # log each edge once per spell (the 'shadow')
                        shadow_seen.add(dkey)
                        _log({"kind": "shadow", "label": label, "edge": c.edge_pct, "market": c.market,
                              "no_book": c.no_book, "yes_book": c.yes_book, "no_event": c.no_event,
                              "yes_event": c.yes_event, "gap": c.line_gap, "confident": conf})
                        print(f"  [{time.strftime('%H:%M:%S')}] SHADOW {c.edge_pct:+.2f}% [{label[:18]}] "
                              f"{c.no_event[:22]} {'<CONFIDENT->REAL>' if conf else '(shadow only)'}", flush=True)
                    if not conf:
                        continue                              # ~80% shadow: only confident ones bet real
                    # VOLATILITY GATE: only commit real money on a SETTLED line. A line still moving will
                    # very likely move again during Sky's ~8s match window -> the edge collapses -> naked
                    # leg (every legging so far). Confident-but-moving => hold as shadow, don't place.
                    if args.stable_window > 0 and not stability.stable(label, c.market, now):
                        _log({"kind": "unstable_hold", "label": label, "market": c.market, "edge": c.edge_pct})
                        print(f"  [{time.strftime('%H:%M:%S')}] UNSTABLE-HOLD {c.edge_pct:+.2f}% [{label[:18]}] "
                              f"{c.market} (line moving — leg risk)", flush=True)
                        continue
                    try:
                        r = mm.execute(c, label, seid, peid) # present_s computed internally (namespaced)
                    except Exception as exc:
                        _log({"kind": "exec_err", "label": label, "err": repr(exc)})
                        print(f"  [{time.strftime('%H:%M:%S')}] exec_err [{label[:18]}] {str(exc)[:60]}", flush=True)
                        continue
                    et = r.get("event_type")
                    if et in ("XARB_LOCKED", "XARB_BUILT"):
                        placed.append(r)
                        print(f"  [{time.strftime('%H:%M:%S')}] *** {et} {r['edge']:+.2f}% [{label[:20]}] "
                              f"stake_no=₹{r.get('stake_no')} stake_yes=₹{r.get('stake_yes')}", flush=True)
                    elif et not in _NOISE:
                        print(f"  [{time.strftime('%H:%M:%S')}] {et} {c.edge_pct:+.2f}% [{label[:20]}] "
                              f"{r.get('detail','')}", flush=True)
            hb = " | ".join(f"{l[:12]}:P{pn}/S{sn}/{len(cd)}c" for l, _, _, cd, pn, sn in per_match)
            print(f"  [{time.strftime('%H:%M:%S')} c{n}] {hb} | placed={len(placed)}", flush=True)
            if deadline and time.time() >= deadline:
                break
            time.sleep(args.interval)
        reader.stop()
        mm.close()

    print(f"\n=== multi-run done: {len(placed)} arb(s) {'PLACED' if args.arm else 'built(dry)'} ===", flush=True)
    _log({"kind": "summary", "placed": len(placed)})


if __name__ == "__main__":
    main()
