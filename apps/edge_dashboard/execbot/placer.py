"""Placer — the per-exchange bet-placement interface, plus a SkyExch stub.

An arb needs TWO legs placed. Each exchange accepts a bet differently (endpoint, payload, confirm
flow), so each gets a Placer. The engine only ever calls this interface — it never knows an
exchange's specifics — so adding an exchange is adding a Placer, nothing else.

The SkyExch placer's actual request is intentionally UNFILLED: we refuse to guess a real-money
payload. It is completed from the request captured when the user places one manual ₹100 bet
(capture.py). Until then, LIVE placement on SkyExch raises — by design, so an armed engine cannot
fire a guessed request.
"""
from __future__ import annotations

import time
from abc import ABC, abstractmethod
from dataclasses import dataclass, asdict, replace

from .points import points_for_inr


@dataclass
class PlaceIntent:
    """One leg to place. Everything the exchange needs, resolved by the engine before it calls."""
    book: str                       # "SkyExch" / "SkyExch(Prem)" / "TomExch" ...
    market_type: str                # "premium" | "session"
    event: str                      # arb event key, for logging/audit
    market_id: str | None           # exchange market id (from the live feed, when available)
    selection: str | None           # runner/selection id or name
    side: str                       # "back" | "lay"  (premium leg backs; session leg is the opposite)
    line: float                     # the line/handicap
    odds: float                     # decimal odds we intend to take (premium) ...
    rate: float | None              # ... or the session rate, when applicable
    stake: float                    # ₹ for THIS leg


@dataclass
class PlaceResult:
    ok: bool
    placed: bool                    # True only if a real bet was accepted (never True in dry-run)
    reason: str                     # human-readable outcome / error
    bet_id: str | None = None       # exchange's bet reference, when it returns one
    matched: bool | None = None     # premium (order book) can be accepted-but-UNMATCHED; None=unknown
    uncertain: bool = False         # a timeout/send-error AFTER the request left — may be live server-side
    accepted_odds: float | None = None
    accepted_stake: float | None = None
    latency_ms: int | None = None   # request round-trip, the number the live test exists to measure
    raw: dict | None = None         # raw exchange response, for audit


class Placer(ABC):
    """Base class. `dry_run=True` walks the whole flow and returns a described PlaceResult without
    sending anything. `place`/`hedge_exit` must NEVER submit when dry_run is True."""

    book: str = "?"

    def __init__(self, dry_run: bool = True):
        self.dry_run = dry_run

    @abstractmethod
    def place(self, intent: PlaceIntent) -> PlaceResult:
        """Place one leg. In dry-run, return ok=True placed=False with the intended request logged."""

    @abstractmethod
    def hedge_exit(self, intent: PlaceIntent) -> PlaceResult:
        """Lay off a stranded leg at the OPPOSITE side to cap a legging loss. `intent.side` here is
        already the opposite side and `intent.odds` the opposite-side price."""


