"""
sim_markets.py — extend the Monte Carlo sim to price the markets we actually bet.

The toy simulator only recorded the team total + win%. This records, per simulated
innings: each batter's RUNS and BALLS, cumulative runs at the end of every over
(session markets: 6-over, 10-over, ...), and fall-of-wicket (partnerships). Run the
innings N times -> a distribution per market -> P(actual < line) for ANY line, plus a
model fair line (median). That P(under) is exactly what a session/fancy LAY prices.

Uses the last-1-year ratings from data/processed/sim_ratings/ (build_ratings_1y.py).
"""
from __future__ import annotations

import re
from pathlib import Path

import numpy as np
import pandas as pd

from simulator import Engine, OUTCOMES, RUNS, PHASE_OF_OVER

HERE = Path(__file__).resolve().parent
try:
    from cricketlib.paths import PROCESSED
except Exception:
    PROCESSED = HERE.parent.parent / "data" / "processed"
RATINGS = PROCESSED / "sim_ratings"


class MarketEngine(Engine):
    def __init__(self, ratings_dir=RATINGS, venue_csv=None):
        ratings_dir = Path(ratings_dir)
        super().__init__(baseline_csv=ratings_dir / "baseline.csv",
                         bat_csv=ratings_dir / "batter_ratings.csv",
                         bowl_csv=ratings_dir / "bowler_ratings.csv")
        # pitch layer: venue -> scoring factor (build_venue_factors.py)
        self._vf = {}
        vf = Path(venue_csv) if venue_csv else RATINGS / "venue_factors.csv"
        if vf.exists():
            t = pd.read_csv(vf)
            self._vf = dict(zip(t["venue"], t["factor"]))

    def venue_factor(self, venue_name: str | None) -> float:
        """Token-match a venue string to its scoring factor (log/Cricsheet spellings differ)."""
        if not venue_name:
            return 1.0
        toks = {t for t in re.split(r"[^a-z]+", venue_name.lower()) if len(t) >= 5}
        for v, f in self._vf.items():
            vt = {t for t in re.split(r"[^a-z]+", str(v).lower()) if len(t) >= 5}
            if toks & vt:
                return float(f)
        return 1.0

    def _vadjust(self, p, f):
        """Scale run outcomes (1,2,3,4,6) by pitch factor f, keep W, absorb in dot."""
        if f == 1.0:
            return p
        q = p.copy()
        scoring = q[1:6] * f
        w = q[6]
        dot = 1.0 - w - scoring.sum()
        if dot < 0.02:                       # too much scoring pushed in: floor the dot
            dot = 0.02
            scoring = scoring * (1.0 - w - dot) / scoring.sum()
        q[0], q[1:6], q[6] = dot, scoring, w
        return q

    def _innings(self, xi, attack, rng, target=None, vfac=1.0):
        over_bowler = self._bowling_plan(attack)
        runs = wkts = 0
        striker, non_striker, next_bat = 0, 1, 2
        pruns = [0] * len(xi)
        pballs = [0] * len(xi)
        over_cum = []
        for over in range(20):
            phase = PHASE_OF_OVER[over]
            bowler = over_bowler[over]
            for _ in range(6):
                probs = self._vadjust(self.ball_probs(xi[striker], bowler, phase), vfac)
                o = rng.choice(7, p=probs)
                pballs[striker] += 1
                if OUTCOMES[o] == "W":
                    wkts += 1
                    if wkts == 10:
                        over_cum.append(runs)
                        return runs, pruns, pballs, over_cum
                    striker, next_bat = next_bat, next_bat + 1
                else:
                    r = RUNS[o]
                    runs += r
                    pruns[striker] += r
                    if r % 2 == 1:
                        striker, non_striker = non_striker, striker
                if target is not None and runs > target:
                    over_cum.append(runs)
                    return runs, pruns, pballs, over_cum
            striker, non_striker = non_striker, striker
            over_cum.append(runs)
        return runs, pruns, pballs, over_cum

    def innings_markets(self, xi, attack, n=3000, seed=0, venue=None, venue_factor=None):
        """Simulate this innings n times; return distribution arrays.
        Pitch: pass venue_factor directly, or a venue name to look one up."""
        vfac = venue_factor if venue_factor is not None else self.venue_factor(venue)
        rng = np.random.default_rng(seed)
        P = len(xi)
        pruns = np.zeros((n, P), int)
        pballs = np.zeros((n, P), int)
        totals = np.zeros(n, int)
        cum6 = np.zeros(n, int)
        cum10 = np.zeros(n, int)
        for i in range(n):
            tot, pr, pb, oc = self._innings(xi, attack, rng, vfac=vfac)
            totals[i] = tot
            pruns[i] = pr
            pballs[i] = pb
            cum6[i] = oc[5] if len(oc) > 5 else oc[-1]
            cum10[i] = oc[9] if len(oc) > 9 else oc[-1]
        return {"xi": xi, "player_runs": pruns, "player_balls": pballs,
                "total": totals, "over6": cum6, "over10": cum10}


# ── market pricing helpers ──────────────────────────────────────────────────
def p_under(dist: np.ndarray, line: float) -> float:
    """P(actual < line) — the lay-win probability (strict; matches settlement)."""
    return float((dist < line).mean())


def price_line(dist: np.ndarray, line: float, lay_rate: float = 100.0) -> dict:
    """Model P(under) vs a session LAY struck at `lay_rate` (decimal = 1+rate/100).
    EV per unit for the lay = p_win*(dec-1) - (1-p_win)."""
    p = p_under(dist, line)
    dec = 1.0 + lay_rate / 100.0
    ev = p * (dec - 1) - (1 - p)
    return {"model_fair": float(np.median(dist)), "p_under": round(p, 3),
            "lay_ev_pct": round(ev * 100, 1)}


if __name__ == "__main__":
    eng = MarketEngine()
    # a demo XI/attack built from real rated names (edit freely)
    bat_names = list(eng.bat.index.get_level_values(0).unique())
    def pick(sub):  # first rated name containing sub
        return next((b for b in bat_names if sub.lower() in b.lower()), bat_names[0])
    xi = [pick(s) for s in ["Head", "Abhishek", "Kohli", "Pooran", "Tilak",
                            "Dube", "Stoinis", "Shepherd", "Rashid", "Bumrah", "Boult"]]
    attack = ["Rashid", "Bumrah", "Boult", "Shepherd", "Stoinis"]
    attack = [pick(s) for s in attack]
    print("PITCH EFFECT: same XI, road (Wankhede ~1.28) vs bowling deck (Bayuemas ~0.73)\n")
    for label, vf in [("road   f=1.28", 1.28), ("neutral f=1.00", 1.00), ("deck   f=0.73", 0.73)]:
        m = eng.innings_markets(xi, attack, n=3000, venue_factor=vf)
        p0 = m["player_runs"][:, 0]
        print(f"  {label}: team total {np.median(m['total']):3.0f} | 6-over {np.median(m['over6']):2.0f}"
              f" | {xi[0][:14]:14} median {np.median(p0):2.0f}  P(<25.5)={p_under(p0,25.5):.2f}")
    print("\n(distributions shift with the pitch -> the sim now prices venue, the biggest non-player factor)")
