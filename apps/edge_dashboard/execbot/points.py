"""Per-book point <-> INR conversion. THE money-unit boundary.

Every exchange denominates in its own "points" (chips), NOT rupees, and each book's point is worth a
different number of rupees. So the `stake` we POST and the max-stake/size a book publishes are BOTH
in that book's points. If we treat a point as a rupee we mis-stake by the multiplier — e.g. sending
stake=100 to Sky is 100 points = Rs.1000, a 10x over-bet.

The rule the whole execbot follows: do ALL internal math in ONE currency (INR), and convert only at
the edges — points->INR when we READ a size, INR->points when we PLACE a stake. Nothing in between
ever holds points.

Confirmed with the user 2026-07-12: stake field is points; Sky point = Rs.10 (captured stake=10 moved
Rs.100), Tom point = Rs.100, Diamond point = Rs.0.25 and the Diamond-scale book is Peach.
"""
from __future__ import annotations

# INR value of ONE point on each book. A book absent here has an UNKNOWN scale: we refuse to place
# on it (cannot size safely) rather than guess. Lucky/ALL are intentionally omitted until confirmed.
INR_PER_POINT: dict[str, float] = {
    "SkyExch": 10.0,
    "TomExch": 100.0,
    "Peach": 0.25,
}


def _book_key(book: str) -> str:
    """Normalise a leg's book label to a table key. '(Prem)' is the same account as its base
    (SkyExch(Prem) and SkyExch are one login, one points scale)."""
    return (book or "").replace("(Prem)", "").strip()


def inr_per_point(book: str) -> float | None:
    """Rupees per point for this book, or None if the scale is unknown (do not place)."""
    return INR_PER_POINT.get(_book_key(book))


def points_for_inr(book: str, inr: float) -> float | None:
    """Points to STAKE to risk `inr` rupees on this book. None if the book's scale is unknown."""
    mult = inr_per_point(book)
    if mult is None or mult <= 0:
        return None
    return round(inr / mult, 2)


def inr_for_points(book: str, points: float | None) -> float | None:
    """Rupee value of a points figure this book published (e.g. a max-stake/size). None if the
    scale is unknown or the input is None — an unconvertible size must not be read as a rupee cap."""
    mult = inr_per_point(book)
    if mult is None or points is None:
        return None
    return round(float(points) * mult, 2)
