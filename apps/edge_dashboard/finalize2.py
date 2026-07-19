"""Final merge: fold BOTH enrichment layers into the master and rebuild the
continuous, deduped, date-sorted log.

Layer 1 (enrich/*_out.json)  = the 2026 scorecards (venue+scores, name-unique).
Layer 2 (enrich2/*_out.json) = the online DATES + venue + scores for the ~400
                               previously-undated matches (mostly 2025).
Layer 3 (enrich2/auto_dates.json) = 31 matches dated exactly from the tab name.

Cross-year name collisions are guarded: Layer-1 sets a 'scorecard' date on
playertoday rows; Layer-2/3 only touch rows NOT already scorecard-dated, and for
playertoday rows only if the new date is within 60 days of the row's own date
(so a 2025 date can never overwrite a 2026 game that merely shares a name).
"""
import glob, json, re
import pandas as pd

df = pd.read_csv("combined_raw.csv")
for c in ["verify_conf", "venue", "actual_runs", "out", "lay_computed", "result_check"]:
    df[c] = pd.Series([pd.NA] * len(df), dtype=object)


def load(pat):
    ven, look, cdate = {}, {}, {}
    for f in sorted(glob.glob(pat)):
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
                a = p.get("actual_runs")
                if a is not None:
                    look[(mm, str(p.get("player")).strip())] = (a, p.get("out"))
    return ven, look, cdate


ven1, look1, cdate1 = load("enrich/*_out.json")          # 2026 layer
# 2025 dating layer + score-fill layer (enrich3 loads second so its corrected
# dates/scores override the dating-pass values for the same match/player).
ven2, look2, cdate2 = load("enrich2/*_out.json")
v3, l3, c3 = load("enrich3/*_out.json")
ven2.update(v3); look2.update(l3); cdate2.update(c3)
# enrich6 = dedicated runs-fill for players still blank in already-dated matches.
# Merge its scores into BOTH look1 and look2 so whichever date-layer fires for a
# match applies them (2026 matches settle via layer 1, 2025 via layer 2).
_, l6, _ = load("enrich6/*_out.json")
look1.update(l6); look2.update(l6)
adates = json.load(open("enrich2/auto_dates.json", encoding="utf-8"))


def near(a, b, days):
    try:
        return abs((pd.to_datetime(a) - pd.to_datetime(b)).days) <= days
    except Exception:
        return False


def set_score(i, r, look):
    key = (r["match"], str(r["player"]).strip())
    if key in look and r["market"] == "player runs" and pd.isna(df.at[i, "actual_runs"]):
        a, o = look[key]
        df.at[i, "actual_runs"] = a
        df.at[i, "out"] = o
        if pd.notna(r["line"]):
            comp = "won" if a < float(r["line"]) else "lost"
            df.at[i, "lay_computed"] = comp
            df.at[i, "result_check"] = "match" if comp == str(r["result"]) else "DIFF"


nd = nv = ns = 0
for i, r in df.iterrows():
    m = r["match"]
    latest = r["src"] == "playerlatest"

    # ---- Layer 1: 2026 scorecards ----
    cd1 = cdate1.get(m)
    if cd1 and (not latest or near(r["date"], cd1, 3)):
        if not latest:
            df.at[i, "date"] = cd1; df.at[i, "date_source"] = "scorecard"; nd += 1
        if m in ven1 and pd.isna(df.at[i, "venue"]):
            df.at[i, "venue"] = ven1[m]; nv += 1
        set_score(i, r, look1)

    # ---- Layer 2: 2025 online dates (only if not already scorecard-dated) ----
    if df.at[i, "date_source"] != "scorecard":
        cd2 = cdate2.get(m)
        ok = cd2 and (latest or near(r["date"], cd2, 60))
        if ok:
            df.at[i, "date"] = cd2; df.at[i, "date_source"] = "scorecard-2025"; nd += 1
            if m in ven2 and pd.isna(df.at[i, "venue"]):
                df.at[i, "venue"] = ven2[m]; nv += 1
            set_score(i, r, look2)

    # ---- Layer 3: exact tab-name dates ----
    if df.at[i, "date_source"] not in ("scorecard", "scorecard-2025") and m in adates:
        if latest or near(r["date"], adates[m], 60):
            df.at[i, "date"] = adates[m]; df.at[i, "date_source"] = "tab-name"; nd += 1

    if not pd.isna(df.at[i, "actual_runs"]):
        ns += 1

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

# report
allm = set(df["match"].dropna())
dated = df[df["date_source"].isin(["scorecard", "scorecard-2025", "tab-name"])]["match"].nunique()
_d = df["date"].dropna()
chk = df[df["result_check"].isin(["match", "DIFF"])]
print(f"rows: {len(df)}  (removed {removed} dups)")
print(f"date range: {_d.min()} -> {_d.max()}  ({df['date'].isna().sum()} undated)")
print(f"distinct matches: {len(allm)} | scorecard/tab-dated: {dated}")
print(f"rows with venue: {df['venue'].notna().sum()} | with player score: {df['actual_runs'].notna().sum()}")
if len(chk):
    ag = (chk["result_check"] == "match").sum()
    print(f"score-vs-your-result agreement: {ag}/{len(chk)} ({ag/len(chk)*100:.0f}%)")
print("by src:", df["src"].value_counts().to_dict())
print("date_source:", df["date_source"].value_counts().to_dict())
