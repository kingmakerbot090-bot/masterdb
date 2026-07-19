"""Re-label player-runs bets from the SCORECARD (authoritative), overriding the
manual pass/fail where they conflict. Rule: lay wins iff actual_runs < line;
actual == line (out on the same score) => LOST.

Adds:
  validated_result  = scorecard result where we have a real score, else manual
  result_source     = 'scorecard' | 'manual'
  corrected         = True where scorecard overrode a wrong manual entry
Keeps the original `result` column untouched for traceability.
"""
import pandas as pd

d = pd.read_csv("playertoday_combined_all.csv")
d["validated_result"] = d["result"]
d["result_source"] = "manual"
d["corrected"] = False

pr = (d["market"] == "player runs") & d["actual_runs"].notna() & d["line"].notna()
a = pd.to_numeric(d.loc[pr, "actual_runs"], errors="coerce")
ln = pd.to_numeric(d.loc[pr, "line"], errors="coerce")
comp = pd.Series(["won" if (pd.notna(x) and pd.notna(y) and x < y) else "lost"
                  for x, y in zip(a, ln)], index=a.index)
d.loc[pr, "validated_result"] = comp
d.loc[pr, "result_source"] = "scorecard"
d.loc[pr, "corrected"] = comp.values != d.loc[pr, "result"].values

d.to_csv("playertoday_combined_all.csv", index=False)
d.to_excel("playertoday_combined_all.xlsx", index=False)

nsc = (d["result_source"] == "scorecard").sum()
ncorr = d["corrected"].sum()
print(f"player-runs relabelled from scorecard: {nsc} rows")
print(f"  manual entries CORRECTED (were wrong): {ncorr}")
print("  corrected breakdown (manual -> scorecard):")
cc = d[d["corrected"]]
print("   ", cc.groupby(["result", "validated_result"]).size().to_dict())
# equal-line rows now all lost?
eq = d[pr].copy()
eq["a"] = pd.to_numeric(eq["actual_runs"], errors="coerce")
eq["l"] = pd.to_numeric(eq["line"], errors="coerce")
eqe = eq[eq["a"] == eq["l"]]
print(f"  equal-line rows: {len(eqe)} -> validated all 'lost': {(eqe['validated_result']=='lost').all()}")
