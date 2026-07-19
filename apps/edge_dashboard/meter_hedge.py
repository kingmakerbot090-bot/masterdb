"""
meter_hedge.py — stack correlated run bets on ONE batsman into a positive-EV structure.

NOT a loss-cap. The goal (per the user): combine a Peach "meter" (linear per-run
spread) with the binary run lines on the SAME player, sized so the LIKELY final-run
range is net positive — an edge built from the disagreement between the meter's line
and the binary ladder's line.

The engine: the binary over/under ladder on a player IS the market's run
distribution. De-vig each over/under pair -> P(runs > line); the differences give a
probability mass per run band, with no historical model and no opinion. We then price
every candidate leg combination on that distribution and rank by:
   P(net positive)  — probability the combined position finishes in profit
and report EV alongside, so a high-probability / thin-EV structure is distinguishable
from a coin-flip / fat-EV one.

Legs available to stack:
   METER  : linear, S per run.  yes(buy) pnl = S*(runs - M);  no(sell) = S*(M - runs)
   FANCY  : binary YES/NO at a rate (decimal = 1 + rate/100), settles at ceil(line)
   PREMIUM: binary OVER/UNDER at decimal odds, settles at the .5 line

The meter is supplied on the command line (it lives on Peach and does not reach the
feed as a priced meter). Binary legs are read live.

Static structure only (v1). Where a re-entry ("place another YES when he reaches L")
would raise P(net positive), the tool prints it as a NOTE — it does not model the roll.

Usage (from apps/edge_dashboard, odds venv):
    python meter_hedge.py --player hasan --meter-line 26 --meter-side no --meter-stake 100
    python meter_hedge.py --player hasan --meter-line 28 --meter-side yes --meter-stake 100 --max-legs 2

Rupee/box glyphs avoided (Windows cp1252 console).
"""
from __future__ import annotations

import argparse
import itertools
import json
import math
import sys
from dataclasses import dataclass

from cricketlib.paths import LIVE

import live_bridge


# ── Leg model ─────────────────────────────────────────────────────────────────

@dataclass
class BinLeg:
    label: str
    book: str
    cut: int            # integer settlement threshold
    over: bool          # True: wins iff runs >= cut ; False: wins iff runs < cut
    decimal: float
    rate_assumed: bool

    def pnl(self, runs: int, stake: float) -> float:
        won = (runs >= self.cut) if self.over else (runs < self.cut)
        return stake * (self.decimal - 1.0) if won else -stake


@dataclass
class MeterLeg:
    line: float
    side: str           # 'yes' = buy runs, 'no' = sell runs
    stake: float        # per RUN

    @property
    def label(self) -> str:
        return f"METER {self.side.upper()} {self.line:g} (Rs{self.stake:g}/run)"

    def pnl(self, runs: int) -> float:
        raw = (runs - self.line) * self.stake
        return raw if self.side == "yes" else -raw


# ── Feed extraction ───────────────────────────────────────────────────────────

# Words that mark a run market as NOT a plain batsman total (fours, balls faced, etc).
_RUN_EXCLUDE = ("ball", "four", "six", "boundar", "fall", "over", "wkt",
                "total odd", "meter")


def list_batsmen() -> list[str]:
    """Surnames that currently have >=1 plain run market in the live feed.

    Powers the tab's dropdown so the user never types a name the feed can't match.
    Keyed on the last whitespace token of the market base ('hasan run' -> 'hasan',
    'kohli 89.5 run' -> skipped via the numeric guard)."""
    try:
        d = json.loads((LIVE / "live_odds.json").read_text(encoding="utf-8"))
    except Exception:
        return []
    dead = {s for s, a in (d.get("book_age") or {}).items()
            if a is not None and float(a) >= live_bridge.BOOK_FRESH_S}
    names: dict[str, int] = {}
    for base, cols in (d.get("data") or {}).items():
        bl = base.lower()
        if "run" not in bl or any(x in bl for x in _RUN_EXCLUDE):
            continue
        if not any(s not in dead for s in cols):
            continue
        # take the surname token: the word immediately before 'run', unless numeric
        toks = bl.replace(" run", "").split()
        if not toks:
            continue
        surname = toks[-1]
        if surname.replace(".", "").isdigit() and len(toks) >= 2:
            surname = toks[-2]
        if surname.replace(".", "").isdigit():
            continue
        names[surname] = names.get(surname, 0) + 1
    return sorted(names)


