"""
shadow_exec.py — SHADOW auto-execution. Places NOTHING, risks NOTHING.

It detects arbs exactly as a real auto-executor would, then RE-CONFIRMS the odds at
simulated click-time (0.5 / 1 / 2 / 3 s after detection) and logs (a) the bet it WOULD
have placed and (b) whether the arb was still there at each horizon. That answers the one
question that decides whether wiring real placement is worth it, and at what speed:

    of the arbs we detect, what fraction are still catchable N seconds later?

If almost none survive to ~1s, no execution engine can profit and we've learned it for
free. If a healthy fraction survive, we know the latency budget a real bot must hit.

Read-only consumer of the 8501 live export (via live_bridge) — same source the dashboard
and arb logger use. Run alongside the engine during a live match:

    cd apps/edge_dashboard
    python shadow_exec.py --watch --stake 500      # 500 = total capital it would deploy/arb
"""
from __future__ import annotations

import argparse
import json
import time
from pathlib import Path

from hedge_engine import find_arbs_aligned, match_started
import live_bridge

try:
    import size_matcher                              # live fillable-size lookup (size_feed.py)
except Exception:                                    # pragma: no cover — stay runnable without it
    size_matcher = None

try:
    from cricketlib.paths import PROCESSED
except Exception:                                  # pragma: no cover
    PROCESSED = Path(__file__).resolve().parents[3] / "data" / "processed"

_DIR    = PROCESSED / "shadow"
_ORDERS = _DIR / "shadow_orders.jsonl"
_STATS  = _DIR / "shadow_stats.json"

HORIZONS      = [0.5, 1.0, 2.0, 3.0]   # simulated click-latency checkpoints (seconds)
POLL_S        = 0.25
DEFAULT_STAKE = 500.0                  # total capital deployed per arb ("very small budget")
DEFAULT_NET   = 1.0                    # edge% a survivor must still clear to beat commission
# An arb that is CONTINUOUSLY present is ONE opportunity, not a new one every 3s. After the
# last horizon we pop it from `active`, so without this gate the same standing quote pair is
# re-detected on the very next poll and logged again — inflating every downstream P&L by the
# number of times it happened to be re-counted. A real executor places once and holds.
# Only once an arb has been ABSENT this long do we treat its return as a genuinely new chance.
REOPEN_GAP_S  = 5.0
# A leg's quote missing from ONE snapshot does not mean the market closed. Measured on the live
# export (England v India, 2026-07-09): 14 of 43 cell-keys blinked out and back 2-6 times inside
# 70s while their book's `book_age` stayed under 1s — including "20 over ind" while England were
# still batting, a market that cannot suspend or settle. The producer omits a cell it failed to
# scrape rather than marking it unscraped, so absence conflates "market gone" with "missed poll".
# A leg is only GONE once it has been continuously absent this long; below it, it BLINKED and we
# simply do not know the price. Downstream must not charge a blink as an un-exitable naked leg.
LEG_GONE_S    = 1.0


def _key(match, h):
    """Same identity the arb logger uses, so an arb is the SAME arb across re-confirms."""
    return (match, h.event, h.kind, h.premium.side, round(h.premium.line, 1),
            h.session.book, h.session.side, round(h.session.line, 1))


def _pick_size(fed, quote):
    """Fillable cap for a leg: the live size feed wins, else the quote's own size, else None.

    Uses explicit `is not None` rather than `or`: a published cap of 0.0 means the market is
    SUSPENDED (nothing fillable) and must stay 0.0. Under `or` it is falsy and silently
    degrades to None = 'unknown', which downstream treats as a full fill — turning an
    explicitly unfillable leg into an imaginary profit."""
    if fed is not None:
        return fed
    q = getattr(quote, "size", None)
    return q if q is not None else None


def _feed_age():
    """Seconds since the 8501 export file was last written (None if unreadable).

    Survival measured against a cached file is survival of the CACHE, not of the book. Logging
    this per checkpoint is what lets the report separate the two later."""
    try:
        return round(time.time() - live_bridge.EXPORT.stat().st_mtime, 2)
    except Exception:
        return None


def _book_ages():
    """site -> seconds since that book's last SUCCESSFUL extract, straight from the export.

    Needed to tell a DEAD BOOK (no quote because nothing is being scraped) from a LIVE BOOK whose
    cell merely blinked. `Snapshot` does not carry it, so read the export we already depend on."""
    try:
        d = json.loads(live_bridge.EXPORT.read_text(encoding="utf-8"))
        return {k: (float(v) if v is not None else None)
                for k, v in (d.get("book_age") or {}).items()}
    except Exception:
        return {}


