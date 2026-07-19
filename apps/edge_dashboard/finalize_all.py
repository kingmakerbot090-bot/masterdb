"""Finalize the merged betting log from combined_raw.csv:
  1. Overlay scorecard enrichment (venue/actual_runs/out) with a SEASON GUARD:
       - playertoday rows: match by name (the enrich set was built from these &
         is name-unique), then set the row date to the scorecard's real date.
       - playerlatest rows: apply ONLY if the sheet-name date is within 3 days of
         the scorecard date — so a 2025 game never borrows a 2026 scorecard.
  2. Dedupe TRUE duplicates: same date+match+player+market+book+line.
  3. Sort by date (continuous) and write playertoday_combined_all.xlsx/.csv.
"""
import glob, json, re
import pandas as pd

TOL = 3
df = pd.read_csv("combined_raw.csv")
for c in ["verify_conf", "venue", "actual_runs", "out", "lay_computed", "result_check"]:
    df[c] = pd.Series([pd.NA] * len(df), dtype=object)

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


def within(a, b):
    try:
        return abs((pd.to_datetime(a) - pd.to_datetime(b)).days) <= TOL
    except Exception:
        return False


nv = npl = 0
for i, r in df.iterrows():
    m = r["match"]
    cd = cdate.get(m)
    is_latest = r["src"] == "playerlatest"
    # season guard
    if is_latest:
        if not (cd and within(r["date"], cd)):
            continue
    else:
        if cd is None and m not in ven:
            continue
    if m in ven and pd.isna(r["venue"]):
        df.at[i, "venue"] = ven[m]; nv += 1
    if not is_latest and cd:          # trust the scorecard date for playertoday
        df.at[i, "date"] = cd; df.at[i, "date_source"] = "scorecard"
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

# dedupe true duplicates
norm = lambda s: re.sub(r"\s+", " ", str(s).strip().lower())
df["_k"] = (df["date"].astype(str) + "|" + df["match"].map(norm) + "|" + df["player"].map(norm)
            + "|" + df["market"].map(norm) + "|" + df["book"].map(norm) + "|" + df["line"].astype(str))
before = len(df)
df["_has"] = df["actual_runs"].notna().astype(int)
df = df.sort_values("_has", ascending=False).drop_duplicates("_k", keep="first")
removed = before - len(df)

df["_dt"] = pd.to_datetime(df["date"], errors="coerce")
df = (df.sort_values(["_dt", "match", "market", "player"], na_position="last")
      .drop(columns=["_k", "_has", "_dt"]).reset_index(drop=True))

df.to_csv("playertoday_combined_all.csv", index=False)
df.to_excel("playertoday_combined_all.xlsx", index=False)

print(f"overlay: +{nv} venues, +{npl} player scores (season-guarded)")
print(f"rows: {len(df)}  (removed {removed} true duplicates)")
_d = df["date"].dropna()
print(f"date range: {_d.min()} -> {_d.max()}  ({df['date'].isna().sum()} undated)")
print("by src:", df["src"].value_counts().to_dict())
print("result:", df["result"].value_counts().to_dict())
print("distinct matches:", df["match"].nunique())
em = set(ven)
allm = set(df["dropme"]) if False else set(df["match"].dropna())
print(f"matches enriched: {len(allm & em)} / {len(allm)}  ({len(allm - em)} still need scorecards)")
chk = df[df["result_check"].isin(["match", "DIFF"])]
if len(chk):
    ag = (chk["result_check"] == "match").sum()
    print(f"score-vs-your-result agreement: {ag}/{len(chk)} ({ag/len(chk)*100:.0f}%)")