def load_player_legs(player: str) -> tuple[list[BinLeg], list[tuple[float, float]]]:
    """Return (binary legs, ladder-points) for a player's RUN markets.

    ladder-points = [(line, P(runs > line)), ...] de-vigged from premium over/under
    pairs — the market's own run CDF, used to score outcomes.
    """
    d = json.loads((LIVE / "live_odds.json").read_text(encoding="utf-8"))
    data = d.get("data") or {}
    dead = {s for s, a in (d.get("book_age") or {}).items()
            if a is not None and float(a) >= live_bridge.BOOK_FRESH_S}
    p = player.lower()
    legs: list[BinLeg] = []
    cdf: list[tuple[float, float]] = []

    for base, cols in data.items():
        bl = base.lower()
        if p not in bl or "run" not in bl or any(x in bl for x in
                                                 ("ball", "four", "six", "boundar",
                                                  "fall", "over", "wkt", "total odd",
                                                  "meter")):
            continue
        for site, arr in cols.items():
            if site in dead or not isinstance(arr, list):
                continue
            a = (list(arr) + [None] * 6)[:6]
            lag = arr[6] if len(arr) > 6 else 0
            if (lag or 0) >= live_bridge.CELL_FRESH_S:
                continue
            if site.endswith("(Prem)"):
                line = a[0] if a[0] else a[1]
                oo, uo = a[4], a[5]
                if line and oo and 1.01 <= oo <= 20:
                    legs.append(BinLeg(f"OVER {line:g} @{site} ({oo:g})", site,
                                       int(math.floor(line)) + 1, True, float(oo), False))
                if line and uo and 1.01 <= uo <= 20:
                    legs.append(BinLeg(f"UNDER {line:g} @{site} ({uo:g})", site,
                                       int(math.floor(line)), False, float(uo), False))
                if line and oo and uo:                       # a CDF point
                    po, pu = 1.0 / oo, 1.0 / uo
                    cdf.append((float(line), po / (po + pu)))
            else:
                back, lay, nb, nl = a[0], a[1], a[2], a[3]
                yr = live_bridge._rate(nb, back)
                nr = live_bridge._rate(nl, lay)
                if back:
                    d_yes = (1 + yr / 100.0) if yr is not None else 2.0
                    legs.append(BinLeg(f"YES {back:g} @{site}" +
                                       (f" (r{yr:g})" if yr is not None else " [rate?]"),
                                       site, int(math.ceil(back)), True, d_yes,
                                       yr is None))
                if lay:
                    d_no = (1 + nr / 100.0) if nr is not None else 2.0
                    legs.append(BinLeg(f"NO {lay:g} @{site}" +
                                       (f" (r{nr:g})" if nr is not None else " [rate?]"),
                                       site, int(math.ceil(lay)) - 1, False, d_no,
                                       nr is None))
    cdf.sort()
    return legs, cdf


# ── Market run distribution from the ladder ──────────────────────────────────

def build_pmf(cdf: list[tuple[float, float]], rmax: int) -> list[float]:
    """P(runs = r) for r in 0..rmax, interpolated from the de-vigged CDF points.

    The ladder gives P(runs > line) at a few lines. We take S(x)=P(runs>x) as a
    piecewise-linear survival curve (clamped monotone), anchored S(-1)=1 and decaying
    to ~0 by 2x the top line, then difference it into a pmf. This is the MARKET's
    distribution — deliberately no historical shape imposed.
    """
    if not cdf:
        return []
    # monotone-clamp the survival points (numerical noise can break monotonicity)
    pts = []
    last = 1.0
    for L, s in cdf:
        s = min(last, max(0.0, s))
        pts.append((L, s))
        last = s
    xs = [-1.0] + [L for L, _ in pts] + [pts[-1][0] * 2 + 10]
    ys = [1.0] + [s for _, s in pts] + [0.0]

    def surv(x: float) -> float:
        if x <= xs[0]:
            return 1.0
        if x >= xs[-1]:
            return 0.0
        for i in range(len(xs) - 1):
            if xs[i] <= x <= xs[i + 1]:
                t = (x - xs[i]) / (xs[i + 1] - xs[i])
                return ys[i] + t * (ys[i + 1] - ys[i])
        return 0.0

    pmf = []
    for r in range(rmax + 1):
        # P(runs = r) ~ S(r-0.5) - S(r+0.5)
        pmf.append(max(0.0, surv(r - 0.5) - surv(r + 0.5)))
    tot = sum(pmf) or 1.0
    return [x / tot for x in pmf]


