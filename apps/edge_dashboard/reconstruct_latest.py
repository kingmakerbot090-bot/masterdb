"""
reconstruct_latest.py — parse playerlatest.xlsx into the same clean bet table
schema as playertoday_combined, then MERGE the two, dedupe, and sort by date.

playerlatest is cleaner than playertoday:
  - RESULT is explicit text in col F: pass/fail (any case) -> won/lost. No colours.
  - DATES come from the sheet NAME (single like '21-1-2025' or range like '3MAR-10MAR'),
    with embedded datetime cells used as finer anchors inside range sheets.
Skipped sheets: Sheet14 (money ledger), Sheet15 (fragment) — not bet logs.

Output: playertoday_combined_all.xlsx / .csv  (both logs, deduped, date-sorted).
The original playertoday_combined.* files are left untouched.
"""
from __future__ import annotations
import calendar
import datetime as dt
import re
import openpyxl
import pandas as pd

SRC = "playerlatest.xlsx"
COMBINED = "playertoday_combined.csv"          # already parsed + enriched
OUT = "playertoday_combined_all"

SKIP_SHEETS = {"Sheet14", "Sheet15"}
COLS = ["date", "date_conf", "match", "match_source", "market", "player", "book",
        "line", "stake", "result", "sheet", "excel_row", "date_source",
        "verify_conf", "venue", "actual_runs", "out", "lay_computed", "result_check"]

_MON = {m.lower(): i for i, m in enumerate(calendar.month_abbr) if m}
_MON.update({calendar.month_name[i].lower(): i for i in range(1, 13)})


def _mk(y, mo, d):
    try:
        return dt.date(y, mo, d)
    except ValueError:
        return None


def sheet_dates(name):
    """Return (start, end) dates for a sheet name, year forced to 2025."""
    n = name.strip().lower().replace("week", "").strip()
    # explicit d-m-y  e.g. 21-1-2025 (2023 is a known typo -> 2025)
    m = re.fullmatch(r"(\d{1,2})-(\d{1,2})-(\d{4})", n)
    if m:
        d, mo, _y = int(m[1]), int(m[2]), int(m[3])
        one = _mk(2025, mo, d)
        return (one, one) if one else (None, None)
    # range  e.g. 3mar-10mar / 10feb-16feb / 27jan-1stfeb
    parts = re.split(r"\s*-\s*", n)
    if len(parts) == 2:
        def one(tok):
            g = re.match(r"(\d{1,2})(?:st|nd|rd|th)?\s*([a-z]+)", tok.strip()) or \
                re.match(r"([a-z]+)\s*(\d{1,2})", tok.strip())
            if not g:
                return None
            a, b = g[1], g[2]
            if a.isdigit():
                d, mon = int(a), _MON.get(b[:3])
            else:
                d, mon = int(b), _MON.get(a[:3])
            return _mk(2025, mon, d) if mon else None
        s, e = one(parts[0]), one(parts[1])
        if s and not e:
            e = s
        if s:
            return (s, e or s)
    return (None, None)


_TITLE_RE = re.compile(r"\s+vs?\.?\s+|\svs[A-Z]")
_SUFFIX = re.compile(r"\s*(?:---.*|\d?(?:st|nd|rd|th)?\s*inn(?:ing)?s?.*|\(.*?\)\s*adv.*)$", re.I)
_PLAYER_SUFFIX = re.compile(r"\s+(?:runs?|r|total|adv)\s*$", re.I)
_WKT_RE = re.compile(r"(fall of|1st\s*wkt|1st\s*wicket|fall of 1st)", re.I)


def _is_title(s):
    return 5 < len(s) < 70 and bool(_TITLE_RE.search(s)) and not _WKT_RE.search(s)


def _clean_title(s):
    return _SUFFIX.sub("", s).strip()


