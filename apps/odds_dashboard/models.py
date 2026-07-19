"""Pydantic data models shared across the whole project."""

from datetime import datetime, timezone
from typing import Optional

from pydantic import BaseModel, Field


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


class RunnerOdds(BaseModel):
    name: str
    back: Optional[float] = None
    lay:  Optional[float] = None
    # Liquidity / max-stake capture (optional, default None = unknown/not exposed).
    # back_size = fillable/max stake on the YES/back side, lay_size on the NO/lay side.
    # Most session/fancy books only publish a single per-market MAX BET cap, in which
    # case both fields carry that same number. Books that expose no size leave these None.
    back_size: Optional[float] = None
    lay_size:  Optional[float] = None


class MarketOdds(BaseModel):
    market_name: str
    runners:     list[RunnerOdds]


class SiteSnapshot(BaseModel):
    site:       str
    match_name: str
    markets:    list[MarketOdds] = Field(default_factory=list)
    scraped_at: datetime         = Field(default_factory=_utcnow)
    error:      Optional[str]    = None