class SkyExchPlacer(Placer):
    """SkyExch placement. Request shapes captured 2026-07-12 from real manual bets (a fancy and a
    sportsbook one). Two endpoints — the premium leg is a sportsbook bet, the session leg a fancy
    bet — and each needs a marketId/selectionId resolved LIVE (they are not in the odds feed).
    """

    book = "SkyExch"
    ready = True                     # placement API captured + builders validated (test_execbot)
    BASE = "https://bxawscf.skyexchange.club"

    FANCY_ENDPOINT = "/exchange/member/playerService/fancyBet"
    SB_ENDPOINT = "/exchange/member/playerService/sportsBookBet"
    CONFIRM_ENDPOINT = "/exchange/member/playerService/queryFancyBetTempTxn"

    # Marker used by the engine/tests to know the request shape IS mapped (unlike the pre-capture
    # stub). Live SEND is still gated by dry_run + a session being provided.
    PLACE_ENDPOINT = FANCY_ENDPOINT

    # session/marketId resolvers are injected by the engine (they query SkyExch's own endpoints
    # with the authenticated session — the same queries size_feed already makes). Left None here so
    # a placer built without them cannot send.
    def __init__(self, dry_run: bool = True, session=None, resolve_ids=None, clock=None,
                 price_tol: float = 0.03):
        super().__init__(dry_run=dry_run)
        self._session = session            # authenticated request context (browser page.request or requests.Session)
        self._resolve = resolve_ids        # callable(intent) -> {marketId, selectionId, sb_event_id, marketType} or None
        self._clock = clock or (lambda: int(time.time() * 1000))
        self._price_tol = price_tol        # max ADVERSE premium-odds drift (fresh vs detection) before we abort

    # ── pure request builders (safe, unit-tested; building != sending) ────────
    @staticmethod
    def build_fancy(intent: PlaceIntent, ids: dict) -> dict:
        """The fancyBet payload for a session leg. sideType 1=back(yes), 2=lay(no)."""
        side_type = 1 if intent.side in ("yes", "back", "over") else 2
        return {
            "eventType": 4,
            "eventId": int(ids["betfair_event_id"]),
            "marketId": int(ids["market_id"]),
            "sideType": side_type,
            # runs (the line) must be an INTEGER — Sky rejects a float with "Runs max length is 4"
            # (a float like 109.0 serialises to "109.0", 5 chars). Cricket session lines are integers.
            "runs": int(round(float(intent.line))),
            "odds": round(intent.rate) if intent.rate else 100,   # round, don't truncate (98.9->99; round() is banker's so 98.5->98)
            "stake": round(intent.stake, 2),
            "marketType": int(ids.get("market_type", 1)),
        }

    @staticmethod
    def build_sportsbook(intent: PlaceIntent, ids: dict, ts: int) -> dict:
        """The sportsBookBet payload for a premium leg."""
        return {
            "apiSiteType": 2,
            "eventType": 4,
            "eventId": int(ids["sb_event_id"]),         # sportsbook-internal id (NOT the betfair id)
            "marketId": str(ids["market_id"]),
            "selectionId": int(ids["selection_id"]),
            "odds": round(float(intent.odds), 2),
            "stake": round(intent.stake, 2),
            "betfairEventId": int(ids["betfair_event_id"]),
            "handicap": 0,
            "timestamp": int(ts),
        }

    def _describe(self, intent: PlaceIntent, kind: str, req: dict | None = None) -> PlaceResult:
        ep = self.SB_ENDPOINT if intent.market_type == "premium" else self.FANCY_ENDPOINT
        pts = points_for_inr(intent.book, intent.stake)          # what actually goes on the wire
        pts_s = f"{pts:g} pts" if pts is not None else "?? pts (unknown scale)"
        return PlaceResult(
            ok=True, placed=False,
            reason=(f"DRY-RUN {kind}: {intent.book} {intent.side} {intent.market_type} "
                    f"line={intent.line:g} @{intent.odds} stake=₹{intent.stake:.2f} ({pts_s}) "
                    f"-> POST {ep}"),
            raw={"intent": asdict(intent), "kind": kind, "built_request": req, "endpoint": ep,
                 "stake_inr": round(intent.stake, 2), "stake_points": pts},
        )

    def _build(self, intent: PlaceIntent) -> tuple[str, dict] | None:
        """Resolve live ids, convert the INR stake to this book's POINTS, and build (endpoint,
        payload). None if ids can't be resolved OR the book's points scale is unknown (never place a
        stake we cannot express in the book's own units)."""
        if not self._resolve:
            return None
        ids = self._resolve(intent)
        if not ids:
            return None
        stake_pts = points_for_inr(intent.book, intent.stake)    # INR -> book points, at the edge
        if stake_pts is None:
            return None
        ip = replace(intent, stake=stake_pts)                    # payload stake is POINTS from here on
        if intent.market_type == "premium":
            # PRICE GUARD: the resolver read the CURRENT DOM odds. Bet at that FRESH price (not the
            # ~9s-stale detection odds), and ABORT if it drifted ADVERSELY (a back leg is worse when
            # odds fall) beyond price_tol — the edge the arb was sized on is likely gone. Since the
            # POST sets isAcceptAnyOdds=1 (fills at the book's current price), this guard is the only
            # thing protecting the computed edge from ~9s of price drift.
            fresh = ids.get("odds")
            if fresh and intent.odds and float(fresh) < float(intent.odds) * (1 - self._price_tol):
                return ("__DRIFT__", f"premium odds drifted {intent.odds}->{fresh} "
                                     f"(worse than {self._price_tol:.0%}) — edge likely gone")
            if fresh:
                ip = replace(ip, odds=float(fresh))              # bet at the CURRENT price
            return self.SB_ENDPOINT, self.build_sportsbook(ip, ids, self._clock())
        return self.FANCY_ENDPOINT, self.build_fancy(ip, ids)

    def place(self, intent: PlaceIntent) -> PlaceResult:
        built = self._build(intent) if self._resolve else None
        if built and built[0] == "__DRIFT__":                    # premium price moved against us -> refuse
            return PlaceResult(False, False, built[1])
        req = built[1] if built else None
        if self.dry_run:
            # Dry-run STILL builds the real request (when a resolver is present) so it can be
            # eyeballed / diffed against the captured template before anything goes live.
            return self._describe(intent, "place", req)
        # ── LIVE ─────────────────────────────────────────────────────────────
        if self._session is None:
            return PlaceResult(False, False, "no authenticated session — cannot place live")
        if points_for_inr(intent.book, intent.stake) is None:
            return PlaceResult(False, False, f"unknown points scale for {intent.book!r} — refusing to place")
        if built is None:
            return PlaceResult(False, False, "could not resolve marketId/selectionId for this leg")
        endpoint, payload = built
        return self._send(endpoint, payload, intent)

    def hedge_exit(self, intent: PlaceIntent) -> PlaceResult:
        # hedge-exit is just another place() on the opposite side (intent already flipped by engine)
        return self.place(intent)

    @staticmethod
    def _unwrap(raw: dict) -> dict:
        """Both endpoints nest the ticket in `result` (a 1-element list, measured live 2026-07-12).
        Reading top-level fields (the old bug) missed the tempId/status entirely."""
        res = raw.get("result") if isinstance(raw, dict) else None
        if isinstance(res, list) and res:
            return res[0]
        if isinstance(res, dict):
            return res
        return raw if isinstance(raw, dict) else {}

    @staticmethod
    def _sb_matched(item: dict):
        """Premium (order-book) can be accepted-but-unmatched. Best-effort from the live sample: a
        matchTicket with no unMatchTicket = matched; only an unMatchTicket = unmatched; both/unclear
        = None (unknown -> engine proceeds rather than falsely skip). Provisional field mapping —
        refine when a partially/fully matched premium sample is seen."""
        has_unmatch = bool(item.get("unMatchTicket"))
        has_match = bool(item.get("matchTicket") or item.get("matchedTicket") or item.get("matchTicketList"))
        if has_match and not has_unmatch:
            return True
        if has_unmatch and not has_match:
            return False
        return None

    def _send(self, endpoint: str, payload: dict, intent: PlaceIntent) -> PlaceResult:
        """POST the placement through the authenticated session and determine the real outcome.

        PREMIUM (sportsBookBet): the POST is SYNCHRONOUS — it blocks ~9s and returns the final status
        + match/unmatch tickets. No tempId, no confirm-poll.
        FANCY (fancyBet): async — returns a tempId, which sits ~5s at WAITING in the queue; we poll
        queryFancyBetTempTxn (session.confirm) for SUCCESS. (See [[skyexch-placement-api]].)

        The session exposes .post(url, data=...) carrying the SkyExch auth cookies — a Playwright
        page.request, or a cookie-loaded requests.Session (which also authenticates placement)."""
        import json as _json
        import urllib.parse as _url
        key = "sportsBookBets" if intent.market_type == "premium" else "fancyBets"
        body = {key: _json.dumps([payload]), "isAcceptAnyOdds": 1}
        if intent.market_type == "premium":
            body["apiSiteType"] = 2
        else:
            body["isOneClickBet"] = ""
        t0 = time.monotonic()
        try:
            resp = self._session.post(self.BASE + endpoint, data=_url.urlencode(body))
            latency = int((time.monotonic() - t0) * 1000)
            raw = resp.json() if hasattr(resp, "json") else {}
            item = self._unwrap(raw)

            if intent.market_type == "premium":
                st = str(item.get("status") or "").upper()
                placed = st in ("SUCCESS", "MATCHED", "ACCEPTED")
                matched = self._sb_matched(item) if placed else False
                return PlaceResult(
                    ok=placed, placed=placed, matched=matched,
                    reason=f"premium {st or 'no-status'} matched={matched}",
                    bet_id=str(item.get("betUnique") or "") or None,
                    accepted_stake=intent.stake, latency_ms=latency, raw={"place": raw})

            # fancy/session — poll the nested tempId through the ~5s WAITING queue
            temp_id = str(item.get("tempId") or item.get("betId") or "") or None
            confirm = None
            if temp_id and hasattr(self._session, "confirm"):
                confirm = self._session.confirm(temp_id)
            if not temp_id:
                ok, matched = False, None
            else:
                # A SUBMITTED fancy (a tempId came back) FILLS — it's a bookmaker book. But only two
                # things mean "submitted but unconfirmed": our own TIMEOUT sentinel (confirm poll
                # exhausted) or NO confirm capability ("" ). ANY OTHER terminal status the book
                # returns is a REJECT — even one not in a fixed whitelist (e.g. DECLINED/SUSPENDED) —
                # so we must NOT default unknown statuses to "placed" (that would leave a naked
                # premium). SUCCESS => matched; TIMEOUT/"" => placed-unconfirmed; everything else => reject.
                cst = str((confirm or {}).get("status") or (confirm or {}).get("txnStatus") or "").upper()
                if cst in ("SUCCESS", "MATCHED", "ACCEPTED"):
                    ok, matched = True, True
                elif cst in ("", "TIMEOUT"):
                    ok, matched = True, None
                else:
                    ok, matched = False, False
            return PlaceResult(
                ok=ok, placed=ok, matched=matched,
                reason=("accepted" if ok else f"not matched: place={raw} confirm={confirm}"),
                bet_id=temp_id, accepted_stake=intent.stake, latency_ms=latency,
                raw={"place": raw, "confirm": confirm})
        except Exception as exc:
            # a timeout/error AFTER the POST left may mean the bet is LIVE server-side — uncertain,
            # NOT a clean failure. The engine must NOT silently assume it didn't happen.
            return PlaceResult(False, False, f"send error: {exc!r}", uncertain=True,
                               latency_ms=int((time.monotonic() - t0) * 1000))


