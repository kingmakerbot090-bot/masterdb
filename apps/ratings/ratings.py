"""
Layer 2: PLAYER RATINGS
For every batter and bowler, estimate their per-ball OUTCOME DISTRIBUTION
in each phase of the innings: P(dot), P(1), P(2), P(3), P(4), P(6), P(out).

Key idea #1 (context): the same player behaves differently in the powerplay
vs the death overs, so everything is split by phase.

Key idea #2 (shrinkage): small samples lie. A batter seen for 25 balls gets
pulled almost all the way back to the league-average distribution; a batter
seen for 3,000 balls keeps his own numbers. Weight = n / (n + K).
This is the simplest form of the Bayesian updating real syndicates use.
"""
import pandas as pd
import numpy as np

OUTCOMES = ["0", "1", "2", "3", "4", "6", "W"]
K_BAT = 300      # shrinkage constants: ~how many balls before we trust a player
K_BOWL = 300


def outcome_col(df):
    """Map each legal delivery to one of the 7 outcomes."""
    out = df["runs_bat"].astype(str)
    out = out.where(out.isin(["0", "1", "2", "3", "4", "6"]), "1")  # rare 5s -> 1
    out = out.where(df["wicket"] == 0, "W")
    return out


def build_ratings(deliveries_csv):
    df = pd.read_csv(deliveries_csv)
    df = df[df["illegal"] == 0].copy()          # model legal balls only
    df["outcome"] = outcome_col(df)

    # --- League baseline: outcome distribution per phase --------------------
    baseline = (df.groupby(["phase", "outcome"], observed=True).size()
                  .unstack(fill_value=0)
                  .reindex(columns=OUTCOMES, fill_value=0))
    baseline = baseline.div(baseline.sum(axis=1), axis=0)

    # --- Per-player raw distributions per phase ------------------------------
    def player_table(group_col, K):
        counts = (df.groupby([group_col, "phase", "outcome"], observed=True).size()
                    .unstack(fill_value=0)
                    .reindex(columns=OUTCOMES, fill_value=0))
        n = counts.sum(axis=1)
        raw = counts.div(n, axis=0)
        # shrink toward the baseline for that phase
        w = (n / (n + K)).values.reshape(-1, 1)
        base_for_rows = baseline.loc[counts.index.get_level_values("phase")].values
        shrunk = w * raw.values + (1 - w) * base_for_rows
        result = pd.DataFrame(shrunk, index=counts.index, columns=OUTCOMES)
        result["balls"] = n
        return result

    batters = player_table("batter", K_BAT)
    bowlers = player_table("bowler", K_BOWL)
    return baseline, batters, bowlers


if __name__ == "__main__":
    baseline, batters, bowlers = build_ratings("deliveries.csv")
    baseline.to_csv("baseline.csv")
    batters.to_csv("batter_ratings.csv")
    bowlers.to_csv("bowler_ratings.csv")

    print("League baseline per-ball outcome probabilities by phase:\n")
    print(baseline.round(3).to_string())

    # sanity check: who are the most dangerous death-overs batters (min 200 balls)?
    d = batters.xs("death", level="phase")
    d = d[d["balls"] >= 200].copy()
    d["exp_runs_per_ball"] = (d["1"] + 2*d["2"] + 3*d["3"] + 4*d["4"] + 6*d["6"])
    print("\nTop 8 death-overs batters by expected runs/ball (min 200 balls):")
    print(d.sort_values("exp_runs_per_ball", ascending=False)
           .head(8)[["exp_runs_per_ball", "W", "balls"]].round(3).to_string())
