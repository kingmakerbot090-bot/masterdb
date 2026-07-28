"""Step 2: simplest pre-match fair-odds model.

Pre-match win probability for the team batting first, via logistic regression on
a few features that are all knowable *before the first ball*:

* ``elo_diff``   -- team-strength proxy: chronological Elo of (bats-first team)
  minus (bowls-first team), using each team's rating *before* this match.
* ``a_won_toss`` -- did the bats-first team win the toss (they either chose to
  bat, or the opponent put them in).
* ``home_adv``   -- +1 if the match is at the bats-first team's home, -1 if at
  the opponent's, else 0 (from a static franchise->home-city map; structural,
  not outcome-derived).

P(win) -> fair odds = 1 / P. Validated walk-forward (train on seasons < n, test
on season n -- never shuffled across time, per .claude/skills/no-leakage-
discipline). "Done" = beats the coin-flip Brier (0.25) on held-out seasons with
a sane calibration plot.

Why this is leakage-safe by construction:

* Elo is updated by walking matches in date order; the rating used as a feature
  for match M is the rating *as of just before* M -- it can only reflect earlier
  results. (test_no_leakage corrupts future results and asserts M's Elo is
  unchanged.)
* The logistic regression for season n is fit only on matches from earlier
  seasons. The scaler is fit on the training fold only (inside the pipeline).
"""
from __future__ import annotations

from dataclasses import dataclass

import numpy as np
import pandas as pd
from sklearn.linear_model import LogisticRegression
from sklearn.metrics import brier_score_loss, log_loss
from sklearn.pipeline import Pipeline
from sklearn.preprocessing import StandardScaler

from ingest.cricsheet import BALL_BY_BALL_PARQUET, DATA_DIR, MATCHES_PARQUET
from ingest.odds import normalize_team

INITIAL_ELO = 1500.0
K_FACTOR = 20.0  # textbook default; IPL is ~coin-flip so tuning barely moves it
SEASON_REGRESSION = 0.0  # no inter-season shrinkage (kept as a knob)
FEATURE_COLS = ["elo_diff", "a_won_toss", "home_adv"]
PREDICTIONS_PARQUET = DATA_DIR / "prematch_predictions.parquet"
CALIBRATION_PNG = DATA_DIR / "calibration.png"

# Static, domain-knowledge home cities (canonical team names). Structural fact,
# not derived from results -> no leakage. Neutral venues (UAE/SA/COVID years)
# simply match nobody, giving home_adv = 0.
HOME_CITIES: dict[str, set[str]] = {
    "Chennai Super Kings": {"Chennai"},
    "Mumbai Indians": {"Mumbai"},
    "Kolkata Knight Riders": {"Kolkata"},
    "Royal Challengers Bangalore": {"Bangalore", "Bengaluru"},
    "Sunrisers Hyderabad": {"Hyderabad"},
    "Deccan Chargers": {"Hyderabad"},
    "Delhi Capitals": {"Delhi"},
    "Punjab Kings": {"Chandigarh", "Mohali", "Dharamsala"},
    "Rajasthan Royals": {"Jaipur"},
    "Gujarat Titans": {"Ahmedabad"},
    "Gujarat Lions": {"Rajkot"},
    "Lucknow Super Giants": {"Lucknow"},
    "Pune Warriors": {"Pune"},
    "Rising Pune Supergiants": {"Pune"},
    "Kochi Tuskers Kerala": {"Kochi"},
}


# --------------------------------------------------------------------------- #
# Match table: one decided match per row, "team_a" = the side batting first
# --------------------------------------------------------------------------- #

def load_decided_matches(
    matches_path=MATCHES_PARQUET, ball_by_ball_path=BALL_BY_BALL_PARQUET
) -> pd.DataFrame:
    """Decided matches in chronological order, framed around the bats-first team.

    Drops no-result/tie matches (no winner). Team names are canonicalised so a
    franchise keeps one Elo across renames (Daredevils->Capitals, etc.).
    """
    m = pd.read_parquet(matches_path)
    bbb = pd.read_parquet(ball_by_ball_path)

    # Bats-first team = batting side of innings 1.
    inn1 = (
        bbb[bbb["innings"] == 1]
        .groupby("match_id")["innings_team"]
        .first()
        .rename("bats_first")
    )
    m = m.merge(inn1, on="match_id", how="left")

    for col in ["team1", "team2", "winner", "toss_winner", "bats_first"]:
        m[col] = m[col].map(normalize_team)

    m = m[m["winner"].notna() & m["bats_first"].notna()].copy()

    m["team_a"] = m["bats_first"]
    m["team_b"] = np.where(m["team_a"] == m["team1"], m["team2"], m["team1"])
    # Guard: team_a must be one of the two teams.
    m = m[(m["team_a"] == m["team1"]) | (m["team_a"] == m["team2"])].copy()
    m["y"] = (m["winner"] == m["team_a"]).astype(int)

    # Chronological order + a season index ordered by each season's first match.
    m["date"] = pd.to_datetime(m["date"])
    season_order = m.groupby("season")["date"].min().sort_values()
    season_idx = {s: i for i, s in enumerate(season_order.index)}
    m["season_idx"] = m["season"].map(season_idx)
    m = m.sort_values(["date", "match_id"]).reset_index(drop=True)
    return m[
        ["match_id", "date", "season", "season_idx", "city",
         "team_a", "team_b", "toss_winner", "winner", "y"]
    ]


