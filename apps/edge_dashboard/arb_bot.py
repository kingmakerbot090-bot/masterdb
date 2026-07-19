"""
arb_bot.py — headless value/arb finder over the LIVE feed (no Streamlit needed).

Reads the same live snapshot the 8530 UI uses (data/live/live_odds.json via live_bridge)
and prints, right now:
  ARBS   — Premium(decimal) vs session(rate-as-decimal) locks/middles with +EV
           (edge% = 100*(1 - 1/prem_dec - 1/sess_dec); >0 means guaranteed profit if
           both legs fill). Shows the exact two legs + stake split.
  VALUE  — a site whose YES line is >= 3 off the cross-site consensus (soft line):
           lay the high / back the low.

Usage:
  python arb_bot.py                 # one snapshot
  python arb_bot.py --watch         # refresh every 4s, print on change
  python arb_bot.py --bankroll 20000 --min-edge 0.5
"""
from __future__ import annotations

import argparse
import re
import time
from dataclasses import replace

import live_bridge
import odds_source as src
from hedge_engine import find_hedges, classify, match_started

# Premium and session markets normalise the SAME bet to different keys (Premium
# "1 over" / "england total 189.5" vs session "1 over eng" / "20 over eng"), so exact
# event-matching finds almost no arbs. We pair by over-number (and total = 20 overs, and
# player surname) and let classify()'s complement + line-scale guard reject wrong pairs —
# e.g. Premium "1 over" 6.5 matches session "1 over eng" 7 (gap<2) but NOT "1 over ind" 9.
_TEAMS = {"england": "eng", "india": "ind", "australia": "aus", "pakistan": "pak",
          "newzealand": "nz", "southafrica": "sa", "srilanka": "sl", "bangladesh": "ban",
          "afghanistan": "afg", "westindies": "wi", "zimbabwe": "zim", "ireland": "ire"}
_STRUCT = {"run", "runs", "over", "total", "ball", "balls", "wkt", "wicket"}


def _over_n(ev):
    m = re.match(r"\s*(\d+)\s*over\b", ev.lower())
    return int(m.group(1)) if m else None


def _team_tok(ev):
    e = ev.lower()
    for full, code in _TEAMS.items():
        if full in e.replace(" ", ""):
            return code
    for code in set(_TEAMS.values()):
        if re.search(r"\b" + code + r"\b", e):
            return code
    return None


def _same_market(p, s):
    pe, se = p.event.lower(), s.event.lower()
    pn, sn = _over_n(pe), _over_n(se)
    if pn is not None and sn is not None:
        return pn == sn                       # same over N; line-scale filters team
    if "total" in pe and sn == 20:            # team total == that team's 20-over score
        t = _team_tok(pe)
        return t is not None and _team_tok(se) == t
    pt = {w for w in re.findall(r"[a-z]{3,}", pe)
          if w not in _STRUCT and w not in _TEAMS and w not in _TEAMS.values()}
    st = set(re.findall(r"[a-z]{3,}", se))
    return bool(pt) and bool(pt & st)         # player: shared surname token


def find_arbs_aligned(premiums, sessions, min_edge=0.0, include_middles=True):
    out = []
    for p in premiums:
        for s in sessions:
            if not _same_market(p, s):
                continue
            h = classify(p, replace(s, event=p.event))   # align event; classify still guards
            if h is None or h.kind == "gap":
                continue
            if not include_middles and h.kind == "middle":
                continue
            if h.edge_pct >= min_edge:
                out.append(h)
    out.sort(key=lambda h: h.edge_pct, reverse=True)
    return out


def _fmt_hedge(h, bankroll):
    ss = h.stake_split(bankroll)
    p, s = h.premium, h.session
    tag = "ARB LOCK" if h.kind == "arb" else "MIDDLE"
    return (
        f"  [{tag}  edge {h.edge_pct:+.2f}%]  {h.event}\n"
        f"      leg1  {p.book:14} PREM {p.side.upper():5} {p.line:g} @ {p.decimal:.2f}"
        f"   -> stake {ss['premium_stake']:.0f}\n"
        f"      leg2  {s.book:14} {s.side.upper():5} {s.line:g} @ {s.decimal:.2f} (rate {s.rate:g})"
        f"   -> stake {ss['session_stake']:.0f}\n"
        f"      lock profit {ss['profit']:+.0f} on {bankroll:.0f}  ({ss['profit_pct']:+.2f}%)"
    )


def scan(bankroll, min_edge):
    snap = live_bridge.get_snapshot()
    if snap is None or not snap.rows:
        return None, "no live feed (is odds_dashboard :8501 fed and a match active?)"
    _, values = src.opportunities(snap)                       # value lines (consensus outliers)
    live = match_started(snap.score or "", getattr(snap, "overs", ""))  # suppress pre-match false arbs
    hedges = find_arbs_aligned(snap.premiums, snap.sessions, min_edge) if live else []
    lines = []
    lines.append(f"=== {snap.match} | {snap.fmt} | {snap.score} "
                 f"| {len(snap.rows)} markets | {time.strftime('%H:%M:%S')} ===")
    lines.append(f"ARBS / MIDDLES (edge >= {min_edge}%): {len(hedges)}")
    for h in hedges:
        lines.append(_fmt_hedge(h, bankroll))
    if not hedges:
        lines.append("  (none right now)")
    lines.append(f"VALUE LINES (>=3 off consensus): {len(values)}")
    for v in sorted(values, key=lambda x: -abs(x['gap']))[:12]:
        side = "LAY (line high)" if v['gap'] > 0 else "BACK (line low)"
        lines.append(f"  {v['market'][:34]:34} {v['site']:14} {v['line']:g} "
                     f"vs cons {v['consensus']:g}  gap {v['gap']:+g}  -> {side}")
    if not values:
        lines.append("  (none right now)")
    return "\n".join(lines), None


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--watch", action="store_true")
    ap.add_argument("--bankroll", type=float, default=10000)
    ap.add_argument("--min-edge", type=float, default=0.0)
    ap.add_argument("--interval", type=float, default=4.0)
    a = ap.parse_args()

    if not a.watch:
        out, err = scan(a.bankroll, a.min_edge)
        print(err or out)
        return
    last = None
    while True:
        out, err = scan(a.bankroll, a.min_edge)
        if err:
            print(err, flush=True)
        elif out != last:                    # only reprint when something changed
            print(out + "\n", flush=True)
            last = out
        time.sleep(a.interval)


if __name__ == "__main__":
    main()
