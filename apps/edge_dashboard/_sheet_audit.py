"""Audit every sheet of every .xlsx in the folder: raw size, non-empty rows,
detected match titles, settled bet rows (pass/fail or colour), and how many rows
we actually extracted into the combined output. Flags any sheet we dropped."""
import glob, os, re, datetime
import openpyxl
import pandas as pd

_TITLE = re.compile(r"\s+vs?\.?\s+|\svs[A-Z]")
GREEN = {"FF00FF00","FF6AA84F","FFB6D7A8","FF93C47D"}
RED = {"FFFF0000","FFCC0000","FF980000","FFA61C00","FFB82601","FF85200C",
       "FF5B0F00","FFCC4125","FFDD7E6B","FFE6B8AF","FFF4CCCC"}

def rgb(c):
    f=c.fill
    if f and f.patternType=="solid":
        try:
            r=f.fgColor.rgb; return r if isinstance(r,str) else None
        except Exception: return None
    return None

# what we already parsed, by sheet label
comb = pd.read_csv("playertoday_combined_all.csv")
parsed = comb["sheet"].astype(str).value_counts().to_dict()

for path in sorted(glob.glob("*.xlsx")):
    if "combined" in path:  # our own outputs
        continue
    try:
        wb = openpyxl.load_workbook(path, data_only=True)
    except Exception as e:
        print(f"!! cannot open {path}: {e}"); continue
    print(f"\n########## {path}  ({len(wb.sheetnames)} sheets) ##########")
    for sn in wb.sheetnames:
        ws = wb[sn]
        titles=passfail=coloured=nonempty=0
        for row in ws.iter_rows():
            vals=[c.value for c in row]
            if any(v not in (None,"") and str(v).strip()!="" for v in vals):
                nonempty+=1
            a=vals[0]
            if a and _TITLE.search(str(a)) and 5<len(str(a).strip())<70:
                titles+=1
            f=str(vals[5]).strip().lower() if len(vals)>5 and vals[5] is not None else ""
            if f in ("pass","fail"):
                passfail+=1
            if any(rgb(c) in GREEN or rgb(c) in RED for c in row[:7]):
                coloured+=1
        # how many rows did WE pull from this sheet?
        got = parsed.get(f"latest:{sn}",0) + parsed.get(sn,0)
        flag = ""
        signal = max(passfail, coloured)
        if signal>0 and got==0:
            flag=" <<< DROPPED: has bet rows but 0 extracted!"
        elif signal==0 and titles==0:
            flag=" (no bet signal — ledger/notes/empty)"
        print(f"  {sn:22} raw {ws.max_row:>6}x{ws.max_column:<3} | nonempty {nonempty:>5} | "
              f"titles {titles:>3} | pass/fail {passfail:>4} | coloured {coloured:>4} | extracted {got:>4}{flag}")
