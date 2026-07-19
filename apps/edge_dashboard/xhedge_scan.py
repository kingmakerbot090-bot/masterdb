"""
xhedge_scan.py — cross-market hedge scanner for the LIVE match.

Two tiers, ranked separately and honestly:

  TIER 1 — LOCKS. No model, no opinion. Cross-book line gaps on the SAME market
    (e.g. YES Peach 333 vs NO SkyExch 334: no final total loses both legs, and
    exactly 333 wins both), plus the classic Premium<->session complements via
    hedge_engine.find_arbs_aligned. Worst-case is computed from the quoted
    prices alone.

  TIER 2 — CORRELATION HEDGES. The "back YES on the innings total + lay the
    batting team" idea. NOT a lock: the quadrant where the team scores UNDER
    the line but still wins loses BOTH legs. We price that quadrant instead of
    hiding it, using:
      - the market's own marginals (total line mid = distribution centre,
        devigged match odds = win probability), and
      - only the historical *shape* from ~3k Cricsheet ODIs:
        P(bat-first wins | first-innings total) slope, and the sd of the final
        total given the mid-innings state.
    We deliberately do NOT claim to out-predict either market's level — the
    edge, when it exists, is in the relative pricing of the two markets.

Run (from apps/edge_dashboard, odds venv):
    python xhedge_scan.py                  # scan the live feed
    python xhedge_scan.py --stake 2000     # payoff tables on a Rs2000 basis
    python xhedge_scan.py --rebuild-cache  # re-derive the ODI win curve

Settlement rules assumed (Indian fancy convention):
    YES at L wins  iff final total >= L
    NO  at L wins  iff final total <  L
    Premium over L wins iff total > L; under L wins iff total < L.
Every leg is therefore reduced to an integer cut c: "wins iff T >= c"
(above-leg) or "wins iff T <= c" (below-leg), which makes zone math exact.

Quotes whose rate the export cannot recover (live_bridge._rate -> None) are
shown at an ASSUMED evens rate and flagged [rate?] — they rank BELOW rate-known
candidates and should be re-checked on screen before acting. Detection never
gets to silently guess a price (same rule as live_bridge).
"""
from __future__ import annotations

import argparse
import json
import math
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, Optional

from cricketlib.paths import LIVE, PROCESSED

import live_bridge
from hedge_engine import (MAX_DECIMAL, MAX_EDGE_PCT, MIN_DECIMAL,
                          find_arbs_aligned, implied_prob)

# Windows console (cp1252) chokes on the rupee sign and box glyphs; keep ASCII.
CACHE = PROCESSED / "odi_win_curve.json"
ODIS_DIR = Path(__file__).parent / "cricsheet" / "odis"

MIN_YEAR = 2010          # era filter for the historical curve
SD_FALLBACK = 30.0       # remaining-runs sd if ball-by-ball parse yields too few samples


# ── Historical model ──────────────────────────────────────────────────────────

