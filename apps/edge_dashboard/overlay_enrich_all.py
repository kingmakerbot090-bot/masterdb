"""Overlay the existing enrich/*_out.json cache onto playertoday_combined_all.csv
(covers playerlatest rows that share a match with an already-researched match),
then report how many matches are still un-enriched (new, would need scorecard work)."""
import glob
import json
import pandas as pd

F = "playertoday_combined_all"
df = pd.read_csv(f"{F}.csv")
for c in ["venue", "actual_runs", "out", "lay_computed", "result_check"]:
    df[c] = df[c].astype(object) if c in df.columns else pd.Series([pd.NA]*len(df), dtype=object)

# cache is keyed by match NAME, but the same team-pair can play on many dates.
# So we ONLY apply a cached scorecard when the row's date is within TOL days of the
# scorecard's real date — otherwise it's a different game with the same name.
TOL = 3
ven, look, cdate = {}, {}, {}
for f in sorted(glob.glob("enrich/*_out.json")):
    try:
        data = json.load(open(f, encoding="utf-8"))
    except Exception:
        continue
    for m in data:
        mm = m.get("match")
        if not mm:
            continue
        if m.get("venue"):
            ven[mm] = m["venue"]
        if m.get("date") and str(m["date"])[:4] in ("2025", "2026"):
            cdate[mm] = str(m["date"])[:10]
        for p in m.get("players", []):
            look[(mm, str(p.get("player")).strip())] = (p.get("actual_runs"), p.get("out"))


def date_ok(m, row_date):
    """True if the row's date matches the cached scorecard date within TOL days."""
    cd = cdate.get(m)
    if not cd or pd.isna(row_date):
        return False
    try:
        return abs((pd.to_datetime(row_date) - pd.to_datetime(cd)).days) <= TOL
    except Exception:
        return False


nv = npl = 0
for i, r in df.iterrows():
    m = r["match"]
    if not date_ok(m, r["date"]):
        continue  # same name, different game — do NOT borrow its scorecard
    if m in ven and pd.isna(r["venue"]):
        df.at[i, "venue"] = ven[m]; nv += 1
    key = (m, str(r["player"]).strip())
    if key in look and r["market"] == "player runs" and pd.isna(r["actual_runs"]):
        a, o = look[key]
        if a is not None:
            df.at[i, "actual_runs"] = a; df.at[i, "out"] = o
            if pd.notna(r["line"]):
                comp = "won" if a < float(r["line"]) else "lost"
                df.at[i, "lay_computed"] = comp
                df.at[i, "result_check"] = "match" if comp == str(r["result"]) else "DIFF"
            npl += 1

df.to_csv(f"{F}.csv", index=False)
df.to_excel(f"{F}.xlsx", index=False)

# coverage report
enriched = set(ven)
all_matches = set(df["match"].dropna())
latest_matches = set(df[df["sheet"].astype(str).str.startswith("latest:")]["match"].dropna())
latest_new = latest_matches - enriched
print(f"overlay applied: +{nv} venue cells, +{npl} player scores on the merged file")
print(f"total distinct matches: {len(all_matches)}")
print(f"  already enriched (venue/scores): {len(all_matches & enriched)}")
print(f"  NOT yet enriched: {len(all_matches - enriched)}")
print(f"playerlatest distinct matches: {len(latest_matches)}")
print(f"  of those, NEW (need scorecard research): {len(latest_new)}")
chk = df[df["result_check"].isin(["match", "DIFF"])]
if len(chk):
    ag = (chk["result_check"] == "match").sum()
    print(f"validation vs pass/fail+colours: {ag}/{len(chk)} ({ag/len(chk)*100:.0f}%)")
