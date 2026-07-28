---
name: no-leakage-discipline
description: Use this skill whenever writing or reviewing any code that touches features, model training/fitting, train-test splits, backtesting, evaluation metrics, agent fitness, or betting decisions in this cricket research project. These are non-negotiable integrity rules that protect every finding from lookahead bias and overfitting. Apply before writing the code, not after.
---

# No-Leakage Discipline

Non-negotiable integrity rules for this cricket betting research project. Every
finding is only as trustworthy as the weakest point in the data pipeline that
produced it. Apply these rules **before** writing the code, not as a cleanup pass.

## Rules

1. **Point-in-time only.** At every match/ball decision, the code may use ONLY
   information knowable strictly *before* that moment. Never use a match's own
   result, final score, or any later ball to compute a feature for an earlier
   ball. The `state_at(match_id, ball_n)` contract is the single source of truth
   for what was knowable — features must be derived through it, never by reaching
   into the full match record.

2. **Expanding-window fitting only.** Player traits, team strength, and any model
   parameters are estimated on a rolling/expanding window that ENDS before the
   match being predicted. Never fit on data that includes the match under
   prediction. This is the most common leakage trap — flag it explicitly
   whenever fitting happens.

3. **No time-shuffled validation.** Never use k-fold cross-validation or any split
   that shuffles across time. Use walk-forward only: train on seasons `1..n`,
   test on `n+1`, roll forward. Test sets must be strictly later in time than
   training sets.

4. **Fitness is out-of-sample CLV, never P&L.** Agent/strategy quality is measured
   by Closing Line Value on matches the model never trained on — not by raw
   profit, and never on matches used for fitting or evolution. Raw P&L is a noisy,
   overfittable signal and must never be the optimization target.

5. **De-vig before comparing.** Always strip bookmaker margin from both bet odds
   and closing odds before computing CLV or comparing to fair odds.

6. **The leakage test is a gate, not a formality.** `tests/test_no_leakage.py`
   must pass before any result, metric, or finding is trusted or reported. If a
   new feature or model is added, extend the test to cover it. Run it after any
   change to features, state, fitting, or splits.

## When in doubt

Assume a feature is leaking until proven otherwise. State the point-in-time
justification for every feature in a comment.
