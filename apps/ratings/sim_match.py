"""
sim_match.py — pre-match player sim for one fixture, vs the live player lines.

EXPERIMENTAL / INFORMATIONAL: the sim's player-runs output did NOT beat the market in
validation (corr ~0). These are pitch-aware leans to CONTEXT the lines, NOT proven +EV
bets. The real edge is the arb bot. Labeled accordingly.

Edit INDIA_XI / ENG_XI + attacks (official XI at ~9:35). Run: python sim_match.py
"""
from __future__ import annotations

import re
import sys
from pathlib import Path

import numpy as np

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "edge_dashboard"))
sys.path.insert(0, str(HERE.parent / "edge_dashboard" / "backtest"))
import live_bridge
import resolve_names as RN
import value_bets
from sim_markets import MarketEngine, p_under

VENUE = "Trent Bridge, Nottingham"
# Data has too few recent T20s here, so the data-driven factor is ~1.0. The web pitch
# report (road: avg 175-180 vs global 142, short boundaries, fast outfield) sets this.
VENUE_FACTOR_OVERRIDE = 1.12    # from pitch report; used only if data factor is ~neutral
# CONFIRMED XIs, 3rd T20I. India won toss, elected to BOWL -> ENGLAND BAT FIRST, India chase.
ENG_XI = ["Phil Salt", "Jos Buttler", "Harry Brook", "Jacob Bethell", "Tom Banton",
          "Sam Curran", "Will Jacks", "Liam Dawson", "Jofra Archer", "Adil Rashid", "Josh Tongue"]
INDIA_XI = ["Abhishek Sharma", "Sooryavanshi", "Ishan Kishan", "Shreyas Iyer", "Shivam Dube",
            "Tilak Varma", "Axar Patel", "Harshit Rana", "Prince Yadav", "Arshdeep Singh",
            "Varun Chakravarthy"]
IND_ATTACK = ["Axar Patel", "Harshit Rana", "Arshdeep Singh", "Varun Chakravarthy", "Prince Yadav"]
ENG_ATTACK = ["Liam Dawson", "Will Jacks", "Sam Curran", "Adil Rashid", "Jofra Archer"]


def resolve_xi(names, idx, ov, al):
    out = []
    for n in names:
        cric, st = RN.resolve(n, idx, ov, al)
        out.append(cric if cric else n)     # unresolved -> raw name -> sim uses baseline
    return out


def live_player_lines():
    """surname -> line, from the live premium player-runs quotes ('surname X.X run')."""
    snap = live_bridge.get_snapshot()
    lines = {}
    if snap:
        for p in snap.premiums:
            m = re.match(r"([a-z]+)\s+([\d.]+)\s*run", p.event.lower())
            if m:
                lines[m.group(1)] = float(m.group(2))
    return lines, (snap.match if snap else "")


def main():
    eng = MarketEngine()
    # build the name-resolver index from the rated batter names
    rated = list(eng.bat.index.get_level_values(0).unique())
    idx = {"by_surname": {}, "by_last": {}}
    for nm in rated:
        pn = RN.parse_name(nm)
        if not pn:
            continue
        rec = {"name": nm, "first_initial": RN._cric_first_initial(nm), "n": 1}
        idx["by_surname"].setdefault(pn[0], []).append(rec)
        idx["by_last"].setdefault(pn[0].split()[-1], []).append(rec)
    ov, al = RN.load_overrides(), RN.load_aliases()

    vfac = eng.venue_factor(VENUE)
    if abs(vfac - 1.0) < 0.02:              # data lacks this ground -> use pitch-report factor
        vfac = VENUE_FACTOR_OVERRIDE
    ind = resolve_xi(INDIA_XI, idx, ov, al)
    en = resolve_xi(ENG_XI, idx, ov, al)
    ia = resolve_xi(IND_ATTACK, idx, ov, al)
    ea = resolve_xi(ENG_ATTACK, idx, ov, al)
    print(f"venue: {VENUE}  -> sim factor {vfac:.2f}  ({'road/high-scoring' if vfac>1.03 else 'neutral' if vfac>0.97 else 'bowling deck'})")
    unres = [INDIA_XI[i] for i, c in enumerate(ind) if c == INDIA_XI[i]] + \
            [ENG_XI[i] for i, c in enumerate(en) if c == ENG_XI[i]]
    print(f"unrated (sim uses league-average for these): {unres}")

    # COUPLED sim: England bats first (no target), India chases England's score.
    N = 2500
    rng = np.random.default_rng(0)
    eng_pr = np.zeros((N, len(en))); ind_pr = np.zeros((N, len(ind)))
    eng_tot = np.zeros(N); ind_tot = np.zeros(N)
    for i in range(N):
        s1, epr, _, _ = eng._innings(en, ia, rng, vfac=vfac)                 # ENG vs IND attack
        s2, ipr, _, _ = eng._innings(ind, ea, rng, target=s1, vfac=vfac)     # IND chases s1
        eng_pr[i], ind_pr[i], eng_tot[i], ind_tot[i] = epr, ipr, s1, s2

    lines, match = live_player_lines()
    print(f"\nlive match: {match} | player-run lines up: {len(lines)}  {dict(lines)}")
    print(f"sim: England (bat 1st) median {np.median(eng_tot):.0f} | "
          f"India chase median {np.median(ind_tot):.0f} "
          f"(India win {100*np.mean(ind_tot>eng_tot):.0f}%)\n")

    print("EXPERIMENTAL player-runs leans (sim vs LIVE line) -- NOT validated, CONTEXT only.")
    print("lay-EV assumes ~even-money session price; the arbs are the real edge.")
    print(f"{'player':17}{'pos':>4}{'sim_med':>8}{'line':>7}{'P(under)':>10}  lean")
    for xi, prm, tag in [(en, eng_pr, 'ENG bat1'), (ind, ind_pr, 'IND chase')]:
        print(f"-- {tag} --")
        for j, cric in enumerate(xi[:7]):
            d = prm[:, j]
            sur = RN.parse_name(cric)[0].split()[-1] if RN.parse_name(cric) else ""
            line = lines.get(sur)
            med = float(np.median(d))
            if line is not None:
                pu = p_under(d, line)
                ev = (pu * 1.0 - (1 - pu)) * 100          # lay at even money
                side = "LAY" if pu >= 0.57 else ("BACK" if pu <= 0.43 else None)
                lean = f"{side} EV{(ev if side=='LAY' else -ev):+.0f}%" if side else "hold"
                if side:                                   # record actionable value bets
                    value_bets.record(match, cric, cric, side, line, pu, med)
                print(f"{cric[:17]:17}{j+1:>4}{med:>8.0f}{line:>7.1f}{pu:>9.2f}   {lean}")
            else:
                print(f"{cric[:17]:17}{j+1:>4}{med:>8.0f}{'--':>7}{'--':>10}   (no live line yet)")
    print("\nmore lines appear as the innings nears; re-run to refresh. Run arb_bot.py --watch for the LOCKS.")


if __name__ == "__main__":
    main()
