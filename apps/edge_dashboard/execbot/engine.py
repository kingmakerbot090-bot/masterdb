"""ExecBot — the auto-fire execution loop. DRY-RUN by default; LIVE only when armed.

Flow per confirmed arb:
  1. rails.check() -> ALLOW (with an approved, liquidity-capped stake) or BLOCK.
  2. Place the PREMIUM leg first — it is the fleeting, mispriced edge; securing it is the point.
  3. Place the SESSION leg.
  4. If the session leg fails, the position is LEGGED (a naked premium bet). Immediately HEDGE-EXIT:
     lay the opposite side at its captured price, turning a possible full-stake loss into the spread.

Everything is logged to state/execbot_orders.jsonl as an audit trail. In dry-run every place()
returns "would place" without sending, so the whole loop — including the in-flight accounting and
the hedge-exit branch — is exercised with zero money.

First target: arbs whose BOTH legs are on SkyExch (premium + session, one platform, one login).
Arbs with a leg on a book we have no placer for are logged and skipped, not attempted.
"""
from __future__ import annotations

import json
import os
import re
import time
from pathlib import Path

from hedge_engine import find_arbs_aligned, match_started
import live_bridge

try:
    import size_matcher
except Exception:                                  # pragma: no cover
    size_matcher = None

from . import rails
from . import resolve as _resolve
from . import ui_placer  # noqa: F401 — importing registers the Peach/Tom UI placers in the registry
from .placer import PlaceIntent, SkyExchPlacer, make_placer, book_ready

try:
    from cricketlib.paths import STATE, LIVE
except Exception:                                  # pragma: no cover
    STATE = Path(__file__).resolve().parents[4] / "state"
    LIVE = Path(__file__).resolve().parents[4] / "data" / "live"

_ORDERS = STATE / "execbot_orders.jsonl"
_EVENT_MAP = LIVE / "live_event_map.json"          # {normalised match name -> betfair eventId}
POLL_S = 0.5


def _is_ui_book(book: str) -> bool:
    """True if this book is placed by driving its page UI (limits validated on the slip at placement,
    not from the size feed) — its leg is exempt from the feed-size rail. Checks the registered placer
    class so it stays correct as UI placers are added."""
    from .placer import _REGISTRY
    from .ui_placer import PageUiPlacer
    cls = _REGISTRY.get((book or "").replace("(Prem)", "").strip())
    return bool(cls and isinstance(cls, type) and issubclass(cls, PageUiPlacer))


def _norm_name(name: str) -> str:
    return re.sub(r"\s+", " ", (name or "").strip().lower())


def _event_id_for(match: str) -> str | None:
    """Betfair eventId for a match, from the map size_feed maintains. This is the ONE id the live
    session needs that the odds export doesn't carry; everything else resolves from it live."""
    try:
        m = json.loads(_EVENT_MAP.read_text(encoding="utf-8"))
    except Exception:
        return None
    want = _norm_name(match)
    if want in m:
        v = m[want]
        return str(v.get("eventId") if isinstance(v, dict) else v)
    for k, v in m.items():                          # loose contains-match (export name vs map name)
        if want and (want in k or k in want):
            return str(v.get("eventId") if isinstance(v, dict) else v)
    return None


def _key(match, h):
    return (match, h.event, h.kind, h.premium.side, round(h.premium.line, 1),
            h.session.book, h.session.side, round(h.session.line, 1))


def _leg_limits(sizes, book, side, line, event):
    """The leg's CURRENT published (min, max) stake bounds, converted to INR. The book publishes them
    in its OWN points and they are DYNAMIC (change prematch->in-play, per market), so we read them
    fresh each tick and scale to rupees before the rails (which work in INR) compare them to a stake.
    (None, None) when unmatched or the book's points scale is unknown (rails then refuse the leg)."""
    if not size_matcher or not sizes:
        return None, None
    try:
        lo, hi, _ = size_matcher.limits_for_leg(book, side, line, event, sizes)
    except Exception:
        return None, None
    from .points import inr_for_points
    return inr_for_points(book, lo), inr_for_points(book, hi)


