"""Build PLAYER-CENTRIC score batches for players still blank after the
match-centric runs-fill. The player is the ground truth (a real bet); the match
label may be wrong. So the agent is told to find THIS PLAYER's innings within +-3
days of the bet-date and report the runs, regardless of the labelled match.
Outputs go to enrich6/pc_*.json ; results (enrich6/pc_*_out.json) fold via finalize2."""
import glob, json, os
import pandas as pd

# players already scored by the match-centric pass (don't re-fetch)
done = set()
for f in glob.glob("enrich6/*_out.json"):
    try:
        for m in json.load(open(f, encoding="utf-8")):
            for p in m.get("players", []):
                if p.get("actual_runs") is not None:
                    done.add((m["match"], str(p.get("player")).strip()))
    except Exception:
        pass

d = pd.read_csv("playertoday_combined_all.csv")
pr = d[(d["market"] == "player runs") & d["player"].notna()
       & (d["player"].astype(str).str.strip() != "")
       & d["date_source"].astype(str).str.startswith("scorecard")]
blank = pr[pr["actual_runs"].isna()]

rows = []
for m, g in blank.groupby("match"):
    date = g["date"].mode().iloc[0] if len(g["date"].mode()) else g["date"].iloc[0]
    players = []
    for p, l in sorted({(str(pp).strip(), (float(ll) if pd.notna(ll) else None))
                        for pp, ll in zip(g["player"], g["line"])}):
        if (m, p) in done:
            continue
        players.append({"player": p, "line": l})
    if players:
        rows.append({"match": m, "date": str(date)[:10], "players": players})

B = 30
batches = [rows[i:i + B] for i in range(0, len(rows), B)]
for bi, b in enumerate(batches):
    json.dump(b, open(f"enrich6/pc_{bi:02d}.json", "w", encoding="utf-8"), indent=1)
print(f"{len(rows)} matches, {sum(len(r['players']) for r in rows)} still-blank players "
      f"-> {len(batches)} player-centric batches (pc_00..{len(batches)-1:02d})")
