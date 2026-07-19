"""Re-read both workbooks to recover the TEAM token on each 1st-wkt partnership
row (stripped during parsing), keyed by (sheet, excel_row) so it joins back to the
master. Reports how many partnership bets carry an identifiable team."""
import re
import openpyxl
import pandas as pd

WKT = re.compile(r"(fall of\s*(the)?\s*1st\s*wkt|fall of\s*1st|1st\s*wkt|1st\s*wicket)", re.I)
SKIP = {"Sheet14", "Sheet15"}


def team_token(label):
    """Strip the wicket phrase + trailing junk to leave the team token, if any."""
    s = WKT.sub("", label)
    s = re.sub(r"\(.*?\)", "", s)                 # drop (WF vs AA) etc.
    s = re.sub(r"\b(adv|run|runs)\b", "", s, flags=re.I)
    s = re.sub(r"[^A-Za-z ]", " ", s).strip()
    return s if 0 < len(s) <= 20 else ""


rows = []
for path, latest in [("playertoday.xlsx", False), ("playerlatest.xlsx", True)]:
    wb = openpyxl.load_workbook(path, data_only=True)
    for sn in wb.sheetnames:
        if sn in SKIP:
            continue
        label_sheet = f"latest:{sn}" if latest else sn
        for i, row in enumerate(wb[sn].iter_rows(), 1):
            v0 = row[0].value
            if v0 is None:
                continue
            s0 = str(v0).strip()
            if WKT.search(s0):
                rows.append({"sheet": label_sheet, "excel_row": i,
                             "raw_label": s0, "team_token": team_token(s0)})

t = pd.DataFrame(rows)
t.to_csv("partnership_teams.csv", index=False)

# join to master partnership rows
d = pd.read_csv("playertoday_combined_all.csv")
pt = d[d["market"] == "1st wkt partnership"].merge(t, on=["sheet", "excel_row"], how="left")
print(f"partnership rows in master: {(d['market']=='1st wkt partnership').sum()}")
print(f"  joined to a raw wicket label: {pt['raw_label'].notna().sum()}")
print(f"  with a non-empty team token: {(pt['team_token'].fillna('')!='').sum()}")
print(f"  distinct matches with partnership bets: {pt['match'].nunique()}")
print("  sample team tokens:", pt.loc[pt['team_token'].fillna('')!='', 'team_token'].value_counts().head(12).to_dict())