def _cur_prem_opp(snap, book, over_or_under, line):
    """Opposite-side premium price, for the hedge-exit if the session leg fails."""
    opp = "under" if over_or_under == "over" else "over"
    for p in getattr(snap, "premiums", []) or []:
        if p.book == book and p.side == opp and abs(p.line - line) < 0.01:
            return opp, round(p.decimal, 3)
    return opp, None


class ExecBot:
    def __init__(self, cfg: rails.RailConfig | None = None, clock=time.time):
        self.cfg = cfg or rails.RailConfig()
        self.state = rails.RailState()
        self.clock = clock
        self.seen: dict = {}                 # key -> first-seen ts this presence spell (for present_s)
        self.last_present: dict = {}         # key -> last tick present (to reset presence on absence)
        self.live = None                     # SkyExchLiveSession (auth page: DOM resolve + POST), lazy
        self.live_match: str | None = None   # match the current session is locked on
        self.peach = None                    # PeachLiveSession (CDP tab, UI placement), lazy
        self.tom = None                      # TomLiveSession (browser page for the Cloudflare API), lazy
        self.placed_count = 0                # REAL arbs placed (both legs accepted); the one-shot gate
        STATE.mkdir(parents=True, exist_ok=True)

    # ── authenticated live session (LIVE or explicit resolve-mode only) ────────
    def _want_live_session(self) -> bool:
        # Built only when we intend to hit SkyExch for real: armed LIVE, or a guarded dry-run that
        # asked to resolve/build against live ids (EXECBOT_RESOLVE=1). A plain dry-run never opens a
        # browser — it just describes intents.
        return rails.resolved_mode() == rails.LIVE or os.environ.get("EXECBOT_RESOLVE") == "1"

    def _ensure_live_session(self, match: str):
        if not self._want_live_session():
            return None
        if self.live is not None and self.live_match == match:
            return self.live
        if self.live is not None:                    # match changed — drop the old page
            try: self.live.close()
            except Exception: pass
            self.live = None; self.live_match = None
        eid = _event_id_for(match)
        if not eid:
            self._log({"event": "live_session", "status": "no_eid", "match": match})
            return None
        try:
            from .session import SkyExchLiveSession
            self.live = SkyExchLiveSession(eid, match)
            self.live_match = match
            self._log({"event": "live_session", "status": "ready", "match": match,
                       "eid": eid, "url": self.live.url})
        except Exception as e:
            self.live = None
            self._log({"event": "live_session", "status": "failed", "match": match, "err": repr(e)})
        return self.live

    def _resolver(self, session, betfair_eid):
        """A callable(intent) -> placement ids. Premium reads the live DOM through the session;
        session (fancy) resolves over REST. None for a leg means 'do not place it'."""
        def resolve_ids(intent):
            if intent.market_type == "premium":
                return session.resolve_premium(intent.line, intent.side)
            return _resolve.resolve_fancy(betfair_eid, intent.line, intent.side, intent.event)
        return resolve_ids

    def _ensure_peach_session(self):
        """The CDP-attached Peach page (UI placement). Only when we mean to place for real; never
        navigates (WAF) so it can only place on whatever match the keep-alive tab currently shows."""
        if not self._want_live_session():
            return None
        if self.peach is not None:
            return self.peach
        from .peach_session import PeachLiveSession
        if not PeachLiveSession.cdp_up():
            self._log({"event": "peach_session", "status": "cdp_down"})
            return None
        try:
            self.peach = PeachLiveSession()
            self._log({"event": "peach_session", "status": "ready", "slug": self.peach.match_slug()})
        except Exception as e:
            self.peach = None
            self._log({"event": "peach_session", "status": "failed", "err": repr(e)})
        return self.peach

    def _ensure_tom_session(self):
        """The authenticated Tom browser page (needed because betapi is Cloudflare-gated). Lazy, LIVE
        or resolve-mode only."""
        if not self._want_live_session():
            return None
        if self.tom is not None:
            return self.tom
        from .tom_session import TomLiveSession
        try:
            self.tom = TomLiveSession()
            self._log({"event": "tom_session", "status": "ready" if self.tom.token else "no_token"})
        except Exception as e:
            self.tom = None
            self._log({"event": "tom_session", "status": "failed", "err": repr(e)})
        return self.tom

    def _placer_for(self, book: str, dry: bool, sky_session, betfair_eid):
        """Route a leg's book to its placer. SkyExch -> API placer (browser session for the premium
        selectionId + POST). Peach -> UI placer driving the CDP page. TomExch -> Betfair-style API via
        an authenticated browser session + oddsapi catalogue resolver. Falls back to the registry stub
        (describe-only) when the needed live session isn't available."""
        b = (book or "").replace("(Prem)", "").strip()
        if b == "SkyExch":
            if sky_session is not None and betfair_eid:
                return SkyExchPlacer(dry_run=dry, session=sky_session,
                                     resolve_ids=self._resolver(sky_session, betfair_eid))
            return make_placer(book, dry_run=dry)
        if b == "Peach":
            peach = self._ensure_peach_session()
            if peach is not None:
                return ui_placer.PeachUiPlacer(dry_run=dry, page_provider=peach.page,
                                               runner=peach.run, screenshot_dir=str(STATE))
            return make_placer(book, dry_run=dry)
        if b == "TomExch":
            from .placer import TomExchPlacer
            tom = self._ensure_tom_session()
            if tom is not None and tom.token and betfair_eid:
                res = lambda intent: _resolve.resolve_tom(betfair_eid, intent.side, intent.line, intent.event)
                return TomExchPlacer(dry_run=dry, token=tom.token, session=tom,
                                     resolve_ids=res, event_id=betfair_eid)
            return make_placer(book, dry_run=dry)
        return make_placer(book, dry_run=dry)

    def _make_placers(self, h, dry: bool, session, betfair_eid):
        """(premium placer, session placer), each routed to the right book's placer."""
        return (self._placer_for(h.premium.book, dry, session, betfair_eid),
                self._placer_for(h.session.book, dry, session, betfair_eid))

    # ── audit log ────────────────────────────────────────────────────────────
    def _log(self, rec: dict):
        rec["ts"] = round(self.clock(), 3)
        with _ORDERS.open("a", encoding="utf-8") as f:
            f.write(json.dumps(rec, separators=(",", ":")) + "\n")

    def _placeable(self, h) -> str | None:
        """Reason this arb can't be placed yet, or None if BOTH legs are on a ready book. A book is
        ready only once its placement API is captured (book_ready); Tom/Peach route + describe but
        refuse live until then, so an arb with a leg on them is surfaced as a skip, not attempted."""
        for book in (h.premium.book, h.session.book):
            if not book_ready(book):
                return f"leg on {book} (placement API not captured — run its execbot.capture)"
        return None

    # ── one tick ───────────────────────────────────────────────────────────────
    def poll(self):
        now = self.clock()
        if rails.kill_engaged():
            return
        snap = live_bridge.get_snapshot()
        if snap is None or not match_started(getattr(snap, "score", ""), getattr(snap, "overs", "")):
            self.seen.clear(); self.last_present.clear()
            return

        arbs = [h for h in find_arbs_aligned(snap.premiums, snap.sessions, min_edge_pct=0.0)
                if h.edge_pct > 0]
        match = getattr(snap, "match", "") or ""
        sizes = size_matcher.load_sizes() if size_matcher else None
        cur_keys = set()

        for h in arbs:
            k = _key(match, h)
            cur_keys.add(k)
            # presence tracking -> present_s (rails require min_present_s)
            if k not in self.seen:
                self.seen[k] = now
            self.last_present[k] = now
            present_s = now - self.seen[k]

            unsupported = self._placeable(h)

            # resolve each leg's CURRENT (min, max) stake bounds (INR) for the rails + stake cap
            p_min, ps = _leg_limits(sizes, h.premium.book, h.premium.side, h.premium.line, h.event)
            s_min, ss = _leg_limits(sizes, h.session.book, h.session.side, h.session.line, h.event)
            prem_leg = {"book": h.premium.book, "side": h.premium.side, "line": h.premium.line,
                        "odds": round(h.premium.decimal, 3), "size": ps, "min": p_min,
                        "ui_validated": _is_ui_book(h.premium.book)}
            sess_leg = {"book": h.session.book, "side": h.session.side, "line": h.session.line,
                        "rate": h.session.rate, "odds": round(h.session.decimal, 3), "size": ss,
                        "min": s_min, "ui_validated": _is_ui_book(h.session.book)}
            split = h.stake_split(self.cfg.stake_per_arb)

            v = rails.check(k, present_s, prem_leg, sess_leg, h.edge_pct, split, self.cfg, self.state, now)
            if unsupported and v.ok:
                # rails would allow, but we can't place it — record as skipped (not a rail block)
                self._log({"event": "skip", "key_event": h.event, "reason": unsupported,
                           "edge": round(h.edge_pct, 3), "mode": v.mode})
                continue
            if not v.ok:
                continue

            self._execute(snap, h, prem_leg, sess_leg, split, v, now)

        # presence reset: forget a key once it has been absent longer than the reopen gap, so its
        # next appearance starts a fresh presence spell (mirrors the dedup rail).
        for k in [k for k, t in self.last_present.items()
                  if k not in cur_keys and (now - t) > self.cfg.reopen_gap_s]:
            self.seen.pop(k, None); self.last_present.pop(k, None)

    # ── place both legs, hedge-exit on a legged session ─────────────────────────
    def _execute(self, snap, h, prem_leg, sess_leg, split, v, now):
        mode = v.mode
        prem_stake = v.stake
        # Use the EXACT session stake the rails vetted against the book min/max — re-deriving it here
        # (as before) could drift by a paisa and trip a book-side min/max rejection on the fast leg
        # after the premium already matched (i.e. legging). Fall back to the ratio only if absent.
        sess_stake = v.sess_stake or round(
            split.get("session_stake", 0.0) * (prem_stake / max(split.get("premium_stake", 1.0), 1e-9)), 2)
        dry = (mode == rails.DRY_RUN)

        prem_intent = PlaceIntent(
            book=h.premium.book, market_type="premium", event=h.event, market_id=None,
            selection=None, side=h.premium.side, line=h.premium.line,
            odds=round(h.premium.decimal, 3), rate=None, stake=prem_stake)
        sess_intent = PlaceIntent(
            book=h.session.book, market_type="session", event=h.event, market_id=None,
            selection=None, side=h.session.side, line=h.session.line,
            odds=round(h.session.decimal, 3), rate=h.session.rate, stake=sess_stake)

        # One authenticated page serves both legs: DOM-resolve the premium selectionId AND POST both.
        match = getattr(snap, "match", "") or ""
        session = self._ensure_live_session(match)
        betfair_eid = _event_id_for(match) if session is not None else None
        prem_placer, sess_placer = self._make_placers(h, dry, session, betfair_eid)

        base = {"event": h.event, "kind": h.kind, "edge": round(h.edge_pct, 3), "mode": mode,
                "prem_stake": prem_stake, "sess_stake": sess_stake}

        # commit exposure before the premium goes out (it is the leg that can be left naked).
        # in_flight is always paired with a release on every exit path (nets to zero, harmless in
        # dry-run); but only a REAL attempt consumes the session bet-cap, else a long dry-run/RESOLVE
        # session would self-block at max_bets_per_session. last_placed (dedup) is set either way.
        self.state.in_flight += prem_stake
        if not dry:
            self.state.bets_this_session += 1
        self.state.last_placed[_key(match, h)] = now      # `match` already coerces None->"" (dedup key)

        # QUEUE-AWARE ORDERING (from live measurement 2026-07-12): the PREMIUM leg is the slow one
        # (~9s, synchronous POST) AND the only one that can be accepted-but-UNMATCHED (order book);
        # the session leg is fast + always fills (bookmaker). So place premium FIRST and BLOCK on its
        # ~9s response; only fire the session leg once premium is confirmed MATCHED. If premium is
        # unmatched, we do NOT place the session leg — that would hedge a position we don't hold.
        r_prem = prem_placer.place(prem_intent)          # blocks ~9s for a real Sky premium leg
        if not r_prem.ok:
            if getattr(r_prem, "uncertain", False):
                # A timeout/error AFTER the POST left — the premium MAY be live server-side. This is a
                # possibly-naked real-money position, so HALT THE BOT (engage the kill switch) for
                # manual verification. Holding in_flight alone is NOT enough: the same standing arb
                # re-qualifies after reopen_gap_s and could stack several naked premiums before the
                # exposure cap bites. A human must confirm/clear the position and remove the kill file.
                try:
                    rails._KILL_FILE.write_text("halted: premium_UNCERTAIN — a premium POST may be "
                                                "live; verify the position, then delete this file")
                except Exception:
                    pass
                self._log({**base, "event_type": "premium_UNCERTAIN",
                           "detail": "premium send timed out/errored — MAY BE LIVE; KILL SWITCH engaged; "
                                     "verify position manually; session NOT placed; exposure held",
                           "prem": r_prem.reason, "prem_ms": r_prem.latency_ms})
                return
            self.state.in_flight -= prem_stake
            self._log({**base, "event_type": "premium_failed", "detail": r_prem.reason,
                       "prem_req": _built_req(r_prem), "prem_ms": r_prem.latency_ms})
            return
        if r_prem.matched is False:                      # accepted but sitting UNMATCHED on the book
            self.state.in_flight -= prem_stake
            self._log({**base, "event_type": "premium_unmatched",
                       "detail": "premium accepted but unmatched — session NOT placed (no one-legging)",
                       "prem": r_prem.reason, "prem_ms": r_prem.latency_ms,
                       "todo": "cancel the unmatched premium order"})
            return

        r_sess = sess_placer.place(sess_intent)
        if r_sess.ok:
            self.state.in_flight -= prem_stake                  # both legs secured -> locked
            if not dry:
                self.placed_count += 1                          # a REAL locked arb — feeds --stop-after
            # prem_req/sess_req carry the ACTUAL built payloads (selectionId, marketId, stake). In a
            # guarded dry-run these are the artifact to eyeball before arming; live, they are the
            # exact bytes that went out.
            self._log({**base, "event_type": ("ARB_BUILT" if dry else "ARB_PLACED"),
                       "prem": r_prem.reason, "sess": r_sess.reason,
                       "prem_ms": r_prem.latency_ms, "sess_ms": r_sess.latency_ms,
                       "prem_matched": r_prem.matched, "sess_matched": r_sess.matched,
                       "prem_req": _built_req(r_prem), "sess_req": _built_req(r_sess)})
            return

        # LEGGED — session failed. Hedge-exit the premium at the opposite side immediately.
        opp_side, opp_odds = _cur_prem_opp(snap, h.premium.book, h.premium.side, h.premium.line)
        hedge = PlaceIntent(
            book=h.premium.book, market_type="premium", event=h.event, market_id=None,
            selection=None, side=opp_side, line=h.premium.line,
            odds=(opp_odds if opp_odds else 0.0), rate=None,
            stake=(round(prem_stake * r_prem_odds(h) / opp_odds, 2) if opp_odds else prem_stake))
        r_hedge = prem_placer.hedge_exit(hedge) if opp_odds else None
        self.state.in_flight -= prem_stake
        self._log({**base, "event_type": "LEGGED",
                   "sess_fail": r_sess.reason,
                   "hedge": (r_hedge.reason if r_hedge else "no opposite quote — NAKED HOLD"),
                   "hedge_odds": opp_odds})

    # engine stats for a heartbeat line
    def stats(self) -> dict:
        return {"bets": self.state.bets_this_session, "in_flight": round(self.state.in_flight, 2),
                "mode": rails.resolved_mode()}


def r_prem_odds(h):
    return round(h.premium.decimal, 3)


def _built_req(res):
    """The built placement payload out of a PlaceResult, for the audit log. Dry-run stashes it under
    raw['built_request']; a live send stashes the endpoint reply under raw['place']."""
    raw = getattr(res, "raw", None) or {}
    return raw.get("built_request") or raw.get("place")