def build_win_curve(rebuild: bool = False) -> dict:
    """P(bat-first wins | 1st-innings total) as a logistic, + total-sd at 15 overs.

    Cached to data/processed/odi_win_curve.json — the 3k-file parse costs ~20s,
    the scan should cost ~0.
    """
    if CACHE.exists() and not rebuild:
        try:
            c = json.loads(CACHE.read_text(encoding="utf-8"))
            if c.get("min_year") == MIN_YEAR:
                return c
        except Exception:
            pass

    totals, wins, rem15 = [], [], []
    files = sorted(ODIS_DIR.glob("*.json"))
    for f in files:
        try:
            d = json.loads(f.read_text(encoding="utf-8"))
        except Exception:
            continue
        info = d.get("info", {})
        if info.get("gender") != "male":
            continue
        if int(str(info.get("dates", ["0000"])[0])[:4]) < MIN_YEAR:
            continue
        outcome = info.get("outcome", {})
        winner = outcome.get("winner")
        # 'method' == D/L etc.: the 1st-innings total was not what the chase chased.
        if not winner or "method" in outcome:
            continue
        inns = d.get("innings") or []
        if not inns:
            continue
        first = inns[0]
        bat_first = first.get("team")
        total, at15 = 0, None
        for ov in first.get("overs", []):
            if ov.get("over") == 15 and at15 is None:
                at15 = total                      # runs BEFORE over index 15 = after 15.0 ov
            for dl in ov.get("deliveries", []):
                total += dl.get("runs", {}).get("total", 0)
        if total <= 0:
            continue
        totals.append(float(total))
        wins.append(1.0 if winner == bat_first else 0.0)
        if at15 is not None:
            rem15.append(float(total) - float(at15))

    n = len(totals)
    if n < 300:
        raise SystemExit(f"win-curve build: only {n} usable ODIs under {ODIS_DIR} — "
                         "check the cricsheet/odis download")

    # 1-D logistic fit by Newton-Raphson (no sklearn dependency drift; 2 params).
    a, b = -4.0, 0.015
    xs, ys = totals, wins
    for _ in range(60):
        ga = gb = haa = hab = hbb = 0.0
        for x, y in zip(xs, ys):
            p = 1.0 / (1.0 + math.exp(-(a + b * x)))
            w = p * (1.0 - p)
            ga += (y - p);        gb += (y - p) * x
            haa += w;             hab += w * x;      hbb += w * x * x
        det = haa * hbb - hab * hab
        if abs(det) < 1e-12:
            break
        da = ( hbb * ga - hab * gb) / det
        db = (-hab * ga + haa * gb) / det
        a += da;  b += db
        if abs(da) < 1e-10 and abs(db) < 1e-12:
            break

    # Empirical 25-run buckets — printed so the logistic can be eyeballed against reality.
    buckets: dict[str, list] = {}
    for x, y in zip(xs, ys):
        k = f"{int(x // 25) * 25}-{int(x // 25) * 25 + 24}"
        buckets.setdefault(k, [0, 0])
        buckets[k][0] += int(y);  buckets[k][1] += 1

    if len(rem15) >= 100:
        mu_r = sum(rem15) / len(rem15)
        sd = math.sqrt(sum((r - mu_r) ** 2 for r in rem15) / (len(rem15) - 1))
        sd_src = f"empirical ({len(rem15)} innings)"
    else:
        sd, sd_src = SD_FALLBACK, "fallback constant"

    cache = {"n_matches": n, "logit_a": a, "logit_b": b,
             "sd_total_at_15ov": round(sd, 2), "sd_source": sd_src,
             "buckets": {k: v for k, v in sorted(buckets.items(),
                                                 key=lambda kv: int(kv[0].split("-")[0]))},
             "min_year": MIN_YEAR, "built": time.strftime("%Y-%m-%d %H:%M:%S")}
    CACHE.write_text(json.dumps(cache, indent=1), encoding="utf-8")
    return cache


# ── Leg representation ────────────────────────────────────────────────────────

@dataclass(frozen=True)
class Leg:
    """One priced side of a runs market, reduced to an integer cut.

    wins_above=True  : wins iff T >= cut   (session YES / premium OVER)
    wins_above=False : wins iff T <= cut   (session NO at L -> cut L-1 / premium UNDER)
    """
    event: str
    book: str
    label: str            # human-readable, e.g. "YES 333 @Peach (rate?)"
    cut: int
    wins_above: bool
    decimal: float
    rate_assumed: bool    # export couldn't recover the rate; evens assumed


def _mk_session_legs(event: str, book: str, yes_line, no_line, yr, nr) -> list[Leg]:
    out = []
    if yes_line is not None and yes_line > 0:
        r, assumed = (yr, False) if yr is not None else (100.0, True)
        d = 1.0 + r / 100.0
        if MIN_DECIMAL <= d <= MAX_DECIMAL:
            out.append(Leg(event, book,
                           f"YES {yes_line:g} @{book}" + (" [rate?]" if assumed else f" (r{r:g})"),
                           int(math.ceil(yes_line)), True, d, assumed))
    if no_line is not None and no_line > 0:
        r, assumed = (nr, False) if nr is not None else (100.0, True)
        d = 1.0 + r / 100.0
        if MIN_DECIMAL <= d <= MAX_DECIMAL:
            out.append(Leg(event, book,
                           f"NO {no_line:g} @{book}" + (" [rate?]" if assumed else f" (r{r:g})"),
                           int(math.ceil(no_line)) - 1, False, d, assumed))
    return out


