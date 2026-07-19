"""Build fall-of-1st-wicket fetch batches. For each match that has partnership
bets, the agent will return BOTH innings' opening-partnership (fall-of-1st-wicket)
runs + batting team + the two openers, so we can match each partnership bet to the
right innings and settle it (partnership >= line => LAY LOST; equal = lost)."""
import json, os, re
import pandas as pd

os.makedirs("enrich4", exist_ok=True)
d = pd.read_csv("playertoday_combined_all.csv")
teams = pd.read_csv("partnership_teams.csv")

pt = d[d["market"] == "1st wkt partnership"].merge(teams, on=["sheet", "excel_row"], how="left")

rows = []
for m, g in pt.groupby("match"):
    date = g["date"].mode().iloc[0] if len(g["date"].mode()) else g["date"].iloc[0]
    ven = ""
    v = g["venue"].dropna()
    if len(v):
        ven = str(v.iloc[0])
    tokens = sorted({str(t).strip() for t in g["team_token"].dropna() if str(t).strip()})
    lines = sorted({float(x) for x in g["line"].dropna()})
    rows.append({"match": m, "date": str(date)[:10], "venue": ven,
                 "team_tokens_seen": tokens, "partnership_lines": lines})

B = 35
batches = [rows[i:i + B] for i in range(0, len(rows), B)]
for bi, b in enumerate(batches):
    json.dump(b, open(f"enrich4/pbatch_{bi:02d}.json", "w", encoding="utf-8"), indent=1)
print(f"{len(rows)} matches with partnership bets -> {len(batches)} batches "
      f"(pbatch_00..{len(batches)-1:02d})")
