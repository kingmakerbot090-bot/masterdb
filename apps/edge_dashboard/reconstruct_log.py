"""
reconstruct_log.py — combine all sheets of playertoday.xlsx into one clean, dated,
match-labelled table.

Signals used (discovered from the file):
  - Result  = cell FILL colour: green (FF00FF00...) = won, red (FFFF0000...) = lost.
  - Match boundary = column-A cell that is EITHER a named title (contains ' v ')
    OR a whitespace-only string (the user's blank match-divider). A truly-empty
    column-A cell is just a gap between wicket-groups inside the same match.
  - '1st wkt' row = the 1st-wicket PARTNERSHIP bet; the player rows under it are the
    individual opener / 1-down player-runs lays.
  - Dates = the monotonic date ladder embedded in the right-hand columns; each bet
    row inherits the nearest preceding date anchor (forward-fill), typos corrected.

Output: playertoday_combined.xlsx (+ .csv), one row per bet, with a confidence flag.
"""
from __future__ import annotations

import datetime
import openpyxl
import pandas as pd

SRC = "playertoday.xlsx"
OUT = "playertoday_combined"

GREEN = {"FF00FF00", "FF6AA84F", "FFB6D7A8", "FF93C47D"}
RED = {"FFFF0000", "FFCC0000", "FF980000", "FFA61C00", "FFB82601", "FF85200C",
       "FF5B0F00", "FFCC4125", "FFDD7E6B", "FFE6B8AF", "FFF4CCCC"}


def _rgb(cell):
    f = cell.fill
    if f and f.patternType == "solid":
        try:
            r = f.fgColor.rgb
            return r if isinstance(r, str) else None
        except Exception:
            return None
    return None


def _result(row):
    """won/lost from the fill colour of the result cell (col5), else scan the row."""
    order = [5, 6, 4, 1, 0, 2, 3]
    for i in order:
        if i < len(row):
            c = _rgb(row[i])
            if c in GREEN:
                return "won"
            if c in RED:
                return "lost"
    return None


def _clean_anchor_dates(anchors):
    """anchors: list of (row, date). Force plausible year (2025 Dec / 2026 else),
    then enforce monotonic non-decreasing by row (fix stray typos)."""
    fixed = []
    for r, d in sorted(anchors):
        y = d.year
        if y not in (2025, 2026):
            # 2024/2027 typo -> 2026 (log runs Dec-2025..2026)
            d = d.replace(year=2026)
        fixed.append([r, d])
    # enforce monotonic; if a date drops, try month=prev.month, else clamp to prev
    for i in range(1, len(fixed)):
        if fixed[i][1] < fixed[i - 1][1]:
            cand = fixed[i][1]
            try:
                cand2 = cand.replace(month=fixed[i - 1][1].month)
            except ValueError:
                cand2 = fixed[i - 1][1]
            fixed[i][1] = cand2 if cand2 >= fixed[i - 1][1] else fixed[i - 1][1]
    return fixed


import re as _re
_TITLE_RE = _re.compile(r"\s+vs?\.?\s+|\svs[A-Z]")  # ' v ', ' vs ', ' vs.', ' vsTeam'


def _is_title(s):
    # A match title looks like "Team v Team" / "Team vs Team". No hard length cap —
    # some franchise names make titles ~50 chars ("... v Royal Challengers Bengaluru W").
    if not (5 < len(s) < 70):
        return False
    if not _TITLE_RE.search(s):
        return False
    # exclude obvious non-titles: a bet row where col0 is just a player with a stray ' v '
    return s.lower() != "1st wkt"


def parse_sheet(ws, sheet_name):
    # date anchors in this sheet
    anchors = []
    for i, row in enumerate(ws.iter_rows(), 1):
        for c in row:
            if isinstance(c.value, (datetime.date, datetime.datetime)):
                d = c.value.date() if isinstance(c.value, datetime.datetime) else c.value
                anchors.append((i, d))
                break
    anchors = _clean_anchor_dates(anchors)

    def date_for(r):
        best = None
        for ar, ad in anchors:
            if ar <= r:
                best = ad
            else:
                break
        conf = "anchored" if best is not None else "pre-anchor"
        if best is None and anchors:
            best = anchors[0][1]
        return best, conf

    recs = []
    cur_match, cur_src, match_id = None, "unknown", 0
    for i, row in enumerate(ws.iter_rows(), 1):
        v0 = row[0].value
        raw = "" if v0 is None else str(v0)
        s0 = raw.strip()

        # match boundary?
        if _is_title(s0):
            cur_match, cur_src = s0, "named"
            match_id += 1
            continue
        if raw != "" and s0 == "":            # whitespace-only divider = new (unnamed) match
            cur_match, cur_src = None, "unknown"
            match_id += 1
            continue
        if s0 == "":                          # true gap inside a match
            continue

        res = _result(row)
        if res is None:
            continue  # not a settled bet row

        market = "1st wkt partnership" if s0.lower() == "1st wkt" else "player runs"
        player = "" if market == "1st wkt partnership" else s0
        book = str(row[1].value).strip() if len(row) > 1 and row[1].value is not None else ""
        line = row[2].value if len(row) > 2 else None
        stake = row[4].value if len(row) > 4 else None
        d, conf = date_for(i)
        recs.append({
            "date": d, "date_conf": conf,
            "match": cur_match or f"Unknown #{match_id}", "match_source": cur_src,
            "market": market, "player": player, "book": book,
            "line": pd.to_numeric(line, errors="coerce"),
            "stake": pd.to_numeric(stake, errors="coerce"),
            "result": res, "sheet": sheet_name, "excel_row": i,
        })
    return recs


def main():
    wb = openpyxl.load_workbook(SRC, data_only=True)
    all_recs = []
    for sn in wb.sheetnames:
        all_recs += parse_sheet(wb[sn], sn)
    df = pd.DataFrame(all_recs)
    df = df[["date", "date_conf", "match", "match_source", "market", "player",
             "book", "line", "stake", "result", "sheet", "excel_row"]]

    df.to_excel(f"{OUT}.xlsx", index=False)
    df.to_csv(f"{OUT}.csv", index=False)

    # ── coverage report ──
    print(f"TOTAL bets combined: {len(df)}")
    _dts = df["date"].dropna()
    print(f"date range: {_dts.min()} -> {_dts.max()}  ({df['date'].isna().sum()} undated)")
    print("date confidence:", df["date_conf"].value_counts().to_dict())
    print("match label source:", df["match_source"].value_counts().to_dict())
    named = df[df.match_source == "named"]["match"].nunique()
    unk = df[df.match_source == "unknown"]["match"].nunique()
    print(f"distinct matches: {named} named, {unk} unnamed(divider)")
    print("market split:", df["market"].value_counts().to_dict())
    print("result:", df["result"].value_counts().to_dict(),
          f"({(df.result=='won').mean()*100:.1f}% won)")
    print(f"\nwrote {OUT}.xlsx and {OUT}.csv")
    print("\n--- sample (first 15) ---")
    with pd.option_context("display.max_columns", None, "display.width", 200):
        print(df.head(15).to_string())


if __name__ == "__main__":
    main()