def _mk_premium_legs(event: str, book: str, over_line, under_line, oo, uo) -> list[Leg]:
    out = []
    if over_line and oo and MIN_DECIMAL <= oo <= MAX_DECIMAL:
        out.append(Leg(event, book, f"OVER {over_line:g} @{book} ({oo:g})",
                       int(math.floor(over_line)) + 1, True, float(oo), False))
    if under_line and uo and MIN_DECIMAL <= uo <= MAX_DECIMAL:
        out.append(Leg(event, book, f"UNDER {under_line:g} @{book} ({uo:g})",
                       int(math.floor(under_line)), False, float(uo), False))
    return out


# ── Feed extraction (raw dict, deliberately) ─────────────────────────────────
# get_snapshot() DROPS rate-unknown session quotes (correct for automated arb
# detection). This scanner wants them too — flagged — so it parses the raw
# export itself with the same helpers, and additionally pulls the match-odds
# rows, which the session/premium lists would misprice (a decimal 1.62 is not
# a rate).

def read_feed() -> dict:
    d = json.loads((LIVE / "live_odds.json").read_text(encoding="utf-8"))
    book_age = d.get("book_age") or {}
    stale = set(d.get("stale_sites") or [])
    dead = {s for s, a in book_age.items()
            if a is not None and float(a) >= live_bridge.BOOK_FRESH_S}

    legs_by_event: dict[str, list[Leg]] = {}
    match_odds: dict[str, dict[str, tuple]] = {}   # team -> book -> (back, lay)

    for base, cols in (d.get("data") or {}).items():
        ev, _pl = live_bridge._parse_event(base)
        team = live_bridge._team_canon(base)
        is_match_odds = team in {"ind", "eng", "aus", "pak", "nz", "sa", "sl", "ban",
                                 "zim", "afg", "wi", "ire"} and " " not in base.strip()
        for site, v in (cols or {}).items():
            if site in dead or not v:
                continue
            # stale_sites = "this book's values unchanged >25s while a peer moved". The
            # producer itself documents that signal as REPORTING-ONLY, because it cannot
            # tell a dead socket from static odds. For session lines, static-while-peers-
            # move is genuinely suspicious (they reprice every ball) — honour it. For
            # match odds it false-positives constantly: they are sticky by nature, and
            # LuckyExch (match odds ONLY) lands in stale_sites whenever prices are simply
            # stable. book_age (dead book) + cell lag (settled runner) still guard those.
            if site in stale and not is_match_odds:
                continue
            back, lay, nb, nl, oo, uo = (list(v) + [None] * 6)[:6]
            lag = v[6] if len(v) > 6 else 0
            if (lag or 0) >= live_bridge.CELL_FRESH_S:
                continue
            if is_match_odds:
                # decimals live in slots 0/1 for these rows
                if back and lay and 1.01 <= back <= 20 and 1.01 <= lay <= 20:
                    match_odds.setdefault(team, {})[site] = (float(back), float(lay))
                continue
            if site.endswith("(Prem)"):
                ol = live_bridge._prem_line(back, _pl)
                ul = live_bridge._prem_line(lay, _pl)
                legs = _mk_premium_legs(ev, site, ol, ul, oo, uo)
            else:
                yr = live_bridge._rate(nb, back)
                nr = live_bridge._rate(nl, lay)
                legs = _mk_session_legs(ev, site, back, lay, yr, nr)
            if legs:
                legs_by_event.setdefault(ev, []).extend(legs)

    return {"raw": d, "legs_by_event": legs_by_event, "match_odds": match_odds,
            "active": d.get("active", ""), "score": d.get("score", ""),
            "overs": d.get("overs", ""), "fmt": d.get("fmt")}


# ── Tier 1: locks / middles from cross-book line gaps ────────────────────────

@dataclass
class GapHedge:
    event: str
    above: Leg          # wins iff T >= above.cut
    below: Leg          # wins iff T <= below.cut
    kind: str           # 'lock+middle' | 'complement' | 'middle'
    worst_pct: float    # worst-zone return, % of total stake (balanced split)
    best_pct: float     # win-both zone return, % (if a middle exists)
    rate_assumed: bool

    def zones(self, total: float):
        """Balanced stakes (equal payout on the two exclusive zones), zone P&L."""
        da, db = self.above.decimal, self.below.decimal
        # sa*da = sb*db equalises the two single-win zones
        sb = total / (1.0 + db / da)
        sa = total - sb
        lo = sb * (db - 1.0) - sa            # T <= below.cut only (below wins)
        hi = sa * (da - 1.0) - sb            # T >= above.cut only (above wins)
        mid = sa * (da - 1.0) + sb * (db - 1.0)   # both win (if zone exists)
        return sa, sb, lo, mid, hi