def _cur_prem(snap, book, side, line):
    """Current decimal odds of a specific premium leg in the live snapshot (None if pulled)."""
    for p in getattr(snap, "premiums", []) or []:
        if p.book == book and p.side == side and abs(p.line - line) < 0.01:
            return round(p.decimal, 3)
    return None


def _cur_sess(snap, book, side, line):
    """Current decimal odds of a specific session leg (rate -> 1 + rate/100; None if pulled)."""
    for s in getattr(snap, "sessions", []) or []:
        if s.book == book and s.side == side and abs(s.line - line) < 0.01:
            return round(1.0 + s.rate / 100.0, 3)
    return None


def _fillable(sizes, book, side, line, event):
    """Fillable-stake cap this leg's book publishes (live_sizes.json via size_matcher), or None.
    Fail-safe: any error / no feed / no match -> None (the honest 'unknown', never 'unlimited')."""
    if not size_matcher or not sizes:
        return None
    try:
        cap, _name = size_matcher.size_for_leg(book, side, line, event, sizes)
        return cap
    except Exception:
        return None


class ShadowExec:
    def __init__(self, stake=DEFAULT_STAKE, min_edge=0.0, net_edge=DEFAULT_NET, clock=time.time):
        self.stake = stake
        self.min_edge = min_edge
        self.net_edge = net_edge
        self.clock = clock                 # injectable for deterministic tests
        self.active: dict = {}             # key -> in-flight shadow order
        self.seen: dict = {}               # key -> last tick (ts) this arb was PRESENT in the feed
        self.n_detected = 0
        self.n_suppressed = 0              # re-opens blocked because the arb never actually left
        self.finalized  = 0
        self.abandoned  = 0
        self.surv_pos = {h: 0 for h in HORIZONS}   # survived with edge > 0
        self.surv_net = {h: 0 for h in HORIZONS}   # survived with edge >= net_edge
        self.checked  = {h: 0 for h in HORIZONS}
        _DIR.mkdir(parents=True, exist_ok=True)

    def poll(self) -> None:
        """One tick: detect, open shadow orders for new arbs, re-confirm the in-flight ones."""
        now  = self.clock()
        snap = live_bridge.get_snapshot()
        if snap is None or not match_started(getattr(snap, "score", ""),
                                             getattr(snap, "overs", "")):
            # Feed stale / match not live -> we can't confirm the in-flight orders. Log them as
            # ABANDONED rather than dropping them: silently discarding in-flight arbs is
            # survivorship bias (an arb that died with the feed would never appear as legged).
            for key in list(self.active):
                self._finalize(key, abandoned=True)
            return

        arbs = find_arbs_aligned(snap.premiums, snap.sessions, min_edge_pct=0.0)
        match = getattr(snap, "match", "") or ""
        cur = {_key(match, h): h for h in arbs if h.edge_pct > 0}
        # one read of the live size feed per tick (shared across every order opened this tick)
        sizes = size_matcher.load_sizes() if size_matcher else None
        feed_age = _feed_age()
        book_age = _book_ages()

        # 1) open a shadow order for each NEWLY-detected arb (the moment we'd decide to place)
        for key, h in cur.items():
            if key in self.active or h.edge_pct < self.min_edge:
                continue
            # An arb still standing from a previous order is the SAME opportunity, not a new one.
            # Without this, a quote pair that simply sits there is re-logged every ~3.35s (3s of
            # horizons + a poll) and its P&L counted once per re-log. Only a genuine absence of
            # REOPEN_GAP_S makes its return a fresh chance to place.
            last_seen = self.seen.get(key)
            if last_seen is not None and (now - last_seen) < REOPEN_GAP_S:
                self.n_suppressed += 1
                continue
            ss = h.stake_split(self.stake)
            self.active[key] = {
                # v2 = written by the deduped writer, with real per-checkpoint clocks and an
                # opposite-side unwind price. v1 rows (no "v") are the pre-fix log: a standing
                # arb was re-counted every ~3.35s, so their P&L is inflated. Never mix them.
                "v": 2,
                "t0": now, "match": match, "event": h.event, "kind": h.kind,
                "detected_edge": round(h.edge_pct, 3),
                "legs": {
                    # `size` = fillable stake the LIVE feed exposes for that leg at detection
                    # (None where the book publishes none — premium legs, and most session books;
                    # Peach exposes a per-market max cap). It's the liquidity ceiling on this arb.
                    "prem": {"book": h.premium.book, "side": h.premium.side,
                             "line": h.premium.line, "odds": round(h.premium.decimal, 3),
                             "size": _pick_size(_fillable(sizes, h.premium.book, h.premium.side,
                                                          h.premium.line, h.event),
                                                h.premium)},
                    "sess": {"book": h.session.book, "side": h.session.side,
                             "line": h.session.line, "rate": h.session.rate,
                             "odds": round(h.session.decimal, 3),
                             "size": _pick_size(_fillable(sizes, h.session.book, h.session.side,
                                                          h.session.line, h.event),
                                                h.session)},
                },
                "max_fillable": None,      # min(known leg sizes); set below if both known
                "stake": {"total": self.stake,
                          "prem": ss["premium_stake"], "sess": ss["session_stake"],
                          "lock_profit": ss["profit"], "profit_pct": ss["profit_pct"]},
                "surv": {},                # horizon(str) -> edge at that horizon (None = gone)
                "detected_at": round(now, 3),
                "feed_age_at_detect": feed_age,   # how stale the quotes already were when we "saw" them
                "last_seen": now,                 # updated while the arb stays present -> dwell
                "_done": set(),
                # Last tick at which each leg's own quote was present. Both are quoted right now
                # (that is what an arb IS), so seed them here; step 2 refreshes them every tick.
                "_prem_last": now,
                "_sess_last": now,
            }
            # liquidity ceiling: min of the two legs' known sizes; None if EITHER is unknown
            # (an unknown leg could be the binding cap, so we can't claim a fillable number).
            _pz = self.active[key]["legs"]["prem"]["size"]
            _sz = self.active[key]["legs"]["sess"]["size"]
            self.active[key]["max_fillable"] = (min(_pz, _sz)
                                                if (_pz is not None and _sz is not None) else None)
            self.n_detected += 1

        # 2) re-confirm every in-flight order at each horizon it has now reached
        for key, o in list(self.active.items()):
            if key in cur:
                o["last_seen"] = now
            elapsed = now - o["t0"]
            # Presence is sampled EVERY tick, not only at a horizon: a checkpoint that happens to
            # land on the one snapshot where a cell blinked would otherwise be indistinguishable
            # from the market having closed. Tracking last-seen per leg lets the checkpoint say
            # how long the quote has ACTUALLY been absent.
            pl, sl = o["legs"]["prem"], o["legs"]["sess"]
            if _cur_prem(snap, pl["book"], pl["side"], pl["line"]) is not None:
                o["_prem_last"] = now
            if _cur_sess(snap, sl["book"], sl["side"], sl["line"]) is not None:
                o["_sess_last"] = now
            for hz in HORIZONS:
                if hz in o["_done"] or elapsed < hz:
                    continue
                h_now = cur.get(key)
                edge_now = round(h_now.edge_pct, 3) if (h_now and h_now.edge_pct > 0) else None
                o["surv"][str(hz)] = edge_now
                # record each leg's ACTUAL price at this checkpoint so a failed-leg unwind
                # can be costed from real data (None = that quote was pulled entirely).
                _opp = "under" if pl["side"] == "over" else "over"
                _prem_gone = round(now - o["_prem_last"], 3)
                _sess_gone = round(now - o["_sess_last"], 3)
                o.setdefault("legs_now", {})[str(hz)] = {
                    "prem": _cur_prem(snap, pl["book"], pl["side"], pl["line"]),
                    "sess": _cur_sess(snap, sl["book"], sl["side"], sl["line"]),
                    # How long each leg's quote has been CONTINUOUSLY absent (0.0 = quoted now),
                    # plus its book's extract age. Together these separate the three cases a bare
                    # `None` price used to collapse into one: the market really closed
                    # (gone >= LEG_GONE_S on a fresh book), the cell blinked (gone < LEG_GONE_S),
                    # or the whole book died (book_age >= BOOK_FRESH_S). Only the first is a
                    # genuinely un-exitable naked leg; the other two are simply unmeasured.
                    "prem_gone_s": _prem_gone,
                    "sess_gone_s": _sess_gone,
                    "prem_book_age": book_age.get(pl["book"]),
                    "sess_book_age": book_age.get(sl["book"]),
                    "prem_state": ("quoted" if _prem_gone <= 0.0
                                   else "gone" if _prem_gone >= LEG_GONE_S else "blink"),
                    # The price you'd actually pay to GREEN UP a stranded premium leg: you must
                    # back the OPPOSITE side at the book's own margin-loaded quote. Unwinding at
                    # the same-side price (zero spread) books a legging loss of ~0, which is why
                    # legging looked free. None = no opposite quote -> naked hold.
                    "prem_opp": _cur_prem(snap, pl["book"], _opp, pl["line"]),
                    # Real elapsed time and feed staleness AT this checkpoint. `hz` is only the
                    # bucket we assigned; a stalled poll loop can stamp several horizons off one
                    # snapshot. Without these, survival can't be separated from scraper lag.
                    "at": round(now, 3),
                    "elapsed": round(elapsed, 3),
                    "feed_age": feed_age,
                }
                o["_done"].add(hz)
                self.checked[hz] += 1
                if edge_now is not None:
                    self.surv_pos[hz] += 1
                    if edge_now >= self.net_edge:
                        self.surv_net[hz] += 1
            if len(o["_done"]) == len(HORIZONS):
                self._finalize(key)

        # 3) remember which arbs were present THIS tick (after the open decision, so a first
        #    sighting still opens). This is what makes a standing arb one order, not many.
        for key in cur:
            self.seen[key] = now
        # keep `seen` bounded: an arb absent far longer than the re-open gap can be forgotten
        if len(self.seen) > 4096:
            cutoff = now - max(REOPEN_GAP_S * 10, 60.0)
            self.seen = {k: t for k, t in self.seen.items() if t >= cutoff}

    def _finalize(self, key, abandoned: bool = False) -> None:
        o = self.active.pop(key)
        o.pop("_done", None)
        o.pop("_prem_last", None)
        o.pop("_sess_last", None)
        # Seconds the arb stayed present WITHIN this order's observation window. Capped at the
        # last horizon by construction (the order closes there), so it is NOT total dwell — an
        # arb standing for a minute still reports 3.0. Total dwell would need tracking past
        # finalize; `suppressed_reopens` is the current proxy for persistence.
        o["present_s"] = round(o.get("last_seen", o["t0"]) - o["t0"], 2)
        o.pop("last_seen", None)
        if abandoned:
            # feed went stale / match ended before every horizon was checked
            o["abandoned"] = True
            self.abandoned += 1
        else:
            self.finalized += 1
        with _ORDERS.open("a", encoding="utf-8") as f:
            f.write(json.dumps(o, separators=(",", ":")) + "\n")
        self.write_stats()

    def write_stats(self) -> dict:
        def rate(d, h):
            return round(d[h] / self.checked[h] * 100, 1) if self.checked[h] else None
        stats = {
            "detected": self.n_detected, "finalized": self.finalized,
            "abandoned": self.abandoned,
            # re-opens blocked because the arb never actually left the book. Before the dedup
            # gate existed these were logged as separate orders and their P&L summed.
            "suppressed_reopens": self.n_suppressed,
            "in_flight": len(self.active),
            "stake_per_arb": self.stake, "net_edge_pct": self.net_edge,
            "survival_pos": {str(h): rate(self.surv_pos, h) for h in HORIZONS},   # edge > 0
            "survival_net": {str(h): rate(self.surv_net, h) for h in HORIZONS},   # >= net_edge
            "checked": {str(h): self.checked[h] for h in HORIZONS},
            "updated": self.clock(),
        }
        _STATS.write_text(json.dumps(stats, indent=2), encoding="utf-8")
        return stats

    def summary_line(self) -> str:
        s = self.write_stats()
        pos = "  ".join(f"{h}s:{s['survival_pos'][str(h)]}%" if s['survival_pos'][str(h)] is not None
                        else f"{h}s:—" for h in HORIZONS)
        net = "  ".join(f"{h}s:{s['survival_net'][str(h)]}%" if s['survival_net'][str(h)] is not None
                        else f"{h}s:—" for h in HORIZONS)
        return (f"detected={s['detected']} in-flight={s['in_flight']} "
                f"dedup-suppressed={s['suppressed_reopens']} | "
                f"survive(edge>0) {pos} | survive(>= {self.net_edge}%) {net}")


