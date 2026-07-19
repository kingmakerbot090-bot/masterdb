"""Safety rails — the gate every arb must pass before ANY bet is placed.

Pure logic: nothing here touches the network or an exchange. That is deliberate — the rules that
protect real money must be trivially testable, and they are (see test_execbot.py). The engine calls
`check()` and only proceeds on an ALLOW verdict; it computes the exact stake here too, so the stake
that gets bet is the stake the rails approved, never a value computed somewhere the rails didn't see.

The numbers below are the user's choices for the first live test (2026-07-12): fully automatic,
₹100 per arb. Everything is a hard ceiling, not a suggestion.
"""
from __future__ import annotations

import os
import time
from dataclasses import dataclass, field
from pathlib import Path

try:
    from cricketlib.paths import STATE
except Exception:                                  # pragma: no cover
    STATE = Path(__file__).resolve().parents[3] / "state"


# ── run mode ──────────────────────────────────────────────────────────────────
# DRY_RUN is the default and the only mode a fresh process starts in. LIVE requires an explicit
# armed file on disk (state/execbot_ARMED) AND the env override, so neither a restart nor a stray
# env var alone can start placing money — both must be present, on purpose.
DRY_RUN = "dry_run"
LIVE = "live"

_ARMED_FILE = STATE / "execbot_ARMED"
_KILL_FILE = STATE / "execbot_KILL"          # touch this to halt everything, instantly


def resolved_mode() -> str:
    """LIVE only when BOTH the armed file exists AND EXECBOT_LIVE=1. Otherwise DRY_RUN."""
    armed = False
    try:
        armed = _ARMED_FILE.exists()
    except Exception:
        armed = False
    env = os.environ.get("EXECBOT_LIVE", "").strip() in ("1", "true", "True")
    return LIVE if (armed and env) else DRY_RUN


def kill_engaged() -> bool:
    """A kill switch that a human (or a watchdog) can trip out-of-band. Checked every tick."""
    try:
        return _KILL_FILE.exists()
    except Exception:
        return False


@dataclass
class RailConfig:
    stake_per_arb: float = 100.0        # ₹ per arb — the user's chosen test size
    min_edge_pct: float = 1.0           # skip sub-1% arbs (commission/noise floor)
    max_in_flight: float = 300.0        # ₹ of premium stake allowed "leg1 placed, leg2 pending"
    max_bets_per_session: int = 40      # hard stop after N placement attempts this run
    require_both_sizes: bool = True     # never bet blind on liquidity — both legs must publish a cap
    min_present_s: float = 2.0          # arb must have persisted this long (kills 1-tick misscrapes)
    reopen_gap_s: float = 5.0           # a standing arb is ONE opportunity; re-place only after this gap
    # `session leg` fill headroom: only place if the stake fits inside BOTH legs' published caps.
    # (A partial fill on one leg is what strands you — never stake past the smaller cap.)


@dataclass
class RailState:
    """Mutable per-run counters the rails read and the engine updates. Not persisted: a fresh run
    starts with a clean slate and DRY_RUN, which is the safe default."""
    bets_this_session: int = 0
    in_flight: float = 0.0                       # ₹ of premium stake currently exposed (leg2 pending)
    last_placed: dict = field(default_factory=dict)   # arb key -> ts of last placement (dedup/reopen)


@dataclass
class Verdict:
    ok: bool
    reason: str
    stake: float = 0.0                # premium-leg stake the engine should use (0 when blocked)
    mode: str = DRY_RUN
    sess_stake: float = 0.0           # session-leg stake the rails vetted (engine must use THIS, not re-derive)


def _leg_size(leg: dict):
    """Published fillable cap (MAX) for a leg dict ({'size': ...}); None if the book publishes none."""
    s = leg.get("size")
    try:
        return float(s) if s is not None else None
    except (TypeError, ValueError):
        return None


def _leg_min(leg: dict):
    """Book's CURRENT published minimum stake for a leg ({'min': ...}, INR); None if not published."""
    m = leg.get("min")
    try:
        return float(m) if m is not None else None
    except (TypeError, ValueError):
        return None