def scan_tier1(legs_by_event: dict[str, list[Leg]], total: float) -> list[GapHedge]:
    out = []
    for ev, legs in legs_by_event.items():
        aboves = [l for l in legs if l.wins_above]
        belows = [l for l in legs if not l.wins_above]
        for la in aboves:
            for lb in belows:
                if la.book == lb.book and la.event == lb.event and \
                        la.cut == lb.cut + 1:
                    pass  # same book's own two sides — its margin; still allow complement math
                if la.cut > lb.cut + 1:
                    continue                      # dead zone -> can lose both -> not Tier 1
                g = GapHedge(ev, la, lb,
                             "complement" if la.cut == lb.cut + 1 else "lock+middle",
                             0.0, 0.0, la.rate_assumed or lb.rate_assumed)
                _, _, lo, mid, hi = g.zones(total)
                worst = min(lo, hi)
                g.worst_pct = round(worst / total * 100, 2)
                g.best_pct = round((mid if g.kind != "complement" else max(lo, hi))
                                   / total * 100, 2)
                # keep locks, and complements that are actual arbs (or near-zero cost)
                if g.worst_pct > MAX_EDGE_PCT:
                    continue                      # scrape artifact, not free money
                if g.kind == "lock+middle" or g.worst_pct >= 0.0:
                    out.append(g)
    out.sort(key=lambda g: (g.rate_assumed, -g.worst_pct))
    return out


# ── Tier 2: correlation hedges (total line x match odds) ────────────────────

@dataclass
class MatchLeg:
    label: str
    book: str
    # payoff per Rs1 stake: (if bat-first team WINS, if bat-first team LOSES)
    win_pnl: float
    lose_pnl: float


def match_legs(match_odds: dict, bat: str, opp: str) -> list[MatchLeg]:
    out = []
    for book, (back, lay) in (match_odds.get(bat) or {}).items():
        # LAY bat-first team at `lay`: win Rs1 if they lose, pay lay-1 if they win
        out.append(MatchLeg(f"LAY {bat} @{book} ({lay:g})", book,
                            -(lay - 1.0), 1.0))
    for book, (back, lay) in (match_odds.get(opp) or {}).items():
        # BACK opponent at `back` (== bat-first team loses, tie/NR ignored — stated)
        out.append(MatchLeg(f"BACK {opp} @{book} ({back:g})", book,
                            -1.0, back - 1.0))
    return out


def joint_quadrants(cut: int, mu: float, sd: float, a: float, b: float,
                    p_win_target: float) -> tuple[float, float, float, float]:
    """(P(T>=cut & win), P(T>=cut & lose), P(T<cut & win), P(T<cut & lose)).

    T ~ N(mu, sd) — centre from the market's own total line, width from history.
    Win curve: sigmoid(a' + b*T) with b (the correlation slope) from history and
    a' re-solved so the AVERAGE win prob equals the devigged match odds. The
    market sets both levels; history contributes only the coupling.
    """
    lo_g, hi_g = mu - 5 * sd, mu + 5 * sd
    n = 800
    step = (hi_g - lo_g) / n
    ts = [lo_g + (i + 0.5) * step for i in range(n)]
    dens = [math.exp(-0.5 * ((t - mu) / sd) ** 2) / (sd * math.sqrt(2 * math.pi)) * step
            for t in ts]

    def avg_win(aa: float) -> float:
        return sum(d * 1.0 / (1.0 + math.exp(-(aa + b * t))) for t, d in zip(ts, dens))

    lo_a, hi_a = a - 15.0, a + 15.0
    for _ in range(60):                       # bisect a' to hit the market's win prob
        mid_a = (lo_a + hi_a) / 2.0
        if avg_win(mid_a) < p_win_target:
            lo_a = mid_a
        else:
            hi_a = mid_a
    aa = (lo_a + hi_a) / 2.0

    q = [0.0, 0.0, 0.0, 0.0]
    for t, d in zip(ts, dens):
        pw = 1.0 / (1.0 + math.exp(-(aa + b * t)))
        if t >= cut:
            q[0] += d * pw;  q[1] += d * (1.0 - pw)
        else:
            q[2] += d * pw;  q[3] += d * (1.0 - pw)
    s = sum(q) or 1.0
    return tuple(x / s for x in q)  # type: ignore[return-value]


