"""Step 1 (part 2): point-in-time match state -- the leakage firewall.

`state_at(match_id, ball_n)` is the single source of truth for "what was
knowable strictly *before* delivery ``ball_n`` was bowled" (see
``.claude/skills/no-leakage-discipline``). Every feature in the project must be
derived through this function, never by reaching into the full match record.

``ball_n`` is a 1-based **global** delivery index across the whole match
(ball 1 = first ball of innings 1; numbering continues across innings). Valid
queries are ``1 .. N+1`` where ``N`` is the match's delivery count:

* ``state_at(mid, 1)``   -> fresh start (0/0, nothing bowled).
* ``state_at(mid, k)``   -> state after deliveries ``1 .. k-1``.
* ``state_at(mid, N+1)`` -> final state (whole match bowled).

Design rule that makes this leakage-safe by construction: the returned
accumulations (score, wickets, balls) are computed ONLY from rows with
``match_ball < ball_n``. The innings that ball_n belongs to is treated as
schedule information (it is just "we are now in innings 2"), and the chase
target uses only the fully-completed previous innings. No outcome, final score,
or any later ball is ever read.
"""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

import pandas as pd

from ingest.cricsheet import BALL_BY_BALL_PARQUET, MATCHES_PARQUET

# wicket kinds that do NOT reduce a team's wickets-in-hand (the batter may
# return). "retired out" DOES count as a dismissal, so it is not listed here.
_NON_DISMISSAL_KINDS = {"retired hurt", "retired not out"}

# Fields the state may expose. Used by the leakage test to assert no
# post-match/outcome field (winner, margin, method, ...) ever leaks in here.
KNOWABLE_FIELDS = {
    "match_id",
    "ball_n",
    "innings",
    "batting_team",
    "bowling_team",
    "balls_bowled",
    "deliveries_bowled",
    "over",
    "ball_in_over",
    "score",
    "wickets",
    "scheduled_balls",
    "balls_remaining",
    "current_run_rate",
    "target",
    "runs_required",
    "required_run_rate",
}


@dataclass
class MatchState:
    """In-match state knowable strictly before a given delivery."""

    match_id: str
    ball_n: int
    innings: int
    batting_team: str | None
    bowling_team: str | None
    balls_bowled: int          # legal balls bowled in current innings before ball_n
    deliveries_bowled: int     # total deliveries (incl. extras) before ball_n
    over: int                  # 0-indexed over currently in progress
    ball_in_over: int          # legal balls bowled in the current over (0..5)
    score: int                 # runs in current innings before ball_n
    wickets: int               # wickets fallen in current innings before ball_n
    scheduled_balls: int       # nominal innings length (pre-match overs * bpo)
    balls_remaining: int
    current_run_rate: float    # runs per over so far this innings
    target: int | None         # runs to win (innings >= 2 only); else None
    runs_required: int | None
    required_run_rate: float | None

    def as_dict(self) -> dict:
        return self.__dict__.copy()


class StateProvider:
    """Loads the tidy tables once and serves point-in-time state per match."""

    def __init__(self, ball_by_ball: pd.DataFrame, matches: pd.DataFrame):
        df = ball_by_ball.sort_values(
            ["match_id", "innings", "delivery_no"]
        ).reset_index(drop=True)
        # Global within-match delivery index (1-based), the unit ball_n refers to.
        df["match_ball"] = df.groupby("match_id").cumcount() + 1
        # A real dismissal reduces wickets in hand; retired-hurt does not.
        df["is_dismissal"] = df["wicket"] & ~df["wicket_kind"].isin(_NON_DISMISSAL_KINDS)
        self._by_match = {mid: g for mid, g in df.groupby("match_id", sort=False)}

        m = matches.set_index("match_id")
        # Nominal innings length is knowable pre-match. Default 20 overs * 6.
        bpo = m["balls_per_over"].fillna(6).astype(int)
        overs = m["overs"].fillna(20).astype(int)
        self._scheduled_balls = (overs * bpo).to_dict()
        self._teams = {mid: (row["team1"], row["team2"]) for mid, row in m.iterrows()}

    @classmethod
    def load(
        cls,
        ball_by_ball_path: Path = BALL_BY_BALL_PARQUET,
        matches_path: Path = MATCHES_PARQUET,
    ) -> "StateProvider":
        return cls(pd.read_parquet(ball_by_ball_path), pd.read_parquet(matches_path))

    def match_ball_count(self, match_id: str) -> int:
        return len(self._by_match[match_id])

    def state_at(self, match_id: str, ball_n: int) -> MatchState:
        g = self._by_match[match_id]
        n_balls = len(g)
        if ball_n < 1 or ball_n > n_balls + 1:
            raise ValueError(
                f"ball_n={ball_n} out of range 1..{n_balls + 1} for match {match_id}"
            )

        # Which innings is delivery ball_n part of? (schedule info, not outcome).
        if ball_n <= n_balls:
            innings = int(g.iloc[ball_n - 1]["innings"])
        else:  # querying the end-of-match state
            innings = int(g.iloc[-1]["innings"])

        # Everything below is computed ONLY from deliveries strictly before ball_n.
        prior = g[g["match_ball"] < ball_n]
        cur = prior[prior["innings"] == innings]

        batting_team = (
            cur["innings_team"].iloc[0]
            if not cur.empty
            else self._innings_team(g, innings)
        )
        teams = self._teams.get(match_id, (None, None))
        bowling_team = next((t for t in teams if t and t != batting_team), None)

        balls_bowled = int(cur["legal_ball"].sum())
        deliveries_bowled = int(len(cur))
        score = int(cur["runs_total"].sum())
        wickets = int(cur["is_dismissal"].sum())

        scheduled_balls = int(self._scheduled_balls.get(match_id, 120))
        balls_remaining = max(scheduled_balls - balls_bowled, 0)
        current_run_rate = round(score / (balls_bowled / 6), 3) if balls_bowled else 0.0

        target = runs_required = required_run_rate = None
        if innings >= 2:
            prev = prior[prior["innings"] == innings - 1]
            if not prev.empty:
                target = int(prev["runs_total"].sum()) + 1
                runs_required = max(target - score, 0)
                if balls_remaining > 0:
                    required_run_rate = round(runs_required / (balls_remaining / 6), 3)

        return MatchState(
            match_id=match_id,
            ball_n=ball_n,
            innings=innings,
            batting_team=batting_team,
            bowling_team=bowling_team,
            balls_bowled=balls_bowled,
            deliveries_bowled=deliveries_bowled,
            over=balls_bowled // 6,
            ball_in_over=balls_bowled % 6,
            score=score,
            wickets=wickets,
            scheduled_balls=scheduled_balls,
            balls_remaining=balls_remaining,
            current_run_rate=current_run_rate,
            target=target,
            runs_required=runs_required,
            required_run_rate=required_run_rate,
        )

    @staticmethod
    def _innings_team(g: pd.DataFrame, innings: int) -> str | None:
        rows = g[g["innings"] == innings]
        return rows["innings_team"].iloc[0] if not rows.empty else None


# Module-level convenience: a lazily-loaded default provider over the parquet
# tables, so callers can just `from state.point_in_time import state_at`.
_default: StateProvider | None = None


def _provider() -> StateProvider:
    global _default
    if _default is None:
        _default = StateProvider.load()
    return _default


def state_at(match_id: str, ball_n: int) -> MatchState:
    """Point-in-time state strictly before delivery ``ball_n`` (1-based, global)."""
    return _provider().state_at(match_id, ball_n)
