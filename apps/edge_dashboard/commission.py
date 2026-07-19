"""
commission.py — REAL per-book / per-market-type exchange commission model.

Replaces the old single flat "~2% guess" that exec_report.py applied across both arb legs.
Each betting exchange (and each market TYPE on it) charges differently, so the arb's net P&L
depends on which book each leg lands on.

────────────────────────────────────────────────────────────────────────────────────────────
PROVENANCE — what is KNOWN vs ASSUMED (this is the whole point of the module; be honest).

  AUDIT of the primary evidence (2026-07-09). The master settled-bet log
  apps/edge_dashboard/playertoday_combined_all.xlsx (11,498 settled bets, real money since
  2025-01-20) was inspected to BACK-COMPUTE the commission actually paid. It CANNOT be done:
    • No realized-net / payout / settled-amount column exists — only `stake`, `line`
      (the session runs-line), and a binary `result` (won/lost). Without the amount actually
      paid out, commission = 1 − net/gross is not computable.
    • No odds/price column, so a back/decimal gross can't be reconstructed either.
    • The `book` column holds LINE-TYPE labels (Diamond / Premium / Fancy / Tom), NOT the
      exchange names in play (Peach / SkyExch / TomExch / LuckyExch never appear), so the log
      can't even be partitioned by the books whose commission we need.
  → Commission is NOT derivable from the primary evidence. Recorded honestly rather than faked.

  A repo grep for "commission / vig / rake / brokerage" across code, docs and *.json still
  turns up only the old soft signals (exec_report --commission default 0.02; shadow_exec
  DEFAULT_NET 1.0; gen_report prose "net of exchange commission") — no authoritative table.

  FALLBACK — web research (third-party, NOT authoritative; SEO/affiliate sources + Betfair
  docs for the model these clone). Convergent claim: these Betfair-model cricket exchanges
  charge commission ONLY on the WINNING side's net winnings, in a ~2–5% band. Betfair's own
  base rate is 5%, opt-in-reducible to 2%. No source gives a clean per-book number, and none
  confirms the premium/decimal product is commission-free (the old 0% premium assumption is
  therefore UNSUPPORTED, not verified).

RESOLUTION (user-confirmed, account owner, 2026-07-09 — supersedes the web estimate above):
  These exchanges charge NO separate commission on winning bets. The book's margin is ALREADY
  baked into the quoted odds / session rate, so an arb's realised profit IS the edge as quoted.
  → ALL rates set to 0%. (The 2–5% figures above were the Betfair model, which does not apply.)
  Rates are fractional (0.0 == 0%); edit RATES + the SOURCE beside each if terms ever change.
────────────────────────────────────────────────────────────────────────────────────────────
"""
from __future__ import annotations

# Market types an arb leg can belong to.
PREMIUM = "premium"   # decimal match-odds (the fleeting, mispriced leg) — e.g. SkyExch(Prem)
SESSION = "session"   # rate-based session / fancy yes-no leg          — e.g. Peach / TomExch

# ── THE TABLE ─────────────────────────────────────────────────────────────────────────────
# RATES[book][market_type] = (fractional_rate, SOURCE_NOTE)
# Missing (book, market_type) combos fall back to _MARKET_DEFAULT[market_type] below.
# Every rate below is WEB-REPORTED, UNVERIFIED — the settled-bet log could NOT derive it
# (no payout/odds/exchange columns; see PROVENANCE above). Not authoritative.
_PREM = ("user-confirmed (account owner, 2026-07-09): these exchanges charge NO separate "
         "winnings commission — the book margin is already priced into the quoted odds. Net = "
         "the arb edge as quoted. (The earlier 2-5% web estimate was the Betfair model, which "
         "does NOT apply here.)")
_SESS = ("user-confirmed (account owner, 2026-07-09): NO separate commission on session/fancy "
         "either — margin is in the rate. Net = the arb edge as quoted.")

RATES: dict[str, dict[str, tuple[float, str]]] = {
    "SkyExch(Prem)": {
        PREMIUM: (0.0, _PREM),
    },
    "SkyExch": {
        # SkyExch's rate-based session book (distinct from its premium line above)
        SESSION: (0.0, _SESS),
    },
    "Peach": {
        SESSION: (0.0, _SESS),
    },
    "TomExch": {
        SESSION: (0.0, _SESS),
    },
    "LuckyExch": {
        SESSION: (0.0, _SESS),
    },
}

# Fallback when a (book, market_type) pair is not spelled out above.
_MARKET_DEFAULT: dict[str, tuple[float, str]] = {
    PREMIUM: (0.0, f"default premium/decimal — {_PREM}"),
    SESSION: (0.0, f"default session/fancy — {_SESS}"),
}


def _lookup(book: str, market_type: str) -> tuple[float, str]:
    mt = market_type if market_type in (PREMIUM, SESSION) else SESSION
    entry = RATES.get(book, {}).get(mt)
    if entry is not None:
        return entry
    return _MARKET_DEFAULT[mt]


def commission_for(book: str, market_type: str) -> float:
    """Fractional commission charged on a WINNING leg's profit for `book` on `market_type`
    (`commission.PREMIUM` or `commission.SESSION`). Falls back to the market-type default for
    unknown books. 0.02 == 2%."""
    return _lookup(book, market_type)[0]


def source_for(book: str, market_type: str) -> str:
    """The provenance note behind commission_for(book, market_type) — so the report can print
    exactly why each rate is what it is."""
    return _lookup(book, market_type)[1]


def describe(books_market_types) -> list[dict]:
    """Given an iterable of (book, market_type) pairs actually used, return a de-duplicated,
    display-ready list of {book, market_type, rate, pct, source} for the report header/note."""
    seen: dict[tuple[str, str], dict] = {}
    for book, mt in books_market_types:
        key = (book, mt)
        if key in seen:
            continue
        rate, src = _lookup(book, mt)
        seen[key] = {"book": book, "market_type": mt, "rate": rate,
                     "pct": rate * 100.0, "source": src}
    return list(seen.values())


if __name__ == "__main__":                            # quick self-check / rate dump
    for bk in RATES:
        for m in (PREMIUM, SESSION):
            r, s = _lookup(bk, m)
            print(f"  {bk:<16} {m:<8} {r*100:5.2f}%   {s}")
