"""Step 3: one hard-coded agent. No learning, no evolution -- the dumb baseline.

The agent's whole job: given a leakage-free fair probability (from the walk-forward
pre-match model) and a de-vigged market price, decide whether there is enough edge
to place a flat-stake bet, and on which side.

Kept deliberately trivial and PURE -- it takes numbers in and returns a decision
out. It never touches the match record, the result, or any odds other than the two
passed to it, so there is no leakage surface here at all (the leakage discipline is
enforced upstream, in how the fair prob and entry price are produced). This is the
"one dumb agent" the MVP calls for: something whose edge, if any, must come from the
model + market disagreement, not from the agent being clever.

Edge definition (per side):
    edge = fair_prob - market_prob        # both de-vigged, so an apples-to-apples
                                          # probability gap, per no-leakage rule 5
Bet the side whose fair prob exceeds its de-vigged market prob by >= threshold.
Only one side can clear a sane threshold in a two-way market (their edges sum to
~0 after de-vig), so ties/negatives simply mean "no bet".
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Literal, Optional

from ingest.odds import devig_two_way, implied_prob

DEFAULT_EDGE = 0.05        # 5% probability edge -- the MVP's hard-coded threshold
DEFAULT_STAKE = 1.0        # flat stake, in units


@dataclass(frozen=True)
class BetDecision:
    """What the agent decided for one match. side=None means no bet."""
    side: Optional[Literal["a", "b"]]
    team: Optional[str]
    stake: float
    entry_odds: Optional[float]        # the decimal price the bet is struck at
    fair_prob: Optional[float]         # model P(that side wins)
    market_prob: Optional[float]       # de-vigged market P(that side wins)
    edge: float                        # fair_prob - market_prob for the chosen side

    @property
    def placed(self) -> bool:
        return self.side is not None


def decide(
    fair_prob_a: float,
    entry_odds_a: float,
    entry_odds_b: float,
    team_a: str | None = None,
    team_b: str | None = None,
    edge_threshold: float = DEFAULT_EDGE,
    stake: float = DEFAULT_STAKE,
) -> BetDecision:
    """Decide a bet from a fair prob for side A and the two-way market prices.

    ``fair_prob_a`` is the model's P(team_a wins) -- must already be produced
    walk-forward (trained only on earlier matches). ``entry_odds_*`` are the raw
    decimal market prices at bet time; they are de-vigged here (rule 5) before the
    edge is computed, so the comparison is probability-vs-probability with the
    book's margin removed from BOTH sides.
    """
    if not (0.0 < fair_prob_a < 1.0):
        return BetDecision(None, None, 0.0, None, None, None, 0.0)
    if entry_odds_a is None or entry_odds_b is None:
        return BetDecision(None, None, 0.0, None, None, None, 0.0)
    if entry_odds_a <= 1.0 or entry_odds_b <= 1.0:
        return BetDecision(None, None, 0.0, None, None, None, 0.0)

    mkt_a, mkt_b = devig_two_way(entry_odds_a, entry_odds_b)
    fair_b = 1.0 - fair_prob_a

    edge_a = fair_prob_a - mkt_a
    edge_b = fair_b - mkt_b

    # Take the better side if it clears the threshold. In a clean two-way market
    # edge_a == -edge_b, so at most one side qualifies; guarding both is just
    # robustness against a mispriced/asymmetric input.
    if edge_a >= edge_threshold and edge_a >= edge_b:
        return BetDecision("a", team_a, stake, entry_odds_a, fair_prob_a, mkt_a, edge_a)
    if edge_b >= edge_threshold:
        return BetDecision("b", team_b, stake, entry_odds_b, fair_b, mkt_b, edge_b)
    return BetDecision(None, None, 0.0, None, None, None, max(edge_a, edge_b))


def settle(decision: BetDecision, team_a_won: bool) -> float:
    """P&L in units for a settled flat back-bet. 0 when no bet was placed.

    Backing at decimal ``d`` for stake ``s``: win -> +s*(d-1), lose -> -s. This is
    the ONLY place the outcome enters, and only for a bet already decided from
    pre-match info -- the decision never saw it.
    """
    if not decision.placed:
        return 0.0
    won = team_a_won if decision.side == "a" else (not team_a_won)
    return decision.stake * (decision.entry_odds - 1.0) if won else -decision.stake
