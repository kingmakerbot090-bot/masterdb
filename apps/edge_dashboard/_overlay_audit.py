"""How many overlaid scores sit on a row whose date != the scorecard's date?
Those are wrong-game contamination (same team-pair, different match)."""
import glob, json
import pandas as pd

cache_date, cache_players = {}, {}
for f in sorted(glob.glob("enrich/*_out.json")):
    try:
        data = json.load(open(f, encoding="utf-8"))
    except Exception:
        continue
    for m in data:
        mm = m.get("match")
        if mm and m.get("date"):
            cache_date[mm] = str(m["date"])[:10]

df = pd.read_csv("playertoday_combined_all.csv")
df = df[df["actual_runs"].notna()].copy()
df["is_latest"] = df["sheet"].astype(str).str.startswith("latest:")

def gap(r):
    cd = cache_date.get(r["match"])
    if not cd or pd.isna(r["date"]):
        return None
    try:
        return abs((pd.to_datetime(r["date"]) - pd.to_datetime(cd)).days)
    except Exception:
        return None

df["gap"] = df.apply(gap, axis=1)
lat = df[df["is_latest"]]
print(f"rows with actual_runs total: {len(df)}")
print(f"  from playerlatest: {len(lat)}")
bad = lat[lat["gap"].notna() & (lat["gap"] > 2)]
good = lat[lat["gap"].notna() & (lat["gap"] <= 2)]
none = lat[lat["gap"].isna()]
print(f"  playerlatest scores where row-date matches scorecard-date (<=2d): {len(good)}  (OK)")
print(f"  playerlatest scores where dates DIFFER (>2d): {len(bad)}  (WRONG-GAME contamination)")
print(f"  playerlatest scores with no cache date to compare: {len(none)}")
if len(bad):
    print("\nsample contaminated rows (row-date vs scorecard-date):")
    for _, r in bad.head(8).iterrows():
        print(f"  {r['date']}  {str(r['match'])[:40]:40}  {str(r['player'])[:16]:16} "
              f"scorecard={cache_date.get(r['match'])}  gap={int(r['gap'])}d")
