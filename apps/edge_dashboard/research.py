"""
research.py — match intel (H2H, form, venue, key players) + LINE-AWARE value.

Key principle for player-run value: a batter's runs line is right-skewed (frequent
low scores, occasional big ones), so the fair over/under line sits BELOW the season
average. We therefore compare the LIVE exchange line to a per-player FAIR-LINE
estimate (the ~50/50 point, already discounted for dismissal risk) — not the mean —
and only flag BACK when the live line is genuinely soft (below fair), LAY when high.

`fair` numbers are estimates from recent form + role; tune them as you watch.
"""
from __future__ import annotations

import re

INTEL = [
    {
        "teams": frozenset({"india", "england"}),
        "label": "India v England · 1st ODI, Edgbaston, Birmingham",
        "venue": "Edgbaston, Birmingham", "league": "odis",
        "par": 268, "par_2nd": 268, "max_overs": 50,
        "pitch_note": "Edgbaston, Birmingham ODI Stats: 1st Inns Historical Median ~268 for major teams. Balanced ground, pleasant weather forecast (25°C, sunny, dry, very low chance of rain).",
        "h2h": "1st ODI of the series. Recent T20I series: England won 4-0. Senior players Rohit, Kohli, and Bumrah return to India's squad.",
        "form": {
            "India": "First match of ODI series. Gill (c), Rohit, Kohli, Iyer, Rahul key batters.",
            "England": "First match of ODI series. Brook (c), Salt, Jacks, Root, Duckett, Smith key batters."
        },
        "attack": {
            "India": [
                {"name": "Bumrah", "type": "pace", "tier": "elite"},
                {"name": "Siraj", "type": "pace", "tier": "good"},
                {"name": "Arshdeep", "type": "pace", "tier": "good"},
                {"name": "Kuldeep", "type": "spin", "tier": "elite"},
                {"name": "Axar", "type": "spin", "tier": "good"}
            ],
            "England": [
                {"name": "Archer", "type": "pace", "tier": "elite"},
                {"name": "Atkinson", "type": "pace", "tier": "good"},
                {"name": "Curran", "type": "pace", "tier": "good"},
                {"name": "Rashid", "type": "spin", "tier": "elite"},
                {"name": "Topley", "type": "pace", "tier": "good"}
            ]
        },
        "key_players": {
            "rohit": {"team": "India", "hand": "R", "fair": 32.5, "note": "Rohit — median 16.5, ODI historical line around 32.5"},
            "gill": {"team": "India", "hand": "R", "fair": 28.0, "note": "Gill (c) — median 17.0"},
            "kohli": {"team": "India", "hand": "R", "fair": 38.5, "note": "Kohli — median 37.5"},
            "iyer": {"team": "India", "hand": "R", "fair": 24.0, "note": "Iyer — median 23.5"},
            "rahul": {"team": "India", "hand": "R", "fair": 30.0, "note": "Rahul (wk) — median 30.0"},
            "buttler": {"team": "England", "hand": "R", "fair": 28.5, "note": "Buttler — median 28.5"},
            "bethell": {"team": "England", "hand": "L", "fair": 18.0, "note": "Bethell — median 18.0"},
            "jacks": {"team": "England", "hand": "R", "fair": 22.0, "note": "Jacks — median 22.0"},
            "root": {"team": "England", "hand": "R", "fair": 35.0, "note": "Root — median 35.0"},
            "brook": {"team": "England", "hand": "R", "fair": 28.0, "note": "Brook (c) — median 28.0"},
            "duckett": {"team": "England", "hand": "L", "fair": 25.0, "note": "Duckett — median 25.0"},
        },
        "lean": "Balanced batting deck (par ~268). Sunny and dry weather, minimal swing after first 5 overs.",
    },
    {
        "teams": frozenset({"west indies", "new zealand"}),
        "label": "West Indies v New Zealand · ODI Match, Providence Stadium, Guyana",
        "venue": "Providence Stadium, Guyana", "league": "odis",
        "par": 233, "par_2nd": 233, "max_overs": 50,
        "pitch_note": "Providence Stadium ODI Stats: 1st Inns Median 233, Mean 224. Balanced outcome between Bat First (13 wins) and Chase (12 wins). NZ scored 267 v WI here on July 11, chased down by WI.",
        "h2h": "West Indies v New Zealand ODI Series. Recent match on July 11: NZ 267 v WI, WI won by chasing.",
        "form": {
            "West Indies": "Chased down 267 successfully on July 11. Hope (c), Carty, Auguste key batters.",
            "New Zealand": "Scored 267 batting first on July 11. Latham (c), Young, Nicholls, Mitchell key batters."
        },
        "attack": {
            "West Indies": [
                {"name": "Boult", "type": "LA pace", "tier": "elite"},
                {"name": "Duffy", "type": "pace", "tier": "good"},
                {"name": "N Smith", "type": "pace", "tier": "good"},
                {"name": "Mitchell", "type": "pace", "tier": "ok"},
            ],
            "New Zealand": [
                {"name": "A Joseph", "type": "pace", "tier": "good"},
                {"name": "S Joseph", "type": "pace", "tier": "good"},
                {"name": "Shepherd", "type": "pace", "tier": "good"},
            ],
        },
        "key_players": {
            "auguste": {"team": "West Indies", "hand": "R", "fair": 16.0, "note": "Auguste — median 16.0"},
            "campbell": {"team": "West Indies", "hand": "L", "fair": 11.5, "note": "Campbell — median 11.5"},
            "carty": {"team": "West Indies", "hand": "R", "fair": 12.0, "note": "Carty — median 12.0"},
            "rutherford": {"team": "West Indies", "hand": "L", "fair": 17.0, "note": "Rutherford — median 17.0"},
            "hope": {"team": "West Indies", "hand": "R", "fair": 17.5, "note": "Hope (c) — median 17.5"},
            "young": {"team": "New Zealand", "hand": "R", "fair": 24.5, "note": "Young — median 24.5"},
            "nicholls": {"team": "New Zealand", "hand": "L", "fair": 13.0, "note": "Nicholls — median 13.0"},
            "latham": {"team": "New Zealand", "hand": "L", "fair": 14.0, "note": "Latham (c) — median 14.0"},
            "mitchell": {"team": "New Zealand", "hand": "R", "fair": 28.0, "note": "Mitchell — median 28.0"},
            "chapman": {"team": "New Zealand", "hand": "L", "fair": 17.0, "note": "Chapman — median 17.0"},
        },
        "lean": "Balanced ground (median ~233). Player runs only where the live line is below fair.",
    },
    {
        "teams": frozenset({"mi new york", "texas super kings"}),
        "label": "MI New York v Texas Super Kings · MLC 2026 M10, Oakland Coliseum",
        "venue": "Oakland Coliseum, Oakland", "league": "mlc",
        "par": 194, "par_2nd": 148, "max_overs": 20,
        "bat_first": "MI New York",   # TSK won toss & bowled → MINY bats 1st (good half)
        "dew_risk": "evening start, clear skies — possible dew may ease the 2nd-innings chase",
        "pitch_note": "Oakland venue stats: 1st-inns avg 194 (high) BUT 2nd-inns just 148 "
                      "— big drop, BAT FIRST strongly favoured. Spinning pitch, slow spin a "
                      "factor; swing for pace with the new ball. ~25% rain, clear, light wind.",
        "h2h": "Rematch — MI New York beat TSK by 8 wkts earlier this week (162/2 vs 158).",
        "form": {
            "MI New York":       "4th (1W-1L); won 4 of last 5. Pooran/de Kock/Monank top order; Boult (1st to 50 MLC wkts).",
            "Texas Super Kings": "3rd (2W-2L); lost 3 of last 5. Off a 22-run win vs SF (du Plessis/Ferreira).",
        },
        # bowling each side's batters must face (the opposite team's attack)
        "attack": {
            "MI New York": [
                {"name": "Boult",   "type": "LA pace", "tier": "elite", "note": "new-ball swing, 1st to 50 MLC wkts"},
                {"name": "Bosch",   "type": "pace",    "tier": "good"},
                {"name": "Shepherd","type": "pace",    "tier": "good"},
                {"name": "S Patel", "type": "spin",    "tier": "ok"},
            ],
            "Texas Super Kings": [
                {"name": "Maharaj", "type": "LA spin", "tier": "elite", "note": "191 T20 wkts"},
                {"name": "Hosein",  "type": "LA spin", "tier": "good",  "note": "19w/16 MLC @16"},
                {"name": "Burger",  "type": "LA pace", "tier": "good"},
                {"name": "Viljoen", "type": "pace",    "tier": "good",  "note": "econ 8.15"},
                {"name": "Milne",   "type": "pace",    "tier": "good"},
            ],
        },
        # surname -> {team, hand (L/R), fair ~50/50 line, recent scores, note}
        "key_players": {
            "kock":     {"team": "MI New York", "hand": "L", "fair": 24, "recent": [26, 77],
                         "note": "de Kock — explosive LHB opener"},
            "pooran":   {"team": "MI New York", "hand": "L", "fair": 22, "recent": [68],
                         "note": "Pooran (c) — power middle, high variance"},
            "monank":   {"team": "MI New York", "hand": "R", "fair": 27, "recent": [46],
                         "note": "Monank — MLC top scorer 478 @ ~37, most consistent"},
            "plessis":  {"team": "Texas Super Kings", "hand": "R", "fair": 26, "recent": [100],
                         "note": "du Plessis — anchor, 1st to 1000 MLC runs"},
            "ferreira": {"team": "Texas Super Kings", "hand": "R", "note": "Ferreira (c) — boom/bust finisher"},
            "boult":    {"team": "MI New York", "hand": "L", "note": "Boult — 1st to 50 MLC wkts"},
        },
        "lean": "HIGH ground (par ~194) + bat-first edge. OVER on conservative over-session "
                "lines; player runs only where the live line is below fair. MINY favoured.",
    },
    {
        "teams": frozenset({"sri lanka", "scotland"}),
        "label": "Sri Lanka W v Scotland W · ICC Women's T20 WC, Old Trafford",
        "venue": "Old Trafford, Manchester", "league": "t20s",
        "par": 116, "par_2nd": 104, "max_overs": 20,
        "h2h": "Sri Lanka lead 3-0 in T20Is; Athapaththu 102 in the last meeting.",
        "form": {
            "Sri Lanka W": "2W-2L. Beat Ireland chasing 151 in 16 overs (Athapaththu 106*).",
            "Scotland W":  "1W-3L. Lost to NZ by 6 wkts; Carter 72.",
        },
        "key_players": {
            "athapaththu": {"fair": 32, "note": "Athapaththu — red hot (106*, 102 vs SCO)"},
            "carter":      {"fair": 24, "note": "Carter — Scotland top scorer (174 tourn runs)"},
            "dilhari":     {"note": "Dilhari — SL leading wicket-taker"},
            "gordon":      {"note": "Gordon — Scotland's leading wicket-taker"},
        },
        "lean": "Low ground (par ~116). UNDER on innings/late-over lines, esp. Scotland's; "
                "player runs only where the live line is below fair.",
    },
]


