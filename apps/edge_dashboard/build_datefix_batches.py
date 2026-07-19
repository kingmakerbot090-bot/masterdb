"""Build ordered date-research batches for matches that still lack a verified date.
Brackets are computed PER SHEET (not across the whole log), and matches whose date
is already exactly known from the sheet NAME (playerlatest single-date tabs) are
auto-dated and excluded from online research. Everything else (playerlatest range
tabs, playertoday '9dec25' ladder) is emitted with in-sheet date bounds so the
online lookup is constrained — the user logs matches in chronological order."""
import calendar, glob, json, os, re
import datetime as dt
import pandas as pd

os.makedirs("enrich2", exist_ok=True)
df = pd.read_csv("combined_raw.csv")

_MON = {m.lower(): i for i, m in enumerate(calendar.month_abbr) if m}
_MON.update({calendar.month_name[i].lower(): i for i in range(1, 13)})


def _mk(mo, d):
    try:
        return dt.date(2025, mo, d).isoformat()
    except ValueError:
        return None


def sheet_window(sheet):
    """(start,end) ISO dates for a latest: sheet name, else (None,None)."""
    if not sheet.startswith("latest:"):
        return (None, None)
    n = sheet[7:].strip().lower().replace("week", "").strip()
    m = re.fullmatch(r"(\d{1,2})-(\d{1,2})-(\d{4})", n)
    if m:
        one = _mk(int(m[2]), int(m[1]))
        return (one, one)
    parts = re.split(r"\s*-\s*", n)
    if len(parts) == 2:
        def one(tok):
            g = re.match(r"(\d{1,2})(?:st|nd|rd|th)?\s*([a-z]+)", tok.strip()) or \
                re.match(r"([a-z]+)\s*(\d{1,2})", tok.strip())
            if not g:
                return None
            a, b = g[1], g[2]
            d, mon = (int(a), _MON.get(b[:3])) if a.isdigit() else (int(b), _MON.get(a[:3]))
            return _mk(mon, d) if mon else None
        s, e = one(parts[0]), one(parts[1])
        return (s, e or s)
    return (None, None)


cdate = {}
for f in sorted(glob.glob("enrich/*_out.json")):
    try:
        data = json.load(open(f, encoding="utf-8"))
    except Exception:
        continue
    for m in data:
        if m.get("match") and m.get("date") and str(m["date"])[:4] in ("2025", "2026"):
            cdate[m["match"]] = str(m["date"])[:10]

# first appearance of each match, per sheet, in row order
seq = (df.sort_values(["excel_row"])
         .groupby("match", sort=False)
         .agg(sheet=("sheet", "first"), first_row=("excel_row", "first"),
              guess_date=("date", "first"), src=("src", "first"))
         .reset_index())
seq["verified"] = seq["match"].map(cdate)

# per-sheet in-order prev/next verified bounds + sheet window
auto_dates, rows = {}, []
for sh, g in seq.groupby("sheet"):
    g = g.sort_values("first_row").reset_index(drop=True)
    ws, we = sheet_window(sh)
    # prev/next verified within this sheet
    prev_d, prevs = None, []
    for v in g["verified"]:
        prevs.append(prev_d)
        if pd.notna(v):
            prev_d = v
    nxt_d, nxts = None, []
    for v in reversed(list(g["verified"])):
        nxts.append(nxt_d)
        if pd.notna(v):
            nxt_d = v
    nxts = list(reversed(nxts))
    is_latest = sh.startswith("latest:")
    for i, r in g.iterrows():
        # playertoday '9dec25' matches already dated by their own scorecard: skip.
        if not is_latest and pd.notna(r["verified"]):
            continue
        # Single-date latest tab -> exact date known, auto-date, no research.
        if is_latest and ws and we and ws == we:
            auto_dates[r["match"]] = ws
            continue
        # Otherwise bound by the GUESS date (from the embedded date-ladder, which is
        # reliable) +/- 21 days. Tab-name windows are NOT used as hard bounds: the big
        # '3MAR-10MAR' tab is really a months-long ladder, not a single week, so its
        # name would wrongly cap April/May matches at March 10.
        gd = pd.to_datetime(r["guess_date"], errors="coerce")
        if pd.notna(gd):
            lo = (gd - pd.Timedelta(days=21)).date().isoformat()
            hi = (gd + pd.Timedelta(days=21)).date().isoformat()
            if is_latest:                   # keep 2025-only clamp for playerlatest
                lo = max(lo, "2025-01-01"); hi = min(hi, "2025-12-31")
        else:
            lo, hi = (ws or "2025-01-01"), (we or "2025-12-31")
        rows.append({"match": r["match"], "sheet": sh, "first_row": int(r["first_row"]),
                     "guess_date": r["guess_date"], "must_be_after": lo, "must_be_before": hi})

json.dump(auto_dates, open("enrich2/auto_dates.json", "w", encoding="utf-8"), indent=1)
todo = pd.DataFrame(rows)
print(f"distinct matches: {len(seq)} | already verified: {seq['verified'].notna().sum()} "
      f"| auto-dated from tab name: {len(auto_dates)} | need online dating: {len(todo)}")

# player lines per match (so agents can also grab scores while they're on the card)
lines = (df[df["market"] == "player runs"]
         .groupby("match")["player"].apply(lambda s: sorted(set(x for x in s if isinstance(x, str) and x.strip()))))

B = 30
batches = [todo.iloc[i:i + B] for i in range(0, len(todo), B)]
for bi, b in enumerate(batches):
    out = []
    for _, r in b.iterrows():
        pls = lines.get(r["match"], [])
        out.append({
            "match": r["match"], "sequence_guess_date": r["guess_date"],
            "must_be_after": r["must_be_after"], "must_be_before": r["must_be_before"],
            "source_sheet": r["sheet"], "players": [{"player": p} for p in pls],
        })
    json.dump(out, open(f"enrich2/dbatch_{bi:02d}.json", "w", encoding="utf-8"), indent=1)
print(f"wrote {len(batches)} batches to enrich2/ (dbatch_00..{len(batches)-1:02d})")
