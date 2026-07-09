"""
Layer 3: MATCH SIMULATION (Monte Carlo, ball by ball)
Layer 4: PRICING (win probability -> fair odds -> edge vs the market)

For each delivery we blend three distributions:
    league baseline (for the phase)  x  batter effect  x  bowler effect
A batter effect >1 for sixes means "this batter hits sixes more often than
the league average in this phase"; same idea for bowlers. Multiply, renormalise,
draw an outcome. Play out 20 overs / 10 wickets, twice, count who wins.

Deliberate simplifications (real syndicates model all of these):
  - no venue/pitch effect, no toss, no dew
  - batting order is fixed; no promotion of hitters when behind the rate
  - second innings has no "chase pressure" adjustment
  - bowlers bowl a fixed rotation (4 overs each, best at death)
"""
import numpy as np
import pandas as pd

OUTCOMES = ["0", "1", "2", "3", "4", "6", "W"]
RUNS = np.array([0, 1, 2, 3, 4, 6, 0])
PHASE_OF_OVER = ["powerplay"] * 6 + ["middle"] * 9 + ["death"] * 5
EPS = 1e-9


class Engine:
    def __init__(self, baseline_csv="baseline.csv",
                 bat_csv="batter_ratings.csv", bowl_csv="bowler_ratings.csv"):
        self.base = pd.read_csv(baseline_csv, index_col=0)[OUTCOMES]
        self.bat = pd.read_csv(bat_csv, index_col=[0, 1])
        self.bowl = pd.read_csv(bowl_csv, index_col=[0, 1])
        # pre-compute effect ratios: player distribution / baseline distribution
        self._bat_eff, self._bowl_eff = {}, {}
        for (name, phase), row in self.bat[OUTCOMES].iterrows():
            self._bat_eff[(name, phase)] = row.values / (self.base.loc[phase].values + EPS)
        for (name, phase), row in self.bowl[OUTCOMES].iterrows():
            self._bowl_eff[(name, phase)] = row.values / (self.base.loc[phase].values + EPS)
        self._ones = np.ones(len(OUTCOMES))

    def ball_probs(self, batter, bowler, phase):
        p = self.base.loc[phase].values.copy()
        p *= self._bat_eff.get((batter, phase), self._ones)
        p *= self._bowl_eff.get((bowler, phase), self._ones)
        return p / p.sum()

    # ------------------------------------------------------------------ #
    def sim_innings(self, batting_xi, bowling_attack, rng, target=None):
        """batting_xi: 11 names in order. bowling_attack: 5 names (4 overs each,
        listed weakest-first so the last names bowl the death overs)."""
        # simple rotation: overs 0..19 assigned so attack[-1], attack[-2] share death
        over_bowler = self._bowling_plan(bowling_attack)
        runs, wkts = 0, 0
        striker, non_striker, next_bat = 0, 1, 2
        for over in range(20):
            phase = PHASE_OF_OVER[over]
            bowler = over_bowler[over]
            for _ in range(6):                       # ignore wides/no-balls
                probs = self.ball_probs(batting_xi[striker], bowler, phase)
                out = rng.choice(7, p=probs)
                if OUTCOMES[out] == "W":
                    wkts += 1
                    if wkts == 10:
                        return runs, wkts
                    striker = next_bat
                    next_bat += 1
                else:
                    r = RUNS[out]
                    runs += r
                    if r % 2 == 1:
                        striker, non_striker = non_striker, striker
                if target is not None and runs > target:
                    return runs, wkts
            striker, non_striker = non_striker, striker   # change of ends
        return runs, wkts

    @staticmethod
    def _bowling_plan(attack):
        """5 bowlers x 4 overs. Death specialists (last two names) take
        overs 16-20 and the new-ball overs alternate among the rest."""
        a, b, c, d, e = attack
        return [d, e, d, e, a, b,          # powerplay
                a, b, c, a, b, c, c, a, b, # middle
                d, e, d, e, c][0:20]       # death (d,e = death bowlers)

    # ------------------------------------------------------------------ #
    def sim_match(self, team1, team2, n=5000, seed=42):
        """team = dict(name=..., xi=[11 batters in order], attack=[5 bowlers]).
        Team1 bats first. Returns win prob for each team + score distributions."""
        rng = np.random.default_rng(seed)
        w1 = w2 = ties = 0
        first_scores, margins = [], []
        for _ in range(n):
            s1, _ = self.sim_innings(team1["xi"], team2["attack"], rng)
            s2, _ = self.sim_innings(team2["xi"], team1["attack"], rng, target=s1)
            first_scores.append(s1)
            if s2 > s1:   w2 += 1
            elif s2 < s1: w1 += 1
            else:         ties += 1
        return {
            "p1": w1 / n, "p2": w2 / n, "p_tie": ties / n,
            "first_innings_scores": np.array(first_scores),
        }


# ---------------------- Layer 4: pricing helpers ------------------------- #
def fair_odds(p):
    return 1.0 / p if p > 0 else float("inf")


def edge_and_kelly(p_model, market_odds):
    """Expected value per unit staked, and Kelly-optimal stake fraction."""
    b = market_odds - 1.0
    ev = p_model * b - (1 - p_model)
    kelly = max(0.0, (p_model * b - (1 - p_model)) / b) if b > 0 else 0.0
    return ev, kelly