# ── Structure scoring ─────────────────────────────────────────────────────────

@dataclass
class Structure:
    meter: MeterLeg
    legs: list[tuple[BinLeg, float]]      # (leg, stake)
    p_pos: float
    ev: float
    worst: float
    worst_at: int
    outlay: float
    rate_assumed: bool

    def combined(self, runs: int) -> float:
        return self.meter.pnl(runs) + sum(l.pnl(runs, s) for l, s in self.legs)


def score(meter: MeterLeg, legs: list[tuple[BinLeg, float]], pmf: list[float],
          rmax: int) -> Structure:
    p_pos = ev = 0.0
    worst = (1e18, 0)
    for r in range(rmax + 1):
        c = meter.pnl(r) + sum(l.pnl(r, s) for l, s in legs)
        pr = pmf[r] if r < len(pmf) else 0.0
        ev += pr * c
        if c > 0:
            p_pos += pr
        if c < worst[0]:
            worst = (c, r)
    outlay = sum(s for _, s in legs)
    return Structure(meter, legs, round(p_pos, 4), round(ev, 2),
                     round(worst[0], 2), worst[1], outlay,
                     any(l.rate_assumed for l, _ in legs))


def _stake_grid(meter: MeterLeg) -> list[float]:
    """Candidate stakes per binary leg, scaled to the meter's exposure so a lump-sum
    binary can actually move the combined curve."""
    base = meter.stake * meter.line          # ~ the meter's max swing
    return [round(base * f) for f in (0.25, 0.5, 0.75, 1.0, 1.5)]


# ── Analysis (pure — returns data, no printing) ──────────────────────────────

@dataclass
class Analysis:
    """Everything the CLI and the Streamlit tab both need. `status` is 'ok',
    'no_ladder' (player not lined / suspended) or 'no_edge'."""
    status: str
    match: str
    score: str
    overs: str
    meter: MeterLeg
    cdf: list                      # [(line, P(runs>line)), ...]
    pmf: list                      # market pmf over 0..rmax (empty if no ladder)
    exp_runs: float
    band: tuple                    # (lo, hi) 80% mass band
    baseline: "Structure | None"
    stacks: list                   # ranked Structures beating the baseline
    all_legs: list                 # binary legs found (for the no-ladder case)
    rmax: int


def analyse(player: str, mline: float, mside: str, mstake: float,
            max_legs: int, rmax: int, top: int) -> Analysis:
    """Pure engine: read the live feed, build the market distribution, rank stacks.

    Shared by the CLI (`run`) and the dashboard tab so the two can never diverge on
    the maths. Never raises on missing data — returns a status the caller renders."""
    try:
        d = json.loads((LIVE / "live_odds.json").read_text(encoding="utf-8"))
    except Exception:
        d = {}
    meter = MeterLeg(mline, mside, mstake)
    legs, cdf = load_player_legs(player)
    meta = dict(match=d.get("active", ""), score=d.get("score", ""),
                overs=d.get("overs", ""))

    if not cdf:
        return Analysis("no_ladder", meta["match"], meta["score"], meta["overs"],
                        meter, [], [], 0.0, (0, 0), None, [], legs, rmax)

    pmf = build_pmf(cdf, rmax)
    exp_runs = sum(r * pmf[r] for r in range(len(pmf)))
    band_lo = min(r for r in range(len(pmf)) if sum(pmf[:r + 1]) >= 0.10)
    band_hi = min(r for r in range(len(pmf)) if sum(pmf[:r + 1]) >= 0.90)
    base = score(meter, [], pmf, rmax)

    grid = _stake_grid(meter)
    cands: list[Structure] = []
    for k in range(1, max_legs + 1):
        for combo in itertools.combinations(legs, k):
            for stakes in itertools.product(grid, repeat=k):
                cands.append(score(meter, list(zip(combo, stakes)), pmf, rmax))
    cands.sort(key=lambda s: (not s.rate_assumed, round(s.p_pos, 3), s.ev), reverse=True)

    stacks, seen = [], set()
    for st in cands:
        if st.p_pos <= base.p_pos and st.ev <= base.ev:
            continue                                   # must beat the naked meter
        sig = tuple(sorted((l.label, s) for l, s in st.legs))
        if sig in seen:
            continue
        seen.add(sig)
        stacks.append(st)
        if len(stacks) >= top:
            break

    return Analysis("ok" if stacks else "no_edge", meta["match"], meta["score"],
                    meta["overs"], meter, cdf, pmf, exp_runs, (band_lo, band_hi),
                    base, stacks, legs, rmax)