@dataclass
class XHedge:
    tleg: Leg
    mleg: MatchLeg
    quad_p: tuple           # (hi&win, hi&lose, lo&win, lo&lose) split at qthr
    qthr: int               # quadrant threshold: T>=qthr <=> the ABOVE side of the split.
                            # above-leg: qthr = cut (leg wins on the hi side).
                            # below-leg: qthr = cut+1 — NO 324 (cut 323) wins iff T<=323,
                            # so the split must fall at 324; splitting at the cut itself
                            # priced AND labelled the T=323 outcome (leg wins) as a loss.
    split: float            # fraction of stake on the total leg (balanced-hedge split)
    ev_pct: float
    worst_pct: float
    worst_quad: str
    rate_assumed: bool

    def payoff_table(self, total: float):
        st, sm = total * self.split, total * (1 - self.split)
        t_win, t_lose = st * (self.tleg.decimal - 1.0), -st
        rows = []
        names = [("T>=%d & %s wins", 0, True, "win"), ("T>=%d & %s loses", 1, True, "lose"),
                 ("T<%d & %s wins", 2, False, "win"), ("T<%d & %s loses", 3, False, "lose")]
        for tpl, qi, t_hi, res in names:
            tp = t_win if (t_hi == self.tleg.wins_above) else t_lose
            mp = sm * (self.mleg.win_pnl if res == "win" else self.mleg.lose_pnl)
            rows.append((tpl, self.quad_p[qi], tp + mp))
        return st, sm, rows