def check(arb_key, present_s: float, prem_leg: dict, sess_leg: dict, edge_pct: float,
          stake_split: dict, cfg: RailConfig, st: RailState, now: float | None = None) -> Verdict:
    """The single gate. Returns ALLOW (with the approved stake) or BLOCK (with a reason).

    `stake_split` is hedge_engine's split for cfg.stake_per_arb — we cap the PREMIUM stake to what
    both legs can actually absorb and hand that back, so the engine never sizes past liquidity.
    """
    now = time.time() if now is None else now
    mode = resolved_mode()

    if kill_engaged():
        return Verdict(False, "kill switch engaged", 0.0, mode)
    if edge_pct < cfg.min_edge_pct:
        return Verdict(False, f"edge {edge_pct:.2f}% < floor {cfg.min_edge_pct}%", 0.0, mode)
    if present_s < cfg.min_present_s:
        return Verdict(False, f"present {present_s:.1f}s < {cfg.min_present_s}s (not persisted)", 0.0, mode)

    # DEDUP: a continuously-standing arb is one opportunity, not a new one every poll. Only treat a
    # return as fresh once it has been absent > reopen_gap_s.
    last = st.last_placed.get(arb_key)
    if last is not None and (now - last) < cfg.reopen_gap_s:
        return Verdict(False, "already placed this standing arb", 0.0, mode)

    if st.bets_this_session >= cfg.max_bets_per_session:
        return Verdict(False, f"session cap {cfg.max_bets_per_session} bets reached", 0.0, mode)

    # LIQUIDITY: both legs must publish a fillable size, and the stake must fit inside BOTH — UNLESS
    # a leg validates its own limits at placement (a UI-placed book like Peach, whose min/max aren't
    # in the size feed but are read+enforced on the slip when placing). Such a leg is exempt from the
    # feed-size requirement; the OTHER leg's size still caps the arb, and the stake split keeps the
    # exempt leg proportional (so at stake_per_arb it stays inside that book's generous bounds).
    ps = _leg_size(prem_leg)
    ss = _leg_size(sess_leg)

    def _needs_feed_size(leg, size):
        return size is None and not leg.get("ui_validated")
    if cfg.require_both_sizes and (_needs_feed_size(prem_leg, ps) or _needs_feed_size(sess_leg, ss)):
        return Verdict(False, "a leg publishes no fillable size (would bet blind)", 0.0, mode)

    prem_stake = float(stake_split.get("premium_stake") or 0.0)
    sess_stake = float(stake_split.get("session_stake") or 0.0)
    if prem_stake <= 0 or sess_stake <= 0:
        return Verdict(False, "degenerate stake split", 0.0, mode)

    # Scale down so BOTH legs fit their caps (never partial-fill one leg).
    scale = 1.0
    if ps is not None and prem_stake > 0:
        scale = min(scale, ps / prem_stake)
    if ss is not None and sess_stake > 0:
        scale = min(scale, ss / sess_stake)
    if scale <= 0:
        return Verdict(False, "a leg's published cap is 0 (suspended)", 0.0, mode)
    approved_prem = round(prem_stake * scale, 2)
    approved_sess = round(sess_stake * scale, 2)

    # BOOK MINIMUMS (dynamic, per leg, in-play vs prematch differ): the scaled stake must clear each
    # book's CURRENT published minimum or the book rejects the bet — and rejecting the FAST leg after
    # the slow leg matched is exactly the one-legging we avoid. Separate from the ₹1 sanity floor.
    p_min, s_min = _leg_min(prem_leg), _leg_min(sess_leg)
    if p_min is not None and approved_prem < p_min:
        return Verdict(False, f"premium ₹{approved_prem:.2f} < book min ₹{p_min:.2f}", 0.0, mode)
    if s_min is not None and approved_sess < s_min:
        return Verdict(False, f"session ₹{approved_sess:.2f} < book min ₹{s_min:.2f}", 0.0, mode)
    if approved_prem < 1.0:
        return Verdict(False, f"cap forces stake to ₹{approved_prem:.2f} (< ₹1 min)", 0.0, mode)

    # EXPOSURE: total premium stake with a pending second leg must stay under the ceiling.
    if st.in_flight + approved_prem > cfg.max_in_flight:
        return Verdict(False, f"in-flight ₹{st.in_flight:.0f}+₹{approved_prem:.0f} > cap ₹{cfg.max_in_flight:.0f}",
                       0.0, mode)

    return Verdict(True, "ok", approved_prem, mode, sess_stake=approved_sess)