# ── Report (CLI) ──────────────────────────────────────────────────────────────

def run(player: str, mline: float, mside: str, mstake: float,
        max_legs: int, rmax: int, top: int) -> None:
    a = analyse(player, mline, mside, mstake, max_legs, rmax, top)
    meter = a.meter

    print("=" * 74)
    print(f"METER STACK  |  {a.match}  |  {a.score} {a.overs}")
    print(f"Anchor: {meter.label}")
    print(f"  naked meter: {'+Rs%d per run above' % mstake if mside=='yes' else '+Rs%d per run below' % mstake} "
          f"{mline:g}; breakeven at {mline:g}")
    print("=" * 74)

    if a.status == "no_ladder":
        print("\nNo premium run ladder for this player yet -> cannot derive the market")
        print("run distribution. Wait for the SkyExch(Prem) over/under lines to appear,")
        print("or the player may not be at the crease.")
        if a.all_legs:
            print("\nBinary legs that DO exist (no distribution to score them on):")
            for l in a.all_legs:
                print(f"  {l.label}")
        return

    print(f"\nMarket run distribution (de-vigged from {len(a.cdf)} premium lines):")
    print(f"  E[runs] = {a.exp_runs:.1f}   |   " +
          "  ".join(f"P(>{L:g})={s:.0%}" for L, s in a.cdf))
    print(f"  80% of the mass is in [{a.band[0]}, {a.band[1]}] runs")

    base = a.baseline
    print(f"\nBaseline (meter alone): P(net+)={base.p_pos:.0%}  EV=Rs{base.ev:+.0f}  "
          f"worst Rs{base.worst:+.0f} @ {base.worst_at} runs")

    print(f"\nTOP {top} STACKS (ranked by P(net positive), then EV):")
    print("-" * 74)
    for st in a.stacks:
        _print_structure(st, base, rmax)
    if not a.stacks:
        print("  No stack beats the naked meter on this distribution — the binary lines")
        print("  are priced in line with the meter. The edge, if any, is not here now.")

    print("\nNOTE on re-entry: this is the STATIC structure. If he clears an early line")
    print("(e.g. reaches 24), fresh binary lines open higher and you can add a YES then")
    print("at better-conditioned odds — raising P(net+) beyond what is shown. Re-run this")
    print("tool after each line clears; the roll is not modelled here.")

    print("\n" + "=" * 74)
    print("Distribution is the MARKET's own (de-vigged ladder), not a forecast. Ties/NR")
    print("ignored. [rate?] legs assume evens — verify on screen. Static only.")


def _print_structure(st: Structure, base: Structure, rmax: int) -> None:
    flag = "  [RATE ASSUMED]" if st.rate_assumed else ""
    print(f"\n  P(net+)={st.p_pos:.0%}  EV=Rs{st.ev:+.0f}  worst Rs{st.worst:+.0f}@{st.worst_at}r"
          f"  outlay Rs{st.outlay:.0f}{flag}")
    print(f"    {st.meter.label}")
    for l, s in st.legs:
        print(f"    + Rs{s:.0f} on {l.label}")
    pts = sorted(set([0, int(st.meter.line) - 5, int(st.meter.line),
                      int(st.meter.line) + 5, int(st.meter.line) + 15, rmax]))
    cells = "  ".join(f"{r}r:{st.combined(r):+.0f}" for r in pts if 0 <= r <= rmax)
    print(f"    curve: {cells}")


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[1])
    ap.add_argument("--player", required=True)
    ap.add_argument("--meter-line", type=float, required=True)
    ap.add_argument("--meter-side", choices=["yes", "no"], default="no")
    ap.add_argument("--meter-stake", type=float, default=100.0, help="Rs per run")
    ap.add_argument("--max-legs", type=int, default=2, help="binary legs to stack (1-3)")
    ap.add_argument("--rmax", type=int, default=90)
    ap.add_argument("--top", type=int, default=6)
    args = ap.parse_args()
    run(args.player, args.meter_line, args.meter_side, args.meter_stake,
        max(1, min(3, args.max_legs)), args.rmax, args.top)


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    main()