def get_intel(match_name: str) -> dict | None:
    m = (match_name or "").lower()
    for it in INTEL:
        if all(t in m for t in it["teams"]):
            return it
    return None


def _name_to_intel_team(intel: dict, name: str) -> str | None:
    """Resolve a Sportradar team name to the matching intel team label
    (the strings used in key_players[].team / attack / bat_first)."""
    if not name:
        return None
    n = name.lower()
    cand = set()
    for info in intel.get("key_players", {}).values():
        if info.get("team"):
            cand.add(info["team"])
    cand.update(intel.get("attack", {}).keys())
    if intel.get("bat_first"):
        cand.add(intel["bat_first"])
    for t in cand:
        tl = t.lower()
        # token overlap: any significant word shared (e.g. "texas super kings"~"texas")
        tw, nw = set(tl.split()), set(n.split())
        if tl == n or tw & nw or tl in n or n in tl:
            return t
    return None


def apply_live_info(intel: dict | None, match_info: dict | None) -> dict | None:
    """Overlay live toss + playing XI (from Sportradar via dash) onto static intel.

    - bat_first  ← toss result (overrides the hand-seeded guess)
    - key_players is filtered to the confirmed XI when a usable lineup is present
      (only when ≥2 of the seeded players match, so a name-spelling mismatch can't
      blank the predictions).
    Returns a shallow copy; never mutates the module-level INTEL.
    """
    if not intel or not match_info:
        return intel
    it = dict(intel)

    bf = match_info.get("bat_first")
    if bf:
        mapped = _name_to_intel_team(intel, bf)
        if mapped:
            it["bat_first"] = mapped

    lineups = match_info.get("lineups") or {}
    if lineups:
        # Match against EVERY token of each XI name (first + last), because our
        # key_players keys are sometimes a first name (e.g. "monank" = Monank Patel),
        # so surname-only matching would wrongly drop a confirmed starter.
        xi_tokens = set()
        for names in lineups.values():
            for full in names:
                for tok in (full or "").lower().split():
                    if len(tok) >= 3:
                        xi_tokens.add(tok)
        if xi_tokens:
            kp = intel.get("key_players", {})
            kept = {sn: info for sn, info in kp.items()
                    if any(sn == t or sn in t or t in sn for t in xi_tokens)}
            if len(kept) >= 2:                # guard against name-mismatch wipeout
                it["key_players"] = kept
                it["_xi_confirmed"] = True
    return it