def watch(stake, min_edge, net_edge) -> None:
    ex = ShadowExec(stake=stake, min_edge=min_edge, net_edge=net_edge)
    print(f"[shadow] running — places NOTHING. stake/arb={stake}, net-edge>={net_edge}%. "
          f"logging -> {_ORDERS}")
    last_print = 0.0
    while True:
        ex.poll()
        now = time.time()
        if now - last_print >= 10:
            print(f"[shadow] {ex.summary_line()}")
            last_print = now
        time.sleep(POLL_S)


def report(net_edge=DEFAULT_NET) -> None:
    """Post-hoc analysis of the accumulated shadow orders — the survival curve that decides
    whether wiring real placement is worth it. Reads the durable log, so it works across runs."""
    if not _ORDERS.exists():
        print(f"[shadow] no orders logged yet at {_ORDERS}")
        return
    allo = [json.loads(l) for l in _ORDERS.read_text(encoding="utf-8").splitlines() if l.strip()]
    legacy = [o for o in allo if o.get("v", 1) < 2]
    orders = [o for o in allo if o.get("v", 1) >= 2 and not o.get("abandoned")]
    aband  = [o for o in allo if o.get("v", 1) >= 2 and o.get("abandoned")]
    if legacy:
        print(f"[shadow] IGNORING {len(legacy)} pre-dedup (v1) orders — a standing arb was "
              f"re-logged every ~3.35s there, so their P&L is inflated several-fold.")
    n = len(orders)
    if not n:
        print("[shadow] no v2 orders logged yet (run --watch during a live match)")
        return
    edges = sorted(o["detected_edge"] for o in orders)
    print(f"[shadow] report — {n} distinct arbs  ({_ORDERS})")
    if aband:
        print(f"  ({len(aband)} abandoned mid-flight when the feed went stale — excluded)")
    dw = sorted(o.get("present_s", 0.0) for o in orders)
    print(f"  present within the {max(HORIZONS):g}s observation window: "
          f"median {dw[n//2]:.1f}s   max {dw[-1]:.1f}s  (capped by that window, not total dwell)")
    print(f"  detected edge:  min {edges[0]:.2f}%   median {edges[n//2]:.2f}%   max {edges[-1]:.2f}%")
    print(f"  survival (still an arb at simulated click-time):")
    print(f"    {'horizon':>8} {'edge>0':>9} {'>='+format(net_edge,'g')+'%':>9} {'checked':>9}")
    for h in HORIZONS:
        hs = str(h)
        checked = sum(1 for o in orders if hs in o["surv"])
        pos = sum(1 for o in orders if o["surv"].get(hs) is not None)
        net = sum(1 for o in orders if (o["surv"].get(hs) or 0) >= net_edge)
        pr = f"{pos/checked*100:.0f}%" if checked else "—"
        nr = f"{net/checked*100:.0f}%" if checked else "—"
        print(f"    {h:>7}s {pr:>9} {nr:>9} {checked:>9}")
    at1 = [o for o in orders if (o["surv"].get("1.0") or 0) >= net_edge]
    # The locked profit of an arb is the stake-split's profit, NOT stake x edge% — edge_pct is
    # (1 - sum of implied probs), which understates the true locked return (1/sum - 1).
    would = sum(o["stake"].get("lock_profit", 0.0) for o in at1)
    print(f"  catchable & profitable @1s (edge >= {net_edge:g}%): {len(at1)}/{n}")
    print(f"  would-be lock profit if all caught @1s at logged stakes: {would:.0f}")
    print(f"  NOTE: gross, pre-commission, and assumes BOTH legs fill in full. "
          f"See exec_report.py for the sized/legged bottom line.")
    ages = [lg.get("feed_age") for o in orders for lg in (o.get("legs_now") or {}).values()
            if lg.get("feed_age") is not None]
    if ages:
        ages.sort()
        print(f"  feed age at checkpoints: median {ages[len(ages)//2]:.1f}s   max {ages[-1]:.1f}s "
              f"(survival is measured against this cache, not the book)")
    surv1 = [o for o in orders if o["surv"].get("1.0") is not None]
    if surv1:
        dd = sum(o["detected_edge"] for o in surv1) / len(surv1)
        d1 = sum(o["surv"]["1.0"] for o in surv1) / len(surv1)
        print(f"  edge decay (survivors): detected {dd:.2f}% -> @1s {d1:.2f}%")


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description="Shadow auto-execution (places nothing).")
    ap.add_argument("--watch", action="store_true", help="poll continuously")
    ap.add_argument("--report", action="store_true", help="analyze the accumulated shadow log")
    ap.add_argument("--stake", type=float, default=DEFAULT_STAKE,
                    help="total capital it would deploy per arb")
    ap.add_argument("--min-edge", type=float, default=0.0,
                    help="only shadow arbs whose detected edge%% is >= this")
    ap.add_argument("--net-edge", type=float, default=DEFAULT_NET,
                    help="edge%% a survivor must still clear to count as profitable (commission)")
    args = ap.parse_args()
    if args.report:
        report(args.net_edge)
    elif args.watch:
        watch(args.stake, args.min_edge, args.net_edge)
    else:
        ex = ShadowExec(stake=args.stake, min_edge=args.min_edge, net_edge=args.net_edge)
        ex.poll()
        print(ex.summary_line())