def scan_tier2(legs_by_event: dict, mlegs: list[MatchLeg], bat_code: str,
               curve: dict, match_odds: dict, bat: str, opp: str,
               floor_pct: float, total: float,
               feed_overs: str = "") -> tuple[list[XHedge], dict]:
    # Innings-total legs ONLY, by exact shape. A loose startswith("india total") also
    # swallowed "india total sixes 5.5", "india total fours 29.5" and "india total at
    # 4th dismissal 194.5" — cuts of 6/30/195 that dragged the model centre to 167.8
    # for an innings quoted at ~313, and silently priced every real total leg as a
    # near-certain loser. Runs-total keys are "50 over <team>[ 2]" (session) or
    # "<team> total [line]" with the line directly after "total" (premium ladder).
    import re as _re
    _pat = _re.compile(
        rf"^(?:50 over {_re.escape(bat_code)}(?: \d)?|"
        rf"(?:{_re.escape(bat)}|{_re.escape(bat_code)}) total(?: \d+(?:\.\d+)?)?)$")
    tlegs = []
    for ev, legs in legs_by_event.items():
        if _pat.match(ev.lower().strip()):
            tlegs.extend(legs)
    if not tlegs or not mlegs:
        return [], {}

    # market marginals
    cuts = [l.cut for l in tlegs]
    mu = sum(cuts) / len(cuts)                       # consensus centre of the quoted lines
    # sd was measured at 15.0 overs = 35 overs of innings left. Remaining-total variance
    # shrinks roughly linearly with overs left (sum of per-over variances), so scale by
    # sqrt(overs_left/35). At the measurement point the factor is 1; late innings it
    # tightens toward the market line instead of pretending day-long uncertainty.
    sd = float(curve["sd_total_at_15ov"])
    try:
        ov_txt = (feed_overs or "").split("/")[0]
        balls = int(float(ov_txt)) * 6 + round((float(ov_txt) % 1) * 10)
        overs_left = max(0.5, 50.0 - balls / 6.0)
        sd *= math.sqrt(min(1.0, overs_left / 35.0))
    except Exception:
        pass
    b = float(curve["logit_b"])
    a = float(curve["logit_a"])
    # devig win prob for the bat-first team from the best two-sided books
    probs = []
    for book, (back, lay) in (match_odds.get(bat_code) or {}).items():
        p_b = (implied_prob(back) + implied_prob(lay)) / 2.0
        o = (match_odds.get({"ind": "eng", "eng": "ind"}.get(bat_code, "")) or {}).get(book)
        if o:
            p_o = (implied_prob(o[0]) + implied_prob(o[1])) / 2.0
            probs.append(p_b / (p_b + p_o))
        else:
            probs.append(min(0.99, p_b))
    p_win = sum(probs) / len(probs) if probs else 0.5

    model = {"mu": round(mu, 1), "sd": round(sd, 1), "p_win_market": round(p_win, 4),
             "logit_b": b, "n_hist": curve["n_matches"]}

    # Split criterion — a deliberate design correction. The original min-max-the-worst-
    # quadrant idea is degenerate for a 2-leg correlated pair: one quadrant loses BOTH
    # legs, so the worst case is ~-(85..100)% of stake at EVERY split, and any worst-case
    # floor above that filters out everything, always. The meaningful hedge is the classic
    # one: pick the split that EQUALISES the two mixed quadrants (exactly one leg wins),
    # so whichever single outcome lands, the P&L is the same — then state the double-win
    # bonus, and the double-loss quadrant's probability and cost, out loud. Rank by EV.
    out = []
    for tl in tlegs:
        # Quadrant threshold: below-legs win AT their cut, so the split falls one above it
        # (see XHedge.qthr). Above-legs win from the cut upward, so it splits at the cut.
        qthr = tl.cut if tl.wins_above else tl.cut + 1
        qp = joint_quadrants(qthr, mu, sd, a, b, p_win)
        for ml in mlegs:
            best = None
            for w in [i / 100.0 for i in range(3, 98)]:    # split grid 0.03..0.97
                st, sm = w, 1.0 - w
                pays, mixed = [], []
                for (t_hi, res) in [(True, "win"), (True, "lose"),
                                    (False, "win"), (False, "lose")]:
                    t_leg_wins = (t_hi == tl.wins_above)
                    m_unit = ml.win_pnl if res == "win" else ml.lose_pnl
                    pnl = (st * (tl.decimal - 1.0) if t_leg_wins else -st) + sm * m_unit
                    pays.append(pnl)
                    if t_leg_wins != (m_unit > 0):     # exactly one leg wins
                        mixed.append(pnl)
                imbalance = abs(mixed[0] - mixed[1]) if len(mixed) == 2 else 0.0
                ev = sum(p * x for p, x in zip(qp, pays))
                if best is None or imbalance < best[0]:
                    best = (imbalance, ev, w, pays)
            _, ev, w, pays = best
            worst = min(pays)
            wq = ["T-hi & win", "T-hi & lose", "T-lo & win", "T-lo & lose"][
                pays.index(worst)]
            out.append(XHedge(tl, ml, qp, qthr, w, round(ev * 100, 2),
                              round(worst * 100, 2), wq, tl.rate_assumed))
    out = [h for h in out if h.worst_pct >= floor_pct]
    out.sort(key=lambda h: (h.rate_assumed, -h.ev_pct))
    return out, model


# ── Output ────────────────────────────────────────────────────────────────────

