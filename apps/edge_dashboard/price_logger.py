"""
price_logger.py — append live exchange prices to a durable history so we can, in
time, measure REAL EV instead of win-rate-vs-assumed-vig.

The opening-line log (playertoday) has lines + outcomes but NO strike price, so every
edge estimate today rests on an assumed ~52.5% break-even. Six months of priced lines
fixes that. This logs every real (non-sample) snapshot the 8530 app renders.

Output: data/processed/price_history.jsonl (append-only, one JSON object per line).
Persisted under data/processed (not gitignored live/) because it is slowly-accumulating
proprietary data we never want to lose. De-duplicated: a (match, market, site) row is
written only when its line or price actually changes, so movements are captured without
spamming every rerun. First sighting of a line is flagged opening=True.

Safe by construction: every failure is swallowed — logging must never break the app.
"""
from __future__ import annotations

import json
import re
import time
from pathlib import Path

try:
    from cricketlib.paths import PROCESSED
    _OUT = PROCESSED / "price_history.jsonl"
except Exception:                       # pragma: no cover - never break the app
    _OUT = Path(__file__).parent / "price_history.jsonl"

try:
    # Reuse the SAME team canonicaliser the feed parser uses, so "Zimbabwe" the
    # match-name token and "zimbabwe" the market name collapse identically.
    from live_bridge import _team_canon
except Exception:                       # pragma: no cover - never break the app
    def _team_canon(s):                 # minimal fallback
        return re.sub(r"\s+", "", (s or "").strip().lower())

try:
    # Battle-tested "has the innings started?" parser (reads the overs field first,
    # falls back to the score). Reused so the CLV pre-off flag agrees exactly with
    # the arb engine's notion of match-started.
    from hedge_engine import match_started
except Exception:                       # pragma: no cover - never break the app
    def match_started(score="", overs=""):
        m = re.search(r"(\d+)\.(\d+)", (overs or "") + " " + (score or ""))
        return bool(m and (int(m.group(1)) > 0 or int(m.group(2)) > 0))

# (match, market, site) -> last (yes, no, yes_rate, no_rate); persists across reruns
_last: dict[tuple, tuple] = {}


def _match_teams(match: str) -> set[str]:
    """Canonical codes of the two sides in a 'A v B' match name.

    This is what lets the logger tell a MATCH-WINNER row (market name == a team)
    from a session/player row, for ANY match — U19, women's, franchises — without
    a hard-coded country list. 'England W v India W' -> {'england', 'india'} after
    the women's-marker strip inside _team_canon.
    """
    parts = re.split(r"\s+v(?:s)?\s+", (match or "").strip(), maxsplit=1, flags=re.I)
    return {_team_canon(p) for p in parts if p.strip()}


def _rows(snap, teams: set[str]):
    """Yield loggable dicts from a live Snapshot.

    Three kinds now, not two: a row whose market name IS one of the two teams is
    the match-winner (h2h) market. Its yes/no cells already hold DECIMAL odds
    (back/lay), so it must NOT be tagged with the session rate fields — those were
    fabricated 100.0s that made a 4.30 h2h price look like an evens session line.
    Correct labelling is what turns this into the CLV benchmark the research
    pipeline needs (docs/DATA_SOURCES: closing price = last pre-off h2h quote).
    """
    # Pre-off vs in-play, decided from the innings clock, NOT the wall clock. This
    # is THE field that makes a match-winner quote usable as an entry/closing line
    # for CLV: a quote taken before the first ball is a real pre-off line; once
    # overs have been bowled it is an in-play price and must be excluded from the
    # closing benchmark. Recorded per match-odds row so the research adapter never
    # has to guess (its old timestamp-vs-calendar-day guess marked everything live).
    inplay = match_started(getattr(snap, "score", "") or "",
                           getattr(snap, "overs", "") or "")
    for r in getattr(snap, "rows", []) or []:
        is_match_odds = _team_canon(r.market) in teams
        for site, c in (r.cells or {}).items():
            is_prem = site.endswith("(Prem)")
            if is_match_odds:
                kind = "match_odds"
            elif is_prem:
                kind = "prem"
            else:
                kind = "session"
            rec = {
                # Section is forced to 'Match Odds' for h2h so it never lands in
                # 'Player Runs' (where _section() mis-binned team names).
                "market": r.market,
                "section": "Match Odds" if is_match_odds else r.section,
                "site": site,
                "yes": c.yes, "no": c.no,
                "kind": kind,
            }
            # Only match-odds rows carry the pre-off flag + the innings clock that
            # justifies it. Session/premium rows don't feed CLV, so they stay lean.
            if is_match_odds:
                rec["inplay"] = inplay
                rec["overs"] = getattr(snap, "overs", "") or ""
            # Session rates only for genuine session rows. Premium and match-odds
            # carry decimals in yes/no directly — a rate field there is meaningless.
            if kind == "session":
                rec["yes_rate"] = c.yes_rate
                rec["no_rate"] = c.no_rate
            # Liquidity / max-stake (optional). Only logged when the book exposed a size
            # for this cell, so history stays lean for the majority of size-less rows.
            _sz = getattr(c, "size", None)
            if _sz is not None:
                rec["size"] = _sz
            yield rec


def log_snapshot(snap) -> int:
    """Append changed priced rows for a real snapshot. Returns rows written."""
    try:
        if snap is None or getattr(snap, "is_sample", True):
            return 0
        match = getattr(snap, "match", "") or ""
        fmt = getattr(snap, "fmt", "") or ""
        teams = _match_teams(match)
        ts = time.time()
        out_lines = []
        for rec in _rows(snap, teams):
            if rec["yes"] is None and rec["no"] is None:
                continue
            key = (match, rec["market"], rec["site"])
            # inplay is part of the signature so the pre-off -> in-play transition is
            # ALWAYS logged, even if the price did not move across it. That boundary
            # is where the closing line sits (last pre-off quote), so it must never
            # be deduped away. For non-h2h rows rec has no 'inplay' -> None, no effect.
            sig = (rec["yes"], rec["no"], rec.get("yes_rate"), rec.get("no_rate"),
                   rec.get("inplay"))
            prev = _last.get(key)
            if prev == sig:
                continue                       # unchanged -> skip
            rec["opening"] = key not in _last   # first time we've seen this line
            _last[key] = sig
            rec["ts"] = ts
            rec["match"] = match
            rec["fmt"] = fmt
            out_lines.append(json.dumps(rec, separators=(",", ":")))
        if out_lines:
            _OUT.parent.mkdir(parents=True, exist_ok=True)
            with _OUT.open("a", encoding="utf-8") as f:
                f.write("\n".join(out_lines) + "\n")
        return len(out_lines)
    except Exception:
        return 0
