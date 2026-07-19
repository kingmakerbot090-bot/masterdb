"""Build lineup batches for the matches whose partnership bets are still unsettled
(ambiguous innings, OR no FoW1 yet). For each we need the FULL batting order per
innings + the fall-of-1st-wicket, so we can map ANY logged player (incl. middle
order) to a team and settle its partnership bet."""
import glob, json, os
import pandas as pd

os.makedirs("enrich5", exist_ok=True)
fow = set()
for f in glob.glob("enrich4/*_out.json"):
    try:
        data = json.load(open(f, encoding="utf-8"))
    except Exception:
        continue
    for m in data:
        if [i for i in (m.get("innings") or []) if i.get("fall_of_1st_wicket") is not None]:
            fow.add(m["match"])

d = pd.read_csv("playertoday_combined_all.csv")
pt = d[d["market"] == "1st wkt partnership"]
unresolved = pt[~pt["result_source"].astype(str).str.startswith("scorecard-partnership")]
matches = unresolved["match"].dropna().unique()

rows = []
for m in sorted(matches):
    sub = d[d["match"] == m]
    date = sub["date"].mode().iloc[0] if len(sub["date"].mode()) else sub["date"].iloc[0]
    ven = ""
    v = sub["venue"].dropna()
    if len(v):
        ven = str(v.iloc[0])
    rows.append({"match": m, "date": str(date)[:10], "venue": ven})

B = 35
batches = [rows[i:i + B] for i in range(0, len(rows), B)]
for bi, b in enumerate(batches):
    json.dump(b, open(f"enrich5/lbatch_{bi:02d}.json", "w", encoding="utf-8"), indent=1)
print(f"{len(rows)} matches need lineup resolution -> {len(batches)} batches (lbatch_00..{len(batches)-1:02d})")
