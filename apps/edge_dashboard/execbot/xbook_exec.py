"""Execute a cross-book SESSION-vs-SESSION arb (the type xbook_scan finds) for real.

Reuses ExecBot's proven plumbing — placer construction (_placer_for), the authenticated Sky/Peach
sessions, points conversion, rails state/kill-switch — so nothing here re-implements placement. What's
new is the ORCHESTRATION for two session legs, whose legging profile differs from premium-vs-session.

SHAPE we require: exactly ONE SkyExch leg (fancy: ~5s async, uncertain, can time out) and ONE Peach
leg (instant bookmaker fill via the pinned keep-alive tab). Any other pairing is refused — that keeps
the "place the slow uncertain leg first, the instant leg only after it confirms" invariant valid and
means the second leg always fills-or-rejects instantly (no slow second-leg legging window).

SAFETY MODEL (hardened after an adversarial review, 2026-07-12):
  * ARMING IS REAL. A live send needs BOTH the constructor's live intent AND rails.resolved_mode()==LIVE
    (state/execbot_ARMED + EXECBOT_LIVE=1). The arm file is a hard gate, not advisory: unarmed => every
    placer is dry no matter how the executor was built.
  * RAILS CAPS APPLY. Every attempt is gated on the kill switch, the edge floor, a persistence window
    (min_present_s — kills 1-tick misscrapes), a per-candidate reopen gap, the session bet-cap, an
    aggregate in-flight exposure cap, and each book's minimum stake. Sky in-flight is tracked and
    released on every exit path.
  * COMMIT AT FRESH PRICES. The Sky fancy POST fills at accept-any-odds and has NO built-in price guard.
    So right before committing we re-scan the LIVE feed and REBUILD both legs' prices+stakes from that
    fresh candidate (not the stale scan), and abort unless it still clears the floor; we re-check once
    more after Sky matches, before the Peach leg.
  * MATCH ALIGNMENT. Peach places only on the match its keep-alive tab shows (never navigates — WAF).
    We compare the tab's eventId to the target match's and refuse a mismatch, so a Sky leg on match A
    can never be paired with a Peach leg on match B.
  * LEGGED => HALT. If Sky matched but the Peach leg fails, we do NOT auto-hedge (a mis-sized session
    hedge can lose more than it saves). We engage the kill switch and log a NAKED HOLD with the exact
    position for a human to flatten. Bounded to the leg stake — why the test stake is tiny. (A correct
    auto-flatten is future work.)

Sizing EQUALISES the return so either outcome nets the same: stake_no*no_dec == stake_yes*yes_dec.
"""
from __future__ import annotations

import json
import time
from pathlib import Path

import live_bridge
from . import rails
from .engine import ExecBot, _event_id_for
from .placer import PlaceIntent
from .points import points_for_inr
from .xbook_scan import scan, candidate_key, XCandidate, norm_market

try:
    from cricketlib.paths import STATE
except Exception:                                  # pragma: no cover
    STATE = Path(__file__).resolve().parents[4] / "state"

_LOG = STATE / "xbook_orders.jsonl"

# Conservative per-book minimum stake (INR) for the SECOND (session) leg to clear its slip minimum.
# A sub-min leg would be rejected AFTER the Sky leg matched = guaranteed legging, so we refuse up
# front. Peach min = 100 points x ₹0.25 = ₹25; Sky fancy min is small but we keep a safe floor.
_BOOK_MIN_INR = {"Peach": 25.0, "SkyExch": 10.0}


