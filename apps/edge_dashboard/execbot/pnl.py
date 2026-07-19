"""P&L ledger for the cross-book session arbs — turns state/xbook_orders.jsonl into an HONEST running
account. It separates what is GUARANTEED from what is merely PLACED, because a cross-book "lock" only
earns its edge if BOTH legs actually matched:

  * CONFIRMED lock  — both legs matched. Guaranteed profit = total_stake * edge/100, regardless of the
                      match outcome (that's the whole point of an arb). This is booked P&L.
  * UNCONFIRMED lock — both legs were accepted but the Sky fancy leg's match price was never confirmed
                      (sky_matched is None: the confirm poll returned no SUCCESS status). Profit is the
                      edge IF Sky truly filled at the quoted price — but we don't yet know, so it is
                      NOT booked; it's flagged for reconciliation against the raw confirm/bet ledger.
  * NAKED / legged  — one leg only (Sky matched, Peach failed => we held rather than mis-hedge). This is
                      a DIRECTIONAL bet: realized P&L is +profit or -stake depending on how the session
                      settles, which needs the actual match result. Reported as open ±stake exposure.

Guaranteed-profit identity: with equalised sizing stake_no*no_dec == stake_yes*yes_dec, the return
R = total*(1+edge) so profit = total*edge. We store edge% + both stakes, so we can recompute it exactly.

REALIZED settlement (did the naked leg win? did Sky match at the quoted price?) requires data this log
doesn't hold — a bet-ledger read or the match result. Those are left as explicit unknowns, never guessed.
Run:  python -m execbot.pnl
"""
from __future__ import annotations

import json
import time
from dataclasses import dataclass, field
from pathlib import Path

try:
    from cricketlib.paths import STATE
except Exception:                                  # pragma: no cover
    STATE = Path(__file__).resolve().parents[4] / "state"

_ORDERS = STATE / "xbook_orders.jsonl"

# Records written by the unit tests use these sentinels; never count them as real trades.
_TEST_MATCHES = {"m", "match", ""}


@dataclass
class Ledger:
    confirmed: list = field(default_factory=list)     # both legs matched -> booked
    unconfirmed: list = field(default_factory=list)   # placed, Sky match not confirmed
    naked: list = field(default_factory=list)         # legged/naked directional exposure
    dry_built: int = 0                                # XARB_BUILT in dry (shape check only)

    @property
    def booked_profit(self) -> float:
        return round(sum(r["_guar"] for r in self.confirmed), 2)

    @property
    def unconfirmed_profit(self) -> float:
        return round(sum(r["_guar"] for r in self.unconfirmed), 2)

    @property
    def naked_at_risk(self) -> float:
        return round(sum(r["naked"]["stake"] for r in self.naked), 2)


def _is_real(r: dict) -> bool:
    """A genuine live trade record, not a unit-test fixture or a dry build."""
    return (r.get("live") is True
            and str(r.get("match", "")).strip().lower() not in _TEST_MATCHES
            and r.get("event_type") in ("XARB_LOCKED", "LEGGED_NAKED"))


def _guaranteed(r: dict) -> float:
    """Guaranteed lock profit = (stake_no + stake_yes) * edge/100 (equalised-arb identity)."""
    total = (r.get("stake_no") or 0.0) + (r.get("stake_yes") or 0.0)
    return round(total * (r.get("edge") or 0.0) / 100.0, 2)


def build(path: Path = _ORDERS) -> Ledger:
    led = Ledger()
    if not path.exists():
        return led
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            r = json.loads(line)
        except Exception:
            continue
        if r.get("event_type") == "XARB_BUILT" and r.get("live") is False:
            led.dry_built += 1
            continue
        if not _is_real(r):
            continue
        if r["event_type"] == "LEGGED_NAKED":
            led.naked.append(r)
        else:                                          # XARB_LOCKED
            r["_guar"] = _guaranteed(r)
            # both legs must be confirmed matched to BOOK the edge. peach_matched True = filled;
            # sky_matched None = confirm poll gave no SUCCESS => not booked (reconcile the raw first).
            if r.get("sky_matched") is True and r.get("peach_matched") is True:
                led.confirmed.append(r)
            else:
                led.unconfirmed.append(r)
    return led


def _hm(ts):
    try:
        return time.strftime("%Y-%m-%d %H:%M", time.localtime(ts))
    except Exception:
        return "?"


def report(path: Path = _ORDERS) -> str:
    led = build(path)
    out = []
    out.append("=== CROSS-BOOK ARB P&L LEDGER ===")
    out.append(f"(source: {path})")
    out.append("")
    out.append(f"CONFIRMED locks (both legs matched): {len(led.confirmed)}   "
               f"booked profit = Rs.{led.booked_profit:+.2f}")
    for r in led.confirmed:
        out.append(f"   {_hm(r['ts'])}  +{r['edge']:.2f}%  {r['market']:<22} [{r['match'][:20]}]  "
                   f"stake Rs.{(r.get('stake_no',0)+r.get('stake_yes',0)):.0f} -> +Rs.{r['_guar']:.2f}")
    out.append("")
    out.append(f"UNCONFIRMED locks (placed, Sky match NOT verified): {len(led.unconfirmed)}   "
               f"potential = Rs.{led.unconfirmed_profit:+.2f} (reconcile before booking)")
    for r in led.unconfirmed:
        out.append(f"   {_hm(r['ts'])}  +{r['edge']:.2f}%  {r['market']:<22} [{r['match'][:20]}]  "
                   f"sky_matched={r.get('sky_matched')}  bet_id={r.get('sky_bet_id')}")
    out.append("")
    out.append(f"NAKED / legged (open directional exposure): {len(led.naked)}   "
               f"at risk = Rs.{led.naked_at_risk:.2f}")
    for r in led.naked:
        n = r["naked"]
        out.append(f"   {_hm(r['ts'])}  {n['side'].upper()} {n['event']} line={n['line']} "
                   f"Rs.{n['stake']:.2f} on {n['book']}  ({r.get('detail','')})")
    out.append("")
    out.append(f"dry builds (shape-only, no money): {led.dry_built}")
    out.append("")
    out.append("SUMMARY:")
    out.append(f"  booked (guaranteed):     Rs.{led.booked_profit:+.2f}")
    out.append(f"  unconfirmed (pending):   Rs.{led.unconfirmed_profit:+.2f}")
    out.append(f"  naked at risk:           Rs.{led.naked_at_risk:.2f} (±, settles on match result)")
    return "\n".join(out)


if __name__ == "__main__":
    print(report())