class TomExchPlacer(Placer):
    """TomExch placement via its clean Betfair-style HTTP API (captured 2026-07-12; template in
    state/tomexch_place_template.json). LINE markets are an exchange order book (2% commission on
    winnings, can sit UNMATCHED); fancy markets fill like a bookmaker. Auth is a JWT bearer
    (execbot.tom_auth). Stake `size` is in Tom POINTS (Tom pt ~= Rs.100), converted from the INR
    intent. Left ready=False until validated live."""

    book = "TomExch"
    ready = False
    BASE = "https://betapi.tomexch.me"
    PLACE_ENDPOINT = "/api/place-orders"
    ORDERS_ENDPOINT = "/api/orders"

    def __init__(self, dry_run: bool = True, token: str | None = None, resolve_ids=None,
                 session=None, event_id=None, clock=None):
        super().__init__(dry_run=dry_run)
        self._token = token                # JWT bearer (execbot.tom_auth.get_token())
        self._resolve = resolve_ids        # callable(intent) -> {market_id:'1.xxx', selection_id:int}
        self._event_id = event_id          # betfair eventId, for the /api/orders match-status poll
        # betapi.tomexch.me is Cloudflare-protected (403 error 1010 to plain urllib), so the POST MUST
        # go through a REAL browser request context. `session` is a TomLiveSession-style object with
        # post_json(endpoint, body, token) -> dict and poll_order(...) for match status.
        self._session = session
        self._clock = clock or (lambda: int(time.time() * 1000))

    @staticmethod
    def build_order(intent: PlaceIntent, ids: dict) -> dict:
        """The place-orders order object (POST body is a LIST of these). size is POINTS."""
        side = "BACK" if intent.side in ("back", "yes", "over") else "LAY"
        return {
            "marketId": str(ids["market_id"]),          # Betfair-style '1.xxxxxxxxx'
            "selectionId": int(ids["selection_id"]),     # Betfair runner id
            "price": round(float(intent.odds), 2),
            "size": round(float(intent.stake), 2),       # POINTS (caller converts INR->points)
            "side": side,
            "keepAlive": False,
        }

    def _build(self, intent: PlaceIntent, pts_stake: float):
        if not self._resolve:
            return None
        ids = self._resolve(intent)
        if not ids or not ids.get("market_id") or not ids.get("selection_id"):
            return None
        from dataclasses import replace
        return self.build_order(replace(intent, stake=pts_stake), ids)

    def place(self, intent: PlaceIntent) -> PlaceResult:
        pts = points_for_inr(intent.book, intent.stake)
        order = self._build(intent, pts) if (self._resolve and pts is not None) else None
        if self.dry_run:
            return PlaceResult(True, False,
                               f"DRY-RUN TomExch: {intent.side} {intent.market_type} line={intent.line:g} "
                               f"@{intent.odds} stake=₹{intent.stake:.2f} ({pts if pts is not None else '?'} pts) "
                               f"-> POST {self.PLACE_ENDPOINT}",
                               raw={"intent": asdict(intent), "built_request": order,
                                    "stake_inr": round(intent.stake, 2), "stake_points": pts})
        if not self._token or self._session is None:
            return PlaceResult(False, False, "no Tom browser session/JWT — cannot place live")
        if pts is None:
            return PlaceResult(False, False, "unknown Tom points scale — refusing")
        if order is None:
            return PlaceResult(False, False, "could not resolve Tom marketId/selectionId for this leg")
        return self._send(order, intent)

    def hedge_exit(self, intent: PlaceIntent) -> PlaceResult:
        return self.place(intent)

    @staticmethod
    def parse_place(raw: dict) -> tuple[bool, str | None]:
        """(isSuccess, error) from a place-orders reply. Shape (live): {'placeBetsResponse':
        [{'isSuccess': true/false, 'ref': '...', 'error': 'MINIMUM_BET_SIZE_IS_10'}]}"""
        try:
            r0 = (raw.get("placeBetsResponse") or [{}])[0]
            return bool(r0.get("isSuccess")), r0.get("error")
        except Exception:
            return False, "unparseable place response"

    @staticmethod
    def order_matched(order_rec: dict) -> bool | None:
        """Match status from an /api/orders record: sizeMatched>0 => (partly) matched; status
        EXECUTABLE with sizeMatched 0 => unmatched on the book; None if unknown."""
        try:
            if float(order_rec.get("sizeMatched") or 0) > 0:
                return True
            if str(order_rec.get("status", "")).upper() == "EXECUTABLE":
                return False
        except Exception:
            pass
        return None

    def _send(self, order: dict, intent: PlaceIntent) -> PlaceResult:
        """POST place-orders through the browser session (Cloudflare needs a real browser), parse the
        reply, then poll /api/orders for the match status (Tom LINE is an order book, can be unmatched)."""
        t0 = time.monotonic()
        try:
            raw = self._session.post_json(self.PLACE_ENDPOINT, [order], self._token)
            latency = int((time.monotonic() - t0) * 1000)
            ok, err = self.parse_place(raw)
            if not ok:
                return PlaceResult(False, False, f"tom rejected: {err}", latency_ms=latency,
                                   raw={"place": raw})
            matched = None
            if hasattr(self._session, "poll_order"):        # confirm matched vs unmatched
                rec = self._session.poll_order(order["marketId"], order["selectionId"],
                                               self._token, self._event_id or "")
                matched = self.order_matched(rec) if rec else None
            return PlaceResult(ok=True, placed=True, matched=matched, reason="accepted",
                               accepted_stake=intent.stake, latency_ms=latency, raw={"place": raw})
        except Exception as exc:
            return PlaceResult(False, False, f"tom send error: {exc!r}", uncertain=True,
                               latency_ms=int((time.monotonic() - t0) * 1000))


