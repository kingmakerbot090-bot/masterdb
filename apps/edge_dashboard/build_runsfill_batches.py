"""Build score-fill batches for players whose actual_runs is still blank in a
match that IS already dated. Each match already has date+venue; the agent just
reads that scorecard and returns each named player's runs + out status."""
import json, os
import pandas as pd

os.makedirs("enrich6", exist_ok=True)
d = pd.read_csv("playertoday_combined_all.csv")
pr = d[(d["market"] == "player runs") & d["player"].notna()
       & (d["player"].astype(str).str.strip() != "")]
b = pr[pr["actual_runs"].isna() & pr["date_source"].astype(str).str.startswith("scorecard")]

rows = []
for m, g in b.groupby("match"):
    date = g["date"].mode().iloc[0] if len(g["date"].mode()) else g["date"].iloc[0]
    ven = ""
    v = d[d["match"] == m]["venue"].dropna()
    if len(v):
        ven = str(v.iloc[0])
    players = sorted({(str(p).strip(), (float(l) if pd.notna(l) else None))
                      for p, l in zip(g["player"], g["line"])})
    rows.append({"match": m, "date": str(date)[:10], "venue": ven,
                 "players": [{"player": p, "line": l} for p, l in players]})

B = 30
batches = [rows[i:i + B] for i in range(0, len(rows), B)]
for bi, b2 in enumerate(batches):
    json.dump(b2, open(f"enrich6/rbatch_{bi:02d}.json", "w", encoding="utf-8"), indent=1)
print(f"{len(rows)} matches, {sum(len(r['players']) for r in rows)} blank players -> {len(batches)} batches")
