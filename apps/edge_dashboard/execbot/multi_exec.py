"""Per-match placement wiring for cross-book session arbs — lets the hardened XBookExecutor place on
ANY open match, not just the feed's active one.

What differs from single-match:
  * PEACH leg -> the match's OWN game-details tab (PeachLiveSession(target_eid); one per match). Bound
    via bot.peach so the executor's placer + its match-alignment check use that exact tab.
  * SKY leg  -> resolved by the match's Sky eventId (passed as sky_eid; the feed's event map only has
    the active match). Sky fancy post/confirm are event-agnostic, so ONE Sky session serves every
    match's fancy leg — created lazily and only when actually sending (live).
  * FRESH-EDGE re-validation -> re-reads THIS match's odds (multi_odds: Peach tab DOM + Sky API) and
    re-scans with the semantic key, instead of the active-match feed the single-match path uses.

Still DRY until armed (XBookExecutor gates live on want_live AND rails.resolved_mode()==LIVE). A dry
run reads the real pages/prices and logs what it WOULD place, so the full path is exercised without
money. Sessions are cached and cleaned up on close().
"""
from __future__ import annotations

from .peach_session import PeachLiveSession
from .multi_odds import sky_session_quotes, peach_session_quotes
from .xbook_scan import scan, semantic_key_for, candidate_key
from .xbook_exec import XBookExecutor


class MultiMatchExecutor:
    def __init__(self, dry_run: bool = True, total_stake_inr: float = 200.0,
                 min_edge_pct: float = 1.0, reopen_gap_s: float = 20.0, min_present_s: float = 2.0,
                 quote_cache=None, reader=None, max_cache_age: float = 2.5):
        self.exec = XBookExecutor(dry_run=dry_run, total_stake_inr=total_stake_inr,
                                  min_edge_pct=min_edge_pct, reopen_gap_s=reopen_gap_s,
                                  min_present_s=min_present_s)
        self._peach: dict = {}          # peach_eid -> PeachLiveSession (that match's tab)
        self._sky = None                # shared Sky session (fancy post/confirm), lazy + live-only
        # read/execute decoupling: the fresh-edge re-check reads the cache (instant) when it's fresher
        # than max_cache_age, else falls back to a live read. reader is paused for a match while placing.
        self._cache = quote_cache
        self._reader = reader
        self._max_cache_age = max_cache_age

    def peach_session(self, peach_eid: str) -> PeachLiveSession:
        s = self._peach.get(peach_eid)
        if s is None:
            s = PeachLiveSession(target_eid=peach_eid)
            self._peach[peach_eid] = s
        return s

    def _sky_session(self, sky_eid: str, match: str):
        """The keep-alive Sky CDP session (:9223) for all fancy legs — a LIVE registered SPA session is
        the only thing Sky's exposure/bet server accepts (a cold cookies+POST is rejected). Created only
        when sending (live). ensure_market opens THIS match in the SPA so the exposure session is
        registered for it before we place."""
        if self._sky is None:
            from .sky_cdp import SkyCdpSession
            self._sky = SkyCdpSession()
        self._sky.ensure_market(sky_eid)
        return self._sky

    def _fresh_edge_for(self, match: str, sky_eid: str, peach: PeachLiveSession):
        """A market->candidate fn returning the fresh best arb for that MARKET signature (direction may
        have flipped). FAST PATH: read the continuously-refreshed cache when it's fresher than
        max_cache_age (no re-scrape = the latency win). FALLBACK: a live read when the cache is
        stale/missing, so we never commit on stale quotes."""
        def fresh(market):
            combined = self._cache.fresh(match, self._max_cache_age) if self._cache is not None else None
            if combined is None:                       # cache miss/stale -> correct slow path
                try:
                    pq = peach.run(peach_session_quotes(peach.page()))
                except Exception:
                    pq = []
                combined = pq + sky_session_quotes(sky_eid, match)
            for x in scan(combined, min_edge_pct=self.exec.min_edge, key_fn=semantic_key_for(match)):
                if x.market == market:
                    return x
            return None
        return fresh

    def note_presence(self, keys, now=None):
        self.exec.note_presence(keys, now=now)

    def present_s(self, key, now=None):
        return self.exec.present_s(key, now=now)

    def execute(self, c, match: str, sky_eid: str, peach_eid: str, present_s: float | None = None) -> dict:
        """Place (or dry-build) candidate `c` on `match`, using that match's Peach tab + Sky eid."""
        peach = self.peach_session(peach_eid)
        bot = self.exec.bot
        bot.peach = peach                                   # placer + alignment check use THIS tab
        bot._ensure_peach_session = lambda: peach
        # Sky session only when sending live; dry uses describe-only placers (no browser).
        want_live = self.exec.want_live
        sky = self._sky_session(sky_eid, match) if want_live else None
        bot.live, bot.live_match = sky, match
        bot._ensure_live_session = lambda m: sky
        self.exec._fresh_edge = self._fresh_edge_for(match, sky_eid, peach)
        # pause the background reader for THIS match while placing, so it never drives the Peach page
        # while the UI placer is mid-bet-slip on it. Resumed on every exit path.
        if self._reader is not None:
            self._reader.pause(match)
        try:
            return self.exec.execute(c, match, present_s=present_s, sky_eid=sky_eid, peach_eid=peach_eid)
        finally:
            if self._reader is not None:
                self._reader.resume(match)

    def close(self):
        for s in self._peach.values():
            try: s.close()
            except Exception: pass
        self._peach.clear()
        if self._sky is not None:
            try: self._sky.close()
            except Exception: pass
            self._sky = None