class _UncapturedPlacer(Placer):
    """A book we can size and route but whose real placement API is not yet captured. Dry-run still
    DESCRIBES the intent (with the points it would stake) so it appears in RESOLVE/ARB_BUILT, but a
    LIVE placement REFUSES with the capture command — we never POST a guessed real-money request.
    Flip `ready=True` and fill build_*/_send once state/<book>_place_capture.json exists."""

    ready = False
    capture_cmd = ""

    def __init__(self, dry_run: bool = True, session=None, resolve_ids=None, clock=None):
        super().__init__(dry_run=dry_run)
        self._session = session
        self._resolve = resolve_ids

    def _describe(self, intent: PlaceIntent) -> PlaceResult:
        from .points import points_for_inr
        pts = points_for_inr(intent.book, intent.stake)
        pts_s = f"{pts:g} pts" if pts is not None else "?? pts (unknown scale)"
        return PlaceResult(
            ok=True, placed=False,
            reason=(f"DRY-RUN {self.book}: {intent.side} {intent.market_type} line={intent.line:g} "
                    f"stake=₹{intent.stake:.2f} ({pts_s}) — API NOT CAPTURED ({self.capture_cmd})"),
            raw={"intent": asdict(intent), "stake_points": pts, "uncaptured": True})

    def place(self, intent: PlaceIntent) -> PlaceResult:
        if self.dry_run:
            return self._describe(intent)
        return PlaceResult(False, False,
                           f"{self.book} placement API not captured — run: {self.capture_cmd}")

    def hedge_exit(self, intent: PlaceIntent) -> PlaceResult:
        return self.place(intent)


class PeachPlacer(_UncapturedPlacer):
    book = "Peach"
    capture_cmd = "python -m execbot.capture --book peach"


# Registry the engine looks a placer up by book. A book is only PLACED when its class is ready
# (API captured + builders validated); until then it routes/describes but refuses live sends.
_REGISTRY: dict[str, type[Placer]] = {
    "SkyExch": SkyExchPlacer,
    "TomExch": TomExchPlacer,
    "Peach": PeachPlacer,
}


def make_placer(book: str, dry_run: bool = True) -> Placer:
    b = (book or "").replace("(Prem)", "").strip()
    cls = _REGISTRY.get(b)
    if cls is None:
        raise KeyError(f"no placer for book {book!r} yet")
    return cls(dry_run=dry_run)


def book_ready(book: str) -> bool:
    """True only if we have a placer whose real API is captured — the gate for placing this leg."""
    b = (book or "").replace("(Prem)", "").strip()
    cls = _REGISTRY.get(b)
    return bool(cls and getattr(cls, "ready", False))