def parse_sheet(ws, name):
    start, end = sheet_dates(name)
    # embedded datetime anchors (row -> date) for finer dating in range sheets
    anchors = []
    for i, row in enumerate(ws.iter_rows(), 1):
        for c in row[:6]:
            if isinstance(c.value, (dt.date, dt.datetime)):
                d = c.value.date() if isinstance(c.value, dt.datetime) else c.value
                if d.year == 2025:
                    anchors.append((i, d))
                break

    def date_for(r):
        best = None
        for ar, ad in anchors:
            if ar <= r:
                best = ad
            else:
                break
        if best:
            return best, "anchored"
        return (start, "sheet-named") if start else (None, "undated")

    recs, cur_match, cur_src = [], None, "unknown"
    for i, row in enumerate(ws.iter_rows(), 1):
        v0 = row[0].value
        s0 = "" if v0 is None else str(v0).strip()
        # result text in col F (index 5)
        res_raw = row[5].value if len(row) > 5 and row[5].value is not None else ""
        res_txt = str(res_raw).strip().lower()

        if _is_title(s0):
            cur_match, cur_src = _clean_title(s0), "named"
            continue
        if res_txt not in ("pass", "fail"):
            continue  # spacer / note / running-total row, not a settled bet
        if not s0:
            continue

        is_wkt = bool(_WKT_RE.search(s0))
        market = "1st wkt partnership" if is_wkt else "player runs"
        player = "" if is_wkt else _PLAYER_SUFFIX.sub("", s0).strip()
        book = str(row[1].value).strip() if len(row) > 1 and row[1].value is not None else ""
        line = row[2].value if len(row) > 2 else None
        stake = row[4].value if len(row) > 4 else None
        d, conf = date_for(i)
        recs.append({
            "date": d.isoformat() if d else None, "date_conf": conf,
            "match": cur_match or f"Unknown(latest) #{name}", "match_source": cur_src,
            "market": market, "player": player, "book": book,
            "line": pd.to_numeric(line, errors="coerce"),
            "stake": pd.to_numeric(stake, errors="coerce"),
            "result": "won" if res_txt == "pass" else "lost",
            "sheet": f"latest:{name}", "excel_row": i, "date_source": "sheet-name",
            "verify_conf": "", "venue": pd.NA, "actual_runs": pd.NA, "out": pd.NA,
            "lay_computed": pd.NA, "result_check": pd.NA,
        })
    return recs


def norm(s):
    return re.sub(r"\s+", " ", str(s).strip().lower())


def main():
    wb = openpyxl.load_workbook(SRC, data_only=True)
    recs = []
    for sn in wb.sheetnames:
        if sn in SKIP_SHEETS:
            continue
        recs += parse_sheet(wb[sn], sn)
    latest = pd.DataFrame(recs, columns=COLS)
    print(f"playerlatest parsed: {len(latest)} bet rows from "
          f"{len([s for s in wb.sheetnames if s not in SKIP_SHEETS])} sheets")

    today = pd.read_csv(COMBINED)
    for c in COLS:
        if c not in today.columns:
            today[c] = pd.NA
    today = today[COLS]
    print(f"playertoday_combined: {len(today)} rows")

    allrows = pd.concat([today, latest], ignore_index=True)

    # dedupe: a TRUE duplicate = the SAME bet = same date + match + player + market
    # + book + line. (Player alone is not enough: partnership rows have an empty
    # player, and the same player can be laid on two books/lines the same day —
    # those are distinct bets and must be kept.)
    allrows["_k"] = (allrows["date"].astype(str) + "|" + allrows["match"].map(norm)
                     + "|" + allrows["player"].map(norm) + "|" + allrows["market"].map(norm)
                     + "|" + allrows["book"].map(norm) + "|" + allrows["line"].astype(str))
    before = len(allrows)
    # keep the row with the most info (enriched actual_runs first), else first seen
    allrows["_has"] = allrows["actual_runs"].notna().astype(int)
    allrows = (allrows.sort_values(["_has"], ascending=False)
               .drop_duplicates("_k", keep="first"))
    removed = before - len(allrows)

    allrows["_dt"] = pd.to_datetime(allrows["date"], errors="coerce")
    allrows = (allrows.sort_values(["_dt", "match", "market", "player"], na_position="last")
               .drop(columns=["_k", "_has", "_dt"]).reset_index(drop=True))

    allrows.to_excel(f"{OUT}.xlsx", index=False)
    allrows.to_csv(f"{OUT}.csv", index=False)

    print(f"\ncombined + deduped: {len(allrows)} rows  (removed {removed} duplicates)")
    _d = allrows["date"].dropna()
    print(f"date range: {_d.min()} -> {_d.max()}  ({allrows['date'].isna().sum()} undated)")
    print("result:", allrows["result"].value_counts().to_dict())
    print(f"distinct matches: {allrows['match'].nunique()}")
    print(f"rows from playerlatest: {(allrows['sheet'].astype(str).str.startswith('latest:')).sum()}")
    print(f"wrote {OUT}.xlsx / .csv")


if __name__ == "__main__":
    main()