def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[1])
    ap.add_argument("--stake", type=float, default=1000.0, help="total stake basis (Rs)")
    # Default -100 = no filter. A worst-case floor sounds prudent but is structurally
    # unreachable for a 2-leg correlated hedge (the double-loss quadrant costs most of
    # the stake at every split), so a -25 default filtered out everything, always.
    # The floor exists for users who want to bound the SIZE of that quadrant's loss.
    ap.add_argument("--floor", type=float, default=-100.0,
                    help="Tier-2 worst-case floor as %% of stake (default -100 = off)")
    ap.add_argument("--top", type=int, default=8, help="detail blocks to print per tier")
    ap.add_argument("--rebuild-cache", action="store_true")
    args = ap.parse_args()

    curve = build_win_curve(rebuild=args.rebuild_cache)
    feed = read_feed()

    active, fmt = feed["active"], feed["fmt"]
    print("=" * 76)
    print(f"XHEDGE SCAN  |  {active}  |  score: {feed['score'] or '?'}  "
          f"overs: {feed['overs'] or '?'}")
    print(f"history: {curve['n_matches']} ODIs (>= {MIN_YEAR}), "
          f"logit slope b={curve['logit_b']:.4f}/run, "
          f"total sd @15ov = {curve['sd_total_at_15ov']} ({curve['sd_source']})")
    if fmt != 50:
        print(f"WARNING: feed fmt={fmt!r} — win curve is fitted on 50-over ODIs only")
    print("ASSUMES 1st innings in progress. If the chase has started, Tier 2 is invalid.")
    print("=" * 76)

    # figure out who is batting from which team has innings-total markets
    bat_code = None
    for ev in feed["legs_by_event"]:
        e = ev.lower()
        if e.startswith("50 over "):
            bat_code = e.split("50 over ", 1)[1].split()[0]
            break
    teams = {"ind": "india", "eng": "england"}
    bat = teams.get(bat_code, bat_code or "?")
    opp_code = next((c for c in feed["match_odds"] if c != bat_code), None)
    opp = teams.get(opp_code, opp_code or "?")

    # ---- TIER 1 ----
    t1 = scan_tier1(feed["legs_by_event"], args.stake)
    print(f"\nTIER 1 — LOCKS & COMPLEMENTS ({len(t1)} found)")
    print("-" * 76)
    if not t1:
        print("  none at current prices")
    for g in t1[:args.top]:
        sa, sb, lo, mid, hi = g.zones(args.stake)
        flag = "  [RATE ASSUMED - verify on screen]" if g.rate_assumed else ""
        print(f"\n  [{g.kind}] {g.event}{flag}")
        print(f"    {g.above.label:44s} stake Rs{sa:7.2f}")
        print(f"    {g.below.label:44s} stake Rs{sb:7.2f}")
        if g.kind == "complement":
            print(f"    either outcome: Rs{lo:+.2f} / Rs{hi:+.2f}  "
                  f"(edge {g.worst_pct:+.2f}%)")
        else:
            print(f"    T <= {g.below.cut}: Rs{lo:+.2f}   "
                  f"T in [{g.above.cut},{g.below.cut}]: Rs{mid:+.2f} (WIN BOTH)   "
                  f"T >= {g.below.cut + 1}: Rs{hi:+.2f}")
            print(f"    worst case {g.worst_pct:+.2f}%  |  win-both zone pays "
                  f"{g.best_pct:+.2f}%")

    # classic complements through the strict path, for completeness
    snap = live_bridge.get_snapshot()
    if snap is not None:
        arbs = find_arbs_aligned(snap.premiums, snap.sessions, min_edge_pct=0.0)
        if arbs:
            print(f"\n  hedge_engine complements (rate-verified): {len(arbs)}")
            for h in arbs[:5]:
                print(f"    {h.event:30s} {h.kind:6s} edge {h.edge_pct:+.2f}%  "
                      f"({h.premium.side} {h.premium.line} vs {h.session.side} "
                      f"{h.session.line})")

    # ---- TIER 2 ----
    mlegs = match_legs(feed["match_odds"], bat_code or "", opp_code or "")
    t2, model = scan_tier2(feed["legs_by_event"], mlegs, bat_code or "",
                           curve, feed["match_odds"], bat, opp,
                           args.floor, args.stake, feed_overs=feed["overs"])
    print(f"\n\nTIER 2 — CORRELATION HEDGES: innings total x match odds "
          f"({len(t2)} above the {args.floor:g}% worst-case floor)")
    if model:
        print(f"model: total ~ N({model['mu']}, {model['sd']})  |  "
              f"P({bat} win) market = {model['p_win_market']:.1%}  |  "
              f"correlation slope from {model['n_hist']} ODIs")
    print("-" * 76)
    if not t2:
        print("  none clear the floor — the double-loss quadrant is too expensive "
              "at current prices")
    for h in t2[:args.top]:
        st, sm, rows = h.payoff_table(args.stake)
        flag = "  [RATE ASSUMED - verify on screen]" if h.rate_assumed else ""
        print(f"\n  {h.tleg.label}  +  {h.mleg.label}{flag}")
        print(f"    split: Rs{st:.0f} on total leg / Rs{sm:.0f} on match leg   "
              f"EV {h.ev_pct:+.2f}%   worst {h.worst_pct:+.2f}% ({h.worst_quad})")
        for tpl, p, pnl in rows:
            nm = tpl % (h.qthr, bat)
            print(f"      {nm:34s} p={p:5.1%}   Rs{pnl:+9.2f}")

    print("\n" + "=" * 76)
    print("Caveats: fancy settlement YES>=L / NO<L assumed; ties/NR ignored on match")
    print("legs; Tier 2 is model-EV, not a lock — the double-loss quadrant is real.")
    print("[rate?] quotes use an ASSUMED evens rate; confirm on screen before acting.")


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    main()
