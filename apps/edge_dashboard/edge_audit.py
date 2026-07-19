"""
edge_audit.py — HONEST structural audit of the opening-line log (v2).

v1 overstated the edge. This version fixes the four things a Fable-5 review flagged:

  1. MATCH CLUSTERING. ~6.6 player lines share one pitch/collapse/dew, so rows are
     NOT independent. Effective sample is the number of MATCHES (~1.1k), not rows
     (~7.4k). Every confidence interval here is a bootstrap that resamples MATCHES,
     not rows — so n is reported in matches and CIs are ~1.5-2x wider (honest).

  2. BREAK-EVEN IS NOT 50%. Session/fancy books carry a spread and integer lines add
     a push tax (equal = LOSS). Lay break-even is ~52.5%, not 50%. Every segment is
     judged against BREAK_EVEN, and a segment only counts as "edge" if its clustered
     95% CI LOWER bound clears it.

  3. DIFF ROWS ARE NOT DIRTY DATA — THEY'RE BACK BETS. result_check==DIFF exactly iff
     manual result != lay-settlement, which is what a BACK bet looks like. So
     "exclude DIFF -> 54%" was conditioning on lay-direction bets (the human's picks),
     NOT cleaning. We report the split as a SELECTION diagnostic, never as structure.

  4. VENUES: raw per-ground win-rates are mostly small-sample noise across 60+ grounds
     (Bay Oval's 68% was 3 matches). We apply empirical-Bayes shrinkage toward the
     grand mean, weighted by MATCH count, and rank by the SHRUNK rate.

Ground truth: a LAY wins iff actual_runs < line (strict; equal = LOSS).
No strike price exists in this log -> win-rate only; real EV needs price_logger's feed.
"""
from __future__ import annotations
import re
import numpy as np
import pandas as pd

CSV = "playertoday_combined_all.csv"
TODAY = pd.Timestamp("2026-07-07")
BREAK_EVEN = 0.525          # assumed lay break-even (vig + push tax). State it, don't hide it.
PRIOR_MATCHES = 6           # EB shrinkage strength for venues, in match-equivalents
N_BOOT = 2000
_RNG = np.random.default_rng(0)   # fixed seed: reproducible, no Date.now needed


def norm_book(b):
    if not isinstance(b, str):
        return "unknown"
    tok = re.split(r"[^a-zA-Z]", b.strip().lower(), maxsplit=1)[0]
    # fold obvious typos (premiun/pemium/prem -> premium, d/dia -> diamond, etc.)
    for canon in ("premium", "diamond", "fancy", "tom"):
        if tok and (canon.startswith(tok) or tok.startswith(canon[:3])):
            return canon
    return tok or "unknown"


def line():
    print("-" * 70)


def cluster_ci(sub):
    """95% CI for lay-win-rate, resampling by MATCH cluster. Returns (lo, hi, n_matches)."""
    g = sub.groupby("cid")["lay_won"].agg(["sum", "count"])
    w = g["sum"].to_numpy(float)
    n = g["count"].to_numpy(float)
    C = len(w)
    if C < 2:
        return (np.nan, np.nan, C)
    idx = _RNG.integers(0, C, size=(N_BOOT, C))
    rates = w[idx].sum(1) / n[idx].sum(1)
    return (np.percentile(rates, 2.5), np.percentile(rates, 97.5), C)


def verdict(p, lo, hi):
    """Is the segment a real edge vs BREAK_EVEN, given the clustered CI?"""
    if np.isnan(lo):
        return "thin"
    if lo > BREAK_EVEN:
        return "EDGE"           # even the pessimistic bound beats break-even
    if hi < BREAK_EVEN:
        return "no-edge"        # confidently below break-even (fade candidate if far)
    return "unclear"            # CI straddles break-even -> not bettable on this alone


def show(label, sub):
    p = sub["lay_won"].mean()
    lo, hi, C = cluster_ci(sub)
    tag = verdict(p, lo, hi)
    ci = f"[{lo*100:4.1f},{hi*100:4.1f}]" if not np.isnan(lo) else "   n/a   "
    print(f"   {label:26} {p*100:5.1f}%  CI{ci}  {len(sub):>5}r/{C:>4}m  {tag}")


# ── load + clean ────────────────────────────────────────────────────────────
df = pd.read_csv(CSV)
df["line"] = pd.to_numeric(df["line"], errors="coerce")
df["actual_runs"] = pd.to_numeric(df["actual_runs"], errors="coerce")
df["date"] = pd.to_datetime(df["date"], errors="coerce")
df["book_n"] = df["book"].map(norm_book)

s = df[df["line"].notna() & df["actual_runs"].notna() & df["date"].notna()
       & (df["date"] <= TODAY)].copy()
s["lay_won"] = s["actual_runs"] < s["line"]                 # strict; equal = loss
s["cid"] = s["date"].dt.strftime("%Y%m%d") + "|" + s["match"].astype(str)   # match cluster
n_matches = s["cid"].nunique()
print(f"settled rows {len(s)} across {n_matches} matches "
      f"(~{len(s)/n_matches:.1f} lines/match -> that ratio is why CIs are match-clustered)")
print(f"break-even assumed at {BREAK_EVEN*100:.1f}% (session spread + integer-push tax)")