class XBookExecutor:
    def __init__(self, dry_run: bool = True, total_stake_inr: float = 200.0,
                 min_edge_pct: float = 1.0, reopen_gap_s: float = 20.0,
                 min_present_s: float = 2.0, cfg=None):
        self.bot = ExecBot(cfg)                    # reuse sessions + placer routing + rails state/caps
        self.want_live = not dry_run               # constructor INTENT; the arm file is the real gate
        self.total = total_stake_inr
        self.min_edge = min_edge_pct
        self.reopen_gap = reopen_gap_s
        self.min_present_s = min_present_s
        self.last_placed: dict = {}
        self.seen: dict = {}                       # key -> first-seen ts this presence spell
        self.locked = 0
        STATE.mkdir(parents=True, exist_ok=True)

    def _log(self, rec: dict):
        rec["ts"] = round(time.time(), 1)
        with _LOG.open("a", encoding="utf-8") as f:
            f.write(json.dumps(rec, separators=(",", ":")) + "\n")

    # ── presence tracking (persistence gate) ──────────────────────────────────
    def note_presence(self, keys, now: float | None = None):
        """Call once per scan with the keys present THIS tick. Sets each key's first-seen time and
        forgets keys that vanished (so a returning arb must re-persist)."""
        now = time.time() if now is None else now
        keys = set(keys)
        for k in keys:
            self.seen.setdefault(k, now)
        for k in [k for k in self.seen if k not in keys]:
            del self.seen[k]

    def present_s(self, key: str, now: float | None = None) -> float:
        now = time.time() if now is None else now
        return now - self.seen.get(key, now)

    # equalise the two legs so either outcome returns the same amount
    def sizes(self, c: XCandidate) -> tuple[float, float]:
        stake_no = self.total / (1.0 + c.no_dec / c.yes_dec)
        return round(stake_no, 2), round(self.total - stake_no, 2)

    @staticmethod
    def _intent(book, event, side, line, dec, stake) -> PlaceIntent:
        return PlaceIntent(book=book, market_type="session", event=event, market_id=None,
                           selection=None, side=side, line=line, odds=round(dec, 3),
                           rate=round((dec - 1.0) * 100.0, 2), stake=stake)

    def _fresh_edge(self, market: str) -> XCandidate | None:
        """Re-scan the LIVE feed; return the fresh best arb for the SAME MARKET (by signature) if it
        still clears the floor. Match on the market signature, NOT the full candidate_key — the key
        encodes leg direction (no_book>yes_book), which flips on a tiny price move even while the arb
        still exists, spuriously reporting 'edge gone'. We re-derive the (possibly flipped) legs here."""
        snap = live_bridge.get_snapshot()
        if not snap:
            return None
        for x in scan(snap.sessions, min_edge_pct=self.min_edge):
            if x.market == market:
                return x
        return None

    def _cap_to_liquidity(self, c: XCandidate, stake_no, stake_yes) -> tuple[float, float]:
        """Scale BOTH legs down (keeping the equalisation ratio) so neither exceeds its published max
        stake. c.no_size/yes_size are INR caps (the market's Max limit). A leg with no published cap
        (None) doesn't constrain. Never stake past a leg's max = the book would reject or partial-fill."""
        scale = 1.0
        if c.no_size and stake_no > 0:
            scale = min(scale, c.no_size / stake_no)
        if c.yes_size and stake_yes > 0:
            scale = min(scale, c.yes_size / stake_yes)
        if scale < 1.0:
            return round(stake_no * scale, 2), round(stake_yes * scale, 2)
        return stake_no, stake_yes

    def _stakes_ok(self, c: XCandidate, stake_no, stake_yes) -> str | None:
        """None if both legs are expressible in points AND clear their book minimum; else a reason."""
        for book, stake in ((c.no_book, stake_no), (c.yes_book, stake_yes)):
            if points_for_inr(book, stake) is None:
                return f"{book}: stake not expressible in points"
            floor = _BOOK_MIN_INR.get(book, 1.0)
            if stake < floor:
                return f"{book}: ₹{stake:.2f} < book min ₹{floor:.2f}"
        return None

    def execute(self, c: XCandidate, match: str, present_s: float | None = None,
                sky_eid: str | None = None, peach_eid: str | None = None) -> dict:
        # sky_eid: the match's Sky/Betfair eventId for resolving the Sky fancy leg. None (single-match)
        # falls back to the feed's event map. peach_eid: the match's PEACH game id, for the alignment
        # check (Peach and Sky use DIFFERENT id systems — comparing a Peach tab's id to the Sky eid
        # always mismatches). None => single-match: just require a peach session (keep-alive tab is the
        # active match by assumption). Peach's tab is bound via self.bot.peach (set per-match by caller).
        ckey = candidate_key(c)                # bare — matches a fresh re-scan of THIS match
        key = f"{match}|{ckey}"                 # match-namespaced — presence + dedup (two matches can
                                                # share a market signature, e.g. 'over_total|ov50|t0')
        mode = rails.resolved_mode()
        live = self.want_live and mode == rails.LIVE          # BOTH must agree to send real money
        dry = not live
        st, cfg = self.bot.state, self.bot.cfg
        base = {"market": c.market, "match": match, "edge": c.edge_pct, "no_book": c.no_book,
                "yes_book": c.yes_book, "mode": mode, "live": live}
        now = time.time()
        ps = self.present_s(key, now) if present_s is None else present_s

        # ── gates (cheap -> expensive) ────────────────────────────────────────
        if c.edge_pct < self.min_edge:
            return {**base, "event_type": "below_floor"}
        if rails.kill_engaged():
            return {**base, "event_type": "killed"}
        if ps < self.min_present_s:
            return {**base, "event_type": "not_persisted", "present_s": round(ps, 1)}
        if now - self.last_placed.get(key, 0) < self.reopen_gap:
            return {**base, "event_type": "reopen_gap"}
        if st.bets_this_session >= cfg.max_bets_per_session:
            return {**base, "event_type": "session_cap"}

        # SHAPE: exactly one Sky leg + one Peach leg (keeps slow-first / instant-second valid)
        books = {c.no_book, c.yes_book}
        if books != {"SkyExch", "Peach"}:
            rec = {**base, "event_type": "wrong_shape", "detail": f"need Sky+Peach, got {sorted(books)}"}
            self._log(rec); return rec
        sky_side = "no" if c.no_book == "SkyExch" else "yes"

        stake_no, stake_yes = self._cap_to_liquidity(c, *self.sizes(c))
        bad = self._stakes_ok(c, stake_no, stake_yes)
        if bad:
            rec = {**base, "event_type": "stake_reject", "detail": bad}
            self._log(rec); return rec

        # EXPOSURE cap: the Sky leg is the one left exposed until Peach fills.
        sky_stake = stake_no if sky_side == "no" else stake_yes
        if st.in_flight + sky_stake > cfg.max_in_flight:
            rec = {**base, "event_type": "exposure_cap",
                   "detail": f"in_flight ₹{st.in_flight:.0f}+₹{sky_stake:.0f} > ₹{cfg.max_in_flight:.0f}"}
            self._log(rec); return rec

        session = self.bot._ensure_live_session(match)
        eid = sky_eid or _event_id_for(match)

        # MATCH ALIGNMENT: Peach places only on the tab it's bound to. Verify that tab's PEACH game id
        # equals this match's peach_eid before placing anything (else a Sky leg on A pairs with Peach B).
        # Compare against the PEACH id, never the Sky/Betfair eid — they are different id systems.
        if live:
            peach = self.bot._ensure_peach_session()
            if peach is None:
                rec = {**base, "event_type": "no_peach_session"}
                self._log(rec); return rec
            slug = (peach.match_slug() or "")
            tab_eid = slug.split("/")[-1] if slug else ""
            if peach_eid and tab_eid != str(peach_eid):
                rec = {**base, "event_type": "match_misaligned",
                       "detail": f"peach tab eid={tab_eid!r} != peach_eid={peach_eid!r}"}
                self._log(rec); return rec
            if not tab_eid:
                rec = {**base, "event_type": "no_peach_tab", "detail": "peach session not on a match tab"}
                self._log(rec); return rec

        # RE-VALIDATE at fresh prices and REBUILD from the fresh candidate (commit at fresh, not stale).
        fresh = self._fresh_edge(c.market)
        if fresh is None:
            rec = {**base, "event_type": "edge_gone_pre"}
            self._log(rec); return rec
        c = fresh
        stake_no, stake_yes = self._cap_to_liquidity(c, *self.sizes(c))
        if self._stakes_ok(c, stake_no, stake_yes):
            rec = {**base, "event_type": "stake_reject_fresh"}
            self._log(rec); return rec

        no_placer = self.bot._placer_for(c.no_book, dry, session, eid)
        yes_placer = self.bot._placer_for(c.yes_book, dry, session, eid)
        no_intent = self._intent(c.no_book, c.no_event, "no", c.no_line, c.no_dec, stake_no)
        yes_intent = self._intent(c.yes_book, c.yes_event, "yes", c.yes_line, c.yes_dec, stake_yes)
        legs = {"no": (no_placer, no_intent), "yes": (yes_placer, yes_intent)}
        first_side = sky_side                                  # Sky first
        second_side = "yes" if first_side == "no" else "no"
        first_placer, first_intent = legs[first_side]
        second_placer, second_intent = legs[second_side]
        sky_stake = first_intent.stake

        # ── commit ────────────────────────────────────────────────────────────
        self.last_placed[key] = now
        st.in_flight += sky_stake
        if live:
            st.bets_this_session += 1
        try:
            r1 = first_placer.place(first_intent)             # SKY leg first (~5s)
            if not r1.ok:
                if getattr(r1, "uncertain", False):
                    if live:                                  # only a REAL send can leave a live position
                        self._engage_kill("xbook Sky leg UNCERTAIN — a fancy POST may be live; verify then delete")
                    rec = {**base, "event_type": "sky_UNCERTAIN", "detail": r1.reason}
                    self._log(rec); return rec              # in_flight intentionally HELD (position may exist)
                st.in_flight -= sky_stake
                rec = {**base, "event_type": "sky_failed", "detail": r1.reason}
                self._log(rec); return rec
            if r1.matched is False:                           # fancy is a bookmaker fill; guard anyway
                st.in_flight -= sky_stake
                rec = {**base, "event_type": "sky_unmatched", "detail": r1.reason}
                self._log(rec); return rec

            # Sky secured. Re-check the edge once more; only fire the instant Peach leg if it still holds.
            if self._fresh_edge(c.market) is None:
                return self._legged(base, "edge collapsed after Sky matched", first_intent, r1, sky_stake, live)

            r2 = second_placer.place(second_intent)          # PEACH leg (instant; ok => matched)
            if r2.ok:
                st.in_flight -= sky_stake
                if live:
                    self.locked += 1
                rec = {**base, "event_type": ("XARB_BUILT" if dry else "XARB_LOCKED"),
                       "stake_no": stake_no, "stake_yes": stake_yes,
                       "sky": r1.reason, "peach": r2.reason,
                       "sky_matched": r1.matched, "peach_matched": r2.matched,
                       "sky_ms": r1.latency_ms, "peach_ms": r2.latency_ms,
                       # fill-confirmation ground truth: the Sky leg's bet id + raw place/confirm JSON,
                       # so a later reconciler can verify the matched price (sky_matched=None => the
                       # confirm poll returned no SUCCESS status; the raw shows exactly what it said).
                       "sky_bet_id": r1.bet_id, "sky_raw": r1.raw}
                self._log(rec); return rec

            return self._legged(base, f"peach failed: {r2.reason}", first_intent, r1, sky_stake, live)
        except Exception as exc:
            # An exception mid-flow may leave a live Sky leg — treat as uncertain: HALT, hold exposure.
            if live:                                          # dry has no real position to protect
                self._engage_kill(f"xbook exception mid-flow: {exc!r} — verify Sky position then delete")
            rec = {**base, "event_type": "exception", "detail": repr(exc)}
            self._log(rec); return rec

    def _engage_kill(self, msg: str):
        try:
            rails._KILL_FILE.write_text("halted: " + msg, encoding="utf-8")
        except Exception:
            pass

    def _legged(self, base, reason, first_intent, r1, sky_stake, live: bool = True) -> dict:
        """Sky matched but the Peach leg didn't complete. In LIVE this is a real naked position: HALT
        (kill switch) + record it for a human to flatten (no auto-hedge — a mis-sized session hedge can
        lose more). In DRY nothing was placed, so it's just 'would have legged' — DON'T kill the run
        (that phantom kill was halting every dry run)."""
        self.bot.state.in_flight -= sky_stake
        if not live:
            rec = {**base, "event_type": "would_leg_dry", "detail": reason,
                   "leg": {"book": first_intent.book, "side": first_intent.side,
                           "event": first_intent.event, "line": first_intent.line}}
            self._log(rec); return rec
        self._engage_kill(f"xbook LEGGED — naked {first_intent.side} on {first_intent.book} "
                          f"{first_intent.event} line={first_intent.line} stake=Rs.{first_intent.stake:.2f}; "
                          f"flatten manually then delete")
        rec = {**base, "event_type": "LEGGED_NAKED", "detail": reason,
               "naked": {"book": first_intent.book, "side": first_intent.side,
                         "event": first_intent.event, "line": first_intent.line,
                         "stake": first_intent.stake}, "sky": r1.reason,
               "sky_bet_id": r1.bet_id, "sky_raw": r1.raw}    # for later flatten/reconcile
        self._log(rec); return rec