def _over_of(base: str):
    m = re.match(r"\s*(\d+)(?:\.\d+)?\s+over", base.lower())
    return int(m.group(1)) if m else None


_RUN_DERIV = ("50 run", "100 run", "score more", "boundar", "fifty", "hundred",
              "partnership", "pship", "p'ship", "wkt", "ball", "over ", "lambi")


def player_line(snap, surname: str):
    """Median live runs line for a player across ALL exchanges and split rows,
    incorporating premium grids where standard lines are missing."""
    lines = []
    prem_candidates = []
    for r in snap.rows:
        m = r.market.lower()
        if surname not in m or "run" not in m:
            continue
        if any(w in m for w in _RUN_DERIV):
            continue
        # Extract potential line from market name (e.g. "bethell 26.5 run")
        m_line = None
        match = re.search(r'\b(\d+(?:\.\d+)?)\b', m)
        if match:
            m_line = float(match.group(1))
            
        for site, c in r.cells.items():
            if c.yes is not None:
                if site.endswith("(Prem)"):
                    if c.no is not None and m_line is not None:
                        prem_candidates.append((m_line, abs(c.yes - c.no)))
                else:
                    lines.append(c.yes)
    if lines:
        lines.sort()
        return lines[len(lines) // 2]
    if prem_candidates:
        # Sort by closest-to-even odds (minimum yes-no price difference) to find the primary line
        prem_candidates.sort(key=lambda x: x[1])
        return prem_candidates[0][0]
    return None


def player_balls_line(snap, surname: str):
    """Median live balls-faced line for a player across exchanges/rows, incorporating premium fallback."""
    lines = []
    prem_candidates = []
    for r in snap.rows:
        m = r.market.lower()
        if surname not in m or "ball" not in m:
            continue
        if any(w in m for w in ("partnership", "pship", "p'ship", "wkt", "over ")):
            continue
        # Extract potential line from market name
        m_line = None
        match = re.search(r'\b(\d+(?:\.\d+)?)\b', m)
        if match:
            m_line = float(match.group(1))
            
        for site, c in r.cells.items():
            if c.yes is not None:
                if site.endswith("(Prem)"):
                    if c.no is not None:
                        line_val = m_line if m_line is not None else c.yes
                        prem_candidates.append((line_val, abs(c.yes - c.no)))
                else:
                    lines.append(c.yes)
    if lines:
        lines.sort()
        return lines[len(lines) // 2]
    if prem_candidates:
        prem_candidates.sort(key=lambda x: x[1])
        return prem_candidates[0][0]
    return None


def value_reads(snap, intel) -> list[dict]:
    if not intel:
        return []
    out: list[dict] = []
    par, max_ov = intel["par"], intel.get("max_overs", 20)

    # 1. Over-session value vs venue-par projection
    for r in snap.rows:
        ov = _over_of(r.market)
        if not ov or "wkt" in r.market.lower():
            continue
        lines = [c.yes for s, c in r.cells.items()
                 if c.yes is not None and not s.endswith("(Prem)")]
        if not lines:
            continue
        mkt_line = sorted(lines)[len(lines) // 2]
        exp = round(par * ov / max_ov)
        diff = mkt_line - exp
        if abs(diff) >= max(5, 0.12 * exp):
            side = "UNDER (sell)" if diff > 0 else "OVER (back)"
            out.append({"market": r.market, "kind": "venue", "strength": abs(diff),
                        "text": f"line ~{mkt_line:g} vs venue-par proj ~{exp} "
                                f"({'+' if diff>0 else ''}{diff:g}) → {side}"})

    # Player-runs value is now handled by model.py (Cricsheet fair line × matchup),
    # which supersedes the old estimate-based read — so we keep only venue reads here.
    out.sort(key=lambda x: x["strength"], reverse=True)
    return out