# ── 0. HEADLINE ─────────────────────────────────────────────────────────────
line(); print("0. HEADLINE — lay every opening line blind (fmt: rate  CI[lo,hi]  rows/matches  verdict)")
show("all settled", s)
print("   -> the CI, clustered by match, is the honest read; compare its LOW end to break-even.")

# selection diagnostic (NOT cleaning): lay-bet rows vs back-bet rows
line(); print("   SELECTION diagnostic (why 'exclude DIFF -> 54%' was misleading):")
lay_bets = s[s["result_check"].astype(str) == "match"]
back_bets = s[s["result_check"].astype(str) == "DIFF"]
show("rows bet as LAY", lay_bets)
show("rows bet as BACK", back_bets)
print("   -> the gap is the human bettor's selection skill, not a market bias you can farm.")

# ── 1. STABILITY ────────────────────────────────────────────────────────────
line(); print("1. STABILITY — persistent, or composition drift? (by year)")
for yr, sub in s.groupby(s["date"].dt.year):
    show(str(yr), sub)
print("   note: 2026-01 alone is ~17% of data and `src` (playertoday/playerlatest) splits")
print("   on the year axis — treat any 2025->2026 lift as composition, not the market softening.")

# ── 2. BY BOOK ──────────────────────────────────────────────────────────────
line(); print("2. BY BOOK — soft vs sharp")
for b, sub in s.groupby("book_n"):
    if len(sub) >= 100:
        show(b, sub)

# ── 3. BY LINE SIZE ─────────────────────────────────────────────────────────
line(); print("3. BY LINE SIZE")
bands = [0, 12, 16, 20, 25, 30, 999]; labs = ["<12", "12-16", "16-20", "20-25", "25-30", "30+"]
s["band"] = pd.cut(s["line"], bins=bands, labels=labs, right=False)
for b, sub in s.groupby("band", observed=True):
    if len(sub) >= 60:
        show(f"line {b}", sub)

# ── 4. BY VENUE (empirical-Bayes shrunk) ────────────────────────────────────
line(); print("4. BY VENUE — EB-shrunk toward the mean, weighted by MATCH count")
s["venue_s"] = s["venue"].astype(str).str.split(",").str[0].str.strip()
p0 = s["lay_won"].mean()
rows_per_match = len(s) / n_matches
kappa = rows_per_match * PRIOR_MATCHES        # pseudo-rows equal to PRIOR_MATCHES matches
v = s.groupby("venue_s").agg(wins=("lay_won", "sum"), n=("lay_won", "count"),
                             m=("cid", "nunique"))
v = v[v["m"] >= 3]
v["raw"] = v["wins"] / v["n"]
v["shrunk"] = (v["wins"] + p0 * kappa) / (v["n"] + kappa)     # EB shrink toward p0
v["gap"] = v["shrunk"] - p0
print(f"   grand mean p0={p0*100:.1f}%, shrink kappa={kappa:.0f} rows (~{PRIOR_MATCHES} matches). "
      f"grounds with >=3 matches: {len(v)}")
print(f"   {'venue':30} {'raw':>6} {'shrunk':>7} {'matches':>8}")
print("   -- top 6 by SHRUNK (lay-friendly, after shrinkage) --")
for name, r in v.sort_values("shrunk", ascending=False).head(6).iterrows():
    print(f"   {name[:30]:30} {r['raw']*100:5.1f}% {r['shrunk']*100:6.1f}% {int(r['m']):>8}")
print("   -- bottom 6 by SHRUNK (roads: fade lays / back overs) --")
for name, r in v.sort_values("shrunk").head(6).iterrows():
    print(f"   {name[:30]:30} {r['raw']*100:5.1f}% {r['shrunk']*100:6.1f}% {int(r['m']):>8}")
print("   -> compare raw vs shrunk: small-match grounds collapse toward p0; that collapse")
print("      is the point. Only grounds still far from p0 after shrinkage are candidates.")

# ── VERDICT ─────────────────────────────────────────────────────────────────
line(); print(f"VERDICT — segments whose clustered 95% CI LOWER bound clears {BREAK_EVEN*100:.1f}%:")
found = []
for b, sub in s.groupby("book_n"):
    if len(sub) >= 150:
        lo, hi, C = cluster_ci(sub)
        if lo > BREAK_EVEN:
            found.append((f"book={b}", sub["lay_won"].mean(), lo, C))
for (b, band), sub in s.groupby(["book_n", "band"], observed=True):
    if len(sub) >= 150:
        lo, hi, C = cluster_ci(sub)
        if lo > BREAK_EVEN:
            found.append((f"{b} {band}", sub["lay_won"].mean(), lo, C))
if found:
    for name, p, lo, C in sorted(found, key=lambda x: -x[2]):
        print(f"   {name:22} {p*100:5.1f}%  (CI low {lo*100:.1f}%, {C} matches)")
else:
    print("   NONE. No blind segment clears break-even with confidence once clustered.")
    print("   => the edge (if any) needs the MODEL (venue-par + form + line), not a flat rule,")
    print("      and real EV needs the live-price feed (price_logger) — win-rate alone can't")
    print("      prove profit against an unknown vig.")
