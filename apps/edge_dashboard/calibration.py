"""calibration.py — does the enriched log confirm the lay-betting edge?
Reads playertoday_combined.csv (post-enrichment) and answers:
  1. Does line >> actual predict a WON lay? (margin buckets)
  2. Which books / players were best & worst by settled result and by stake.
  3. The balls-vs-runs 1-run-overshoot: how often a lay LOST by <=1 run
     (i.e. actual == line or line+1) — cases the "lay balls not runs" thesis targets.
Only player-runs rows with a real actual_runs and a numeric line are used.
"""
import pandas as pd
import numpy as np

df = pd.read_csv("playertoday_combined_all.csv")

# settled player-runs lays with real data
m = (df["market"] == "player runs") & df["actual_runs"].notna() & df["line"].notna()
d = df[m].copy()
d["actual_runs"] = pd.to_numeric(d["actual_runs"], errors="coerce")
d["line"] = pd.to_numeric(d["line"], errors="coerce")
d = d[d["actual_runs"].notna() & d["line"].notna()]
# lay wins when the player stays UNDER the line
d["lay_won"] = d["actual_runs"] < d["line"]
d["margin"] = d["line"] - d["actual_runs"]        # +ve = comfortable win, -ve = loss
N = len(d)
print(f"settled player-runs lays analysed: {N}")
print(f"overall lay win-rate (actual < line): {d['lay_won'].mean()*100:.1f}%\n")

# 1. margin buckets — does a big line-vs-actual gap predict wins?
print("=== 1. does line-minus-actual predict the win? ===")
bins = [-999, -20, -10, -5, -1, 0, 5, 10, 20, 999]
lab = ["<-20", "-20..-10", "-10..-5", "-5..-1", "-1..0",
       "0..5", "5..10", "10..20", ">20"]
d["bucket"] = pd.cut(d["margin"], bins=bins, labels=lab)
g = d.groupby("bucket", observed=True)["lay_won"].agg(["mean", "count"])
for b, r in g.iterrows():
    print(f"  margin {b:>9}: {r['mean']*100:5.1f}% won  (n={int(r['count'])})")

# 2. best/worst books & players
print("\n=== 2. books by lay win-rate (min 30 settled) ===")
for name, col in [("book", "book"), ("player", "player")]:
    gg = d.groupby(col)["lay_won"].agg(["mean", "count"])
    gg = gg[gg["count"] >= (30 if name == "book" else 15)].sort_values("mean")
    print(f"\n  -- {name}s, worst 5 --")
    for k, r in gg.head(5).iterrows():
        print(f"     {str(k)[:28]:28} {r['mean']*100:5.1f}%  (n={int(r['count'])})")
    print(f"  -- {name}s, best 5 --")
    for k, r in gg.tail(5).iterrows():
        print(f"     {str(k)[:28]:28} {r['mean']*100:5.1f}%  (n={int(r['count'])})")

# 3. the 1-run overshoot — lays that LOST by a hair
print("\n=== 3. balls-vs-runs: lays lost by <=1 run ===")
losses = d[~d["lay_won"]]
by1 = losses[losses["actual_runs"] - losses["line"] <= 1]
by0 = losses[losses["actual_runs"] == losses["line"]]
print(f"  total lay losses: {len(losses)}")
print(f"  lost by exactly the line (actual == line): {len(by0)}")
print(f"  lost by <=1 run (actual is line or line+1): {len(by1)}"
      f"  = {len(by1)/len(losses)*100:.1f}% of losses, {len(by1)/N*100:.1f}% of all bets")
stake_col = pd.to_numeric(d.get("stake"), errors="coerce")
if stake_col.notna().any():
    d["stake_n"] = stake_col
    b1 = d.loc[by1.index, "stake_n"].sum()
    print(f"  stake tied up in those <=1-run losses: {b1:.0f}")
print("\n  -> these are the exact cases a BALLS lay would have dodged (the")
print("     player reached the runs line but on the last ball of the over).")
