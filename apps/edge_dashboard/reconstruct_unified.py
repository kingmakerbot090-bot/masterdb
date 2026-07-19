"""
reconstruct_unified.py — ONE robust parser for BOTH playertoday.xlsx and
playerlatest.xlsx, fixing the two gaps the sheet-audit found:
  1. RESULT: use the explicit pass/fail TEXT in col F (any case) as the primary
     signal, falling back to green/red cell colour only when the text is blank.
     (The old playertoday parser used colour only and dropped ~700 rows.)
  2. TITLE: a match title may sit in col A OR col B (women's/second-table rows put
     it in col B). Detect either, so bets aren't mis-attributed to the prior match.

Dates:
  - playerlatest: from the sheet NAME (single like '21-1-2025' or range '3MAR-10MAR'),
    refined by any embedded datetime cells.
  - playertoday: from embedded datetime anchors (the ladder), forward-filled.

Output: combined_raw.csv (both files, NO enrichment yet) with a `src` column.
Skips ledger/fragment sheets. Enrichment + dedup + sort happen downstream.
"""
from __future__ import annotations
import calendar
import datetime as dt
import re
import openpyxl
import pandas as pd

SKIP = {"Sheet14", "Sheet15"}
GREEN = {"FF00FF00", "FF6AA84F", "FFB6D7A8", "FF93C47D"}
RED = {"FFFF0000", "FFCC0000", "FF980000", "FFA61C00", "FFB82601", "FF85200C",
       "FF5B0F00", "FFCC4125", "FFDD7E6B", "FFE6B8AF", "FFF4CCCC"}
COLS = ["date", "date_conf", "match", "match_source", "market", "player", "book",
        "line", "stake", "result", "sheet", "excel_row", "date_source", "src"]

_MON = {m.lower(): i for i, m in enumerate(calendar.month_abbr) if m}
_MON.update({calendar.month_name[i].lower(): i for i in range(1, 13)})
_TITLE_RE = re.compile(r"\s+vs?\.?\s+|\svs[A-Z]")
_SUFFIX = re.compile(r"\s*(?:---.*|\d?(?:st|nd|rd|th)?\s*inn(?:ing)?s?\b.*|\(.*?\)\s*adv.*)$", re.I)
_PLAYER_SUFFIX = re.compile(r"\s+(?:runs?|r|total|adv)\s*$", re.I)
_WKT_RE = re.compile(r"(fall of|1st\s*wkt|1st\s*wicket)", re.I)


def _rgb(c):
    f = c.fill
    if f and f.patternType == "solid":
        try:
            r = f.fgColor.rgb
            return r if isinstance(r, str) else None
        except Exception:
            return None
    return None


def _colour_result(row):
    for i in [5, 6, 4, 1, 0, 2, 3]:
        if i < len(row):
            c = _rgb(row[i])
            if c in GREEN:
                return "won"
            if c in RED:
                return "lost"
    return None


def _mk(y, mo, d):
    try:
        return dt.date(y, mo, d)
    except ValueError:
        return None


def sheet_dates(name):
    n = name.strip().lower().replace("week", "").strip()
    m = re.fullmatch(r"(\d{1,2})-(\d{1,2})-(\d{4})", n)
    if m:
        one = _mk(2025, int(m[2]), int(m[1]))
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
            return _mk(2025, mon, d) if mon else None
        s, e = one(parts[0]), one(parts[1])
        if s:
            return (s, e or s)
    return (None, None)


def _clean_anchor_dates(anchors):
    fixed = []
    for r, d in sorted(anchors):
        if d.year not in (2025, 2026):
            d = d.replace(year=2026)
        fixed.append([r, d])
    for i in range(1, len(fixed)):
        if fixed[i][1] < fixed[i - 1][1]:
            fixed[i][1] = fixed[i - 1][1]
    return fixed


def _is_title(s):
    return bool(s) and 5 < len(s) < 70 and bool(_TITLE_RE.search(s)) and not _WKT_RE.search(s)


def parse(ws, name, mode):
    # date anchors
    anchors = []
    for i, row in enumerate(ws.iter_rows(), 1):
        for c in row[:8]:
            if isinstance(c.value, (dt.date, dt.datetime)):
                d = c.value.date() if isinstance(c.value, dt.datetime) else c.value
                anchors.append((i, d))
                break
    anchors = _clean_anchor_dates(anchors)
    start, _ = sheet_dates(name) if mode == "sheetname" else (None, None)

    def date_for(r):
        best = None
        for ar, ad in anchors:
            if ar <= r:
                best = ad
            else:
                break
        if best:
            return best.isoformat(), "anchored"
        if mode == "sheetname" and start:
            return start.isoformat(), "sheet-named"
        if anchors:                       # pre-anchor rows: fall back to first anchor
            return anchors[0][1].isoformat(), "pre-anchor"
        return (None, "undated")

    recs, cur_match, cur_src = [], None, "unknown"
    for i, row in enumerate(ws.iter_rows(), 1):
        v0 = "" if row[0].value is None else str(row[0].value).strip()
        v1 = "" if (len(row) < 2 or row[1].value is None) else str(row[1].value).strip()
        res_txt = str(row[5].value).strip().lower() if len(row) > 5 and row[5].value is not None else ""

        # title in col A or col B
        if _is_title(v0):
            cur_match, cur_src = _SUFFIX.sub("", v0).strip(), "named"
            continue
        if _is_title(v1) and res_txt not in ("pass", "fail"):
            cur_match, cur_src = _SUFFIX.sub("", v1).strip(), "named"
            continue

        # result: text first, colour fallback
        if res_txt == "pass":
            result = "won"
        elif res_txt == "fail":
            result = "lost"
        else:
            result = _colour_result(row)
        if result is None or not v0:
            continue

        is_wkt = bool(_WKT_RE.search(v0))
        market = "1st wkt partnership" if is_wkt else "player runs"
        player = "" if is_wkt else _PLAYER_SUFFIX.sub("", v0).strip()
        book = v1
        line = row[2].value if len(row) > 2 else None
        stake = row[4].value if len(row) > 4 else None
        d, conf = date_for(i)
        recs.append({
            "date": d, "date_conf": conf, "match": cur_match or f"Unknown #{name}",
            "match_source": cur_src, "market": market, "player": player, "book": book,
            "line": pd.to_numeric(line, errors="coerce"),
            "stake": pd.to_numeric(stake, errors="coerce"), "result": result,
            "sheet": (f"latest:{name}" if mode == "sheetname" else name),
            "excel_row": i, "date_source": ("sheet-name" if mode == "sheetname" else "ladder"),
            "src": ("playerlatest" if mode == "sheetname" else "playertoday"),
        })
    return recs


def main():
    recs = []
    for path, mode in [("playertoday.xlsx", "ladder"), ("playerlatest.xlsx", "sheetname")]:
        wb = openpyxl.load_workbook(path, data_only=True)
        n0 = len(recs)
        for sn in wb.sheetnames:
            if sn in SKIP:
                continue
            recs += parse(wb[sn], sn, mode)
        print(f"{path}: {len(recs)-n0} bet rows")
    df = pd.DataFrame(recs, columns=COLS)
    df.to_csv("combined_raw.csv", index=False)
    print(f"\ntotal raw bet rows: {len(df)}")
    print("by src:", df["src"].value_counts().to_dict())
    print("result:", df["result"].value_counts().to_dict())


if __name__ == "__main__":
    main()
