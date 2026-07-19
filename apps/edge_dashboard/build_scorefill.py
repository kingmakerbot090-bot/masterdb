"""Build score-fill batches for the 94 DATED matches that still have zero player
scores. Each match already has a confirmed date (+ often venue); the agent just
needs to open that specific scorecard and fill actual_runs/out per player."""
import json, os
import pandas as pd

os.makedirs("enrich3", exist_ok=True)
d = pd.read_csv("playertoday_combined_all.csv")
pr = d[(d["market"] == "player runs") & d["player"].notna() &
       (d["player"].astype(str).str.strip() != "")].copy()
dated = pr[pr["date_source"].isin(["scorecard", "scorecard-2025", "tab-name", "sheet-name"])]

# matches with zero scores at all
g = dated.groupby("match")["actual_runs"].apply(lambda s: s.notna().any())
zero = set(g[~g].index)

rows = []
for m in sorted(zero):
    sub = dated[dated["match"] == m]
    date = sub["date"].mode().iloc[0] if len(sub["date"].mode()) else sub["date"].iloc[0]
    venue = ""
    v = sub["venue"].dropna()
    if len(v):
        venue = str(v.iloc[0])
    players = sorted({(str(p).strip(), (float(l) if pd.notna(l) else None))
                      for p, l in zip(sub["player"], sub["line"])})
    rows.append({"match": m, "date": str(date)[:10], "venue": venue,
                 "players": [{"player": p, "line": l} for p, l in players]})

B = 24
batches = [rows[i:i + B] for i in range(0, len(rows), B)]
for bi, b in enumerate(batches):
    json.dump(b, open(f"enrich3/sbatch_{bi:02d}.json", "w", encoding="utf-8"), indent=1)
print(f"{len(rows)} zero-score matches -> {len(batches)} batches (sbatch_00..{len(batches)-1:02d})")