# --------------------------------------------------------------------------- #
# Point-in-time Elo
# --------------------------------------------------------------------------- #

def _expected(elo_a: float, elo_b: float) -> float:
    return 1.0 / (1.0 + 10 ** ((elo_b - elo_a) / 400.0))


def add_elo_features(
    df: pd.DataFrame, k: float = K_FACTOR, season_regression: float = SEASON_REGRESSION
) -> pd.DataFrame:
    """Attach pre-match Elo of both teams, computed strictly chronologically.

    For each match the rating *before* the game is recorded as the feature, then
    ratings are updated from the result. Between seasons ratings are regressed
    toward the mean to reflect roster turnover. Pure function of earlier rows.
    """
    df = df.sort_values(["date", "match_id"]).reset_index(drop=True)
    ratings: dict[str, float] = {}
    elo_a_pre = np.empty(len(df))
    elo_b_pre = np.empty(len(df))
    prev_season_idx = None

    for i, row in enumerate(df.itertuples(index=False)):
        if season_regression and prev_season_idx is not None and row.season_idx != prev_season_idx:
            for t in ratings:
                ratings[t] = INITIAL_ELO + (1 - season_regression) * (ratings[t] - INITIAL_ELO)
        prev_season_idx = row.season_idx

        ra = ratings.get(row.team_a, INITIAL_ELO)
        rb = ratings.get(row.team_b, INITIAL_ELO)
        elo_a_pre[i] = ra
        elo_b_pre[i] = rb

        exp_a = _expected(ra, rb)
        ratings[row.team_a] = ra + k * (row.y - exp_a)
        ratings[row.team_b] = rb + k * ((1 - row.y) - (1 - exp_a))

    df = df.copy()
    df["elo_a_pre"] = elo_a_pre
    df["elo_b_pre"] = elo_b_pre
    df["elo_diff"] = df["elo_a_pre"] - df["elo_b_pre"]
    return df


def _home_adv(row) -> int:
    if row.city in HOME_CITIES.get(row.team_a, set()):
        return 1
    if row.city in HOME_CITIES.get(row.team_b, set()):
        return -1
    return 0


def build_feature_table(df: pd.DataFrame) -> pd.DataFrame:
    """Full feature table (Elo + toss + home), ready for walk-forward fitting."""
    df = add_elo_features(df)
    df["a_won_toss"] = (df["toss_winner"] == df["team_a"]).astype(int)
    df["home_adv"] = df.apply(_home_adv, axis=1)
    return df


# --------------------------------------------------------------------------- #
# Walk-forward training + prediction
# --------------------------------------------------------------------------- #

def _new_model() -> Pipeline:
    return Pipeline(
        [
            ("scale", StandardScaler()),
            ("lr", LogisticRegression(C=1.0, max_iter=1000)),
        ]
    )


def walk_forward(
    feat: pd.DataFrame, feature_cols=FEATURE_COLS, start_season_idx: int = 3
) -> pd.DataFrame:
    """Train on all earlier seasons, predict each test season. Out-of-sample.

    Returns one row per test match with the model's P(team_a wins) and the
    implied fair odds for both sides.
    """
    out = []
    test_seasons = sorted(s for s in feat["season_idx"].unique() if s >= start_season_idx)
    for sidx in test_seasons:
        train = feat[feat["season_idx"] < sidx]
        test = feat[feat["season_idx"] == sidx]
        if train.empty or test.empty:
            continue
        model = _new_model()
        model.fit(train[feature_cols], train["y"])
        p_a = model.predict_proba(test[feature_cols])[:, 1]
        block = test[["match_id", "date", "season", "season_idx",
                      "team_a", "team_b", "y"]].copy()
        block["p_team_a"] = p_a
        block["fair_odds_a"] = 1.0 / p_a
        block["fair_odds_b"] = 1.0 / (1.0 - p_a)
        # base rate from the training fold only (a fair, leakage-free baseline)
        block["base_rate"] = train["y"].mean()
        out.append(block)
    return pd.concat(out, ignore_index=True)


