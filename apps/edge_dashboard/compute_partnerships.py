"""Settle 1st-wkt partnership bets from the fetched fall-of-1st-wicket (FoW1) data.
Rule: lay WINS iff FoW1 < line; FoW1 == line or > line => LOST.

Matching a bet to the right innings:
  1. If the bet's row carries a TEAM TOKEN (e.g. RR, ZIM, CS), match it to a
     batting_team in that match's innings.
  2. Else use OPENER ADJACENCY: the player-runs rows logged just under the
     partnership row are that team's openers; match them to an innings' openers.
Writes partnership_actual + validated_result (+ corrected flag) into the master.
Idempotent — safe to re-run as more FoW1 batches land."""
import glob, json, re
import pandas as pd

# 1. FoW1 per match. enrich4 = FoW1 + openers; enrich5 = FoW1 + FULL batting order
#    (loaded second so its richer 'batters' list overrides for team assignment).
fow = {}
for f in sorted(glob.glob("enrich4/*_out.json")) + sorted(glob.glob("enrich5/*_out.json")):
    try:
        data = json.load(open(f, encoding="utf-8"))
    except Exception:
        continue
    for m in data:
        inns = [i for i in (m.get("innings") or []) if i.get("fall_of_1st_wicket") is not None]
        if inns:
            fow[m["match"]] = inns

# 2. team tokens per (sheet, excel_row)
teams = pd.read_csv("partnership_teams.csv")
tok = {(r["sheet"], int(r["excel_row"])): (str(r["team_token"]).strip()
       if pd.notna(r["team_token"]) else "") for _, r in teams.iterrows()}

# 3. opener adjacency from combined_raw: openers = player-runs rows within 6 rows
#    after a partnership row, same sheet+match
raw = pd.read_csv("combined_raw.csv")
openers_below = {}
for (sh, mt), g in raw.groupby(["sheet", "match"]):
    g = g.sort_values("excel_row")
    prs = g[g["market"] == "1st wkt partnership"]
    plr = g[g["market"] == "player runs"]
    for _, pr in prs.iterrows():
        r0 = pr["excel_row"]
        near = plr[(plr["excel_row"] > r0) & (plr["excel_row"] <= r0 + 6)]
        openers_below[(sh, int(r0))] = [str(x).strip().lower() for x in near["player"] if isinstance(x, str)]


def team_match(token, team_full):
    t = re.sub(r"[^a-z]", "", token.lower())
    tf = team_full.lower()
    if not t:
        return False
    if t in tf.replace(" ", ""):
        return True
    initials = "".join(w[0] for w in tf.split() if w)
    return t == initials or (len(t) >= 2 and initials.startswith(t))


def name_tokens(s):
    # surname-focused: keep tokens >=3 chars so "R Rickelton" matches "Ryan
    # Rickelton" on 'rickelton' and single-initial noise doesn't cause false ties.
    return {t for t in re.sub(r"[^a-z ]", " ", s.lower()).split() if len(t) >= 3}


def pick_innings(match, sh, row, line):
    inns = fow.get(match)
    if not inns:
        return None, "no-fow"
    if len(inns) == 1:
        return inns[0], "only-innings"
    # by team token
    tk = tok.get((sh, row), "")
    if tk:
        for i in inns:
            if team_match(tk, i.get("batting_team", "")):
                return i, "team-token"
    # by player adjacency: match the players logged under this partnership row to
    # whichever innings' batting order contains them. Use the FULL batter list
    # (enrich5) when available, else just the openers (enrich4).
    obs = openers_below.get((sh, row), [])
    if obs:
        obset = set()
        for o in obs:
            obset |= name_tokens(o)
        best, bestsc = None, 0
        for i in inns:
            iset = set()
            for op in (i.get("batters") or i.get("openers") or []):
                iset |= name_tokens(op)
            sc = len(obset & iset)
            if sc > bestsc:
                best, bestsc = i, sc
        if best and bestsc >= 1:
            return best, "lineup"
    return None, "ambiguous"


d = pd.read_csv("playertoday_combined_all.csv")
for c in ["partnership_actual"]:
    if c not in d.columns:
        d[c] = pd.NA
    d[c] = d[c].astype(object)

n_val = n_corr = n_amb = 0
for i, r in d.iterrows():
    if r["market"] != "1st wkt partnership" or pd.isna(r["line"]):
        continue
    inn, how = pick_innings(r["match"], r["sheet"], int(r["excel_row"]), r["line"])
    if inn is None:
        # Can't identify the team's innings — but if BOTH innings land on the same
        # side of the line, the lay result is identical either way, so settle it.
        inns = fow.get(r["match"])
        line = float(r["line"])
        if inns:
            verdicts = {"won" if i["fall_of_1st_wicket"] < line else "lost" for i in inns}
            if len(verdicts) == 1:
                res = verdicts.pop()
                d.at[i, "partnership_actual"] = min((i["fall_of_1st_wicket"] for i in inns),
                                                    key=lambda x: abs(x - line))
                d.at[i, "validated_result"] = res
                d.at[i, "result_source"] = "scorecard-partnership-both"
                was = str(r["result"])
                d.at[i, "corrected"] = (res != was)
                n_val += 1
                if res != was:
                    n_corr += 1
                continue
        n_amb += 1
        continue
    fw = inn["fall_of_1st_wicket"]
    d.at[i, "partnership_actual"] = fw
    res = "won" if fw < float(r["line"]) else "lost"      # equal => lost
    d.at[i, "validated_result"] = res
    d.at[i, "result_source"] = "scorecard-partnership"
    was = str(r["result"])
    d.at[i, "corrected"] = (res != was)
    n_val += 1
    if res != was:
        n_corr += 1

d.to_csv("playertoday_combined_all.csv", index=False)
d.to_excel("playertoday_combined_all.xlsx", index=False)

tot_pt = (d["market"] == "1st wkt partnership").sum()
print(f"FoW1 fetched for {len(fow)} matches")
print(f"partnership bets settled from scorecard: {n_val} of {tot_pt}")
print(f"  manual entries corrected: {n_corr}")
print(f"  still unresolved (no FoW1 yet / ambiguous innings): {n_amb}")
# agreement on the settled ones
st = d[d["result_source"] == "scorecard-partnership"]
if len(st):
    agree = (st["validated_result"] == st["result"]).sum()
    print(f"  agreement vs your manual pass/fail: {agree}/{len(st)} ({agree/len(st)*100:.0f}%)")