# --------------------------------------------------------------------------- #
# Metrics + calibration
# --------------------------------------------------------------------------- #

@dataclass
class EvalResult:
    n: int
    brier: float
    brier_coinflip: float
    brier_baserate: float
    logloss: float
    accuracy: float

    def beats_coinflip(self) -> bool:
        return self.brier < self.brier_coinflip


def evaluate(preds: pd.DataFrame) -> EvalResult:
    y = preds["y"].to_numpy()
    p = preds["p_team_a"].to_numpy()
    return EvalResult(
        n=len(preds),
        brier=brier_score_loss(y, p),
        brier_coinflip=float(np.mean((y - 0.5) ** 2)),
        brier_baserate=brier_score_loss(y, preds["base_rate"].to_numpy()),
        logloss=log_loss(y, np.clip(p, 1e-6, 1 - 1e-6)),
        accuracy=float(np.mean((p >= 0.5) == (y == 1))),
    )


def calibration_table(preds: pd.DataFrame, bins: int = 10) -> pd.DataFrame:
    """Predicted vs observed win rate per probability bin."""
    p = preds["p_team_a"]
    edges = np.linspace(0, 1, bins + 1)
    b = pd.cut(p, edges, include_lowest=True)
    g = preds.groupby(b, observed=True)
    return pd.DataFrame(
        {
            "n": g.size(),
            "pred_mean": g["p_team_a"].mean(),
            "obs_rate": g["y"].mean(),
        }
    ).reset_index(drop=True)


def save_calibration_plot(preds: pd.DataFrame, path=CALIBRATION_PNG, bins: int = 10) -> None:
    import matplotlib

    matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    cal = calibration_table(preds, bins=bins)
    ev = evaluate(preds)
    fig, ax = plt.subplots(figsize=(6, 6))
    ax.plot([0, 1], [0, 1], "k--", lw=1, label="perfect calibration")
    ax.plot(cal["pred_mean"], cal["obs_rate"], "o-", label="model")
    for _, r in cal.iterrows():
        ax.annotate(int(r["n"]), (r["pred_mean"], r["obs_rate"]),
                    textcoords="offset points", xytext=(4, -8), fontsize=7)
    ax.set_xlabel("Predicted P(bats-first team wins)")
    ax.set_ylabel("Observed win rate")
    ax.set_title(
        f"Pre-match calibration (walk-forward, n={ev.n})\n"
        f"Brier {ev.brier:.4f} vs coin-flip {ev.brier_coinflip:.4f}"
    )
    ax.legend(loc="upper left")
    ax.set_aspect("equal")
    fig.tight_layout()
    fig.savefig(path, dpi=120)
    plt.close(fig)


# --------------------------------------------------------------------------- #
# Entry point
# --------------------------------------------------------------------------- #

def run() -> tuple[pd.DataFrame, EvalResult]:
    matches = load_decided_matches()
    feat = build_feature_table(matches)
    preds = walk_forward(feat)
    ev = evaluate(preds)
    preds.to_parquet(PREDICTIONS_PARQUET, index=False)
    save_calibration_plot(preds)
    return preds, ev


def main() -> None:
    preds, ev = run()
    print(f"Walk-forward out-of-sample predictions: n={ev.n}")
    print(f"  Brier (model)     : {ev.brier:.4f}")
    print(f"  Brier (coin-flip) : {ev.brier_coinflip:.4f}  <- must beat this")
    print(f"  Brier (base rate) : {ev.brier_baserate:.4f}")
    print(f"  Log loss          : {ev.logloss:.4f}")
    print(f"  Accuracy          : {ev.accuracy:.3f}")
    print(f"  Beats coin-flip   : {ev.beats_coinflip()}")
    print()
    print("Per-season Brier:")
    for sidx, g in preds.groupby("season_idx"):
        season = g["season"].iloc[0]
        print(f"   {season:8} n={len(g):3d}  Brier={brier_score_loss(g['y'], g['p_team_a']):.4f}")
    print()
    print(f"Predictions -> {PREDICTIONS_PARQUET}")
    print(f"Calibration plot -> {CALIBRATION_PNG}")


if __name__ == "__main__":
    main()
