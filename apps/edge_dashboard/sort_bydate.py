"""Write a chronologically-sorted copy of the combined log.
Sort key: date, then match, then original excel_row (keeps each match's rows
in their original partnership->players order). Undated rows sink to the bottom."""
import pandas as pd

d = pd.read_csv("playertoday_combined.csv")
d["_dt"] = pd.to_datetime(d["date"], errors="coerce")
d = d.sort_values(["_dt", "match", "sheet", "excel_row"],
                  na_position="last").drop(columns="_dt").reset_index(drop=True)
d.to_excel("playertoday_combined_bydate.xlsx", index=False)
d.to_csv("playertoday_combined_bydate.csv", index=False)
print(f"rows: {len(d)}")
print(f"date range: {d['date'].dropna().min()} -> {d['date'].dropna().max()}")
print(f"undated rows (sunk to bottom): {d['date'].isna().sum()}")
print("wrote playertoday_combined_bydate.xlsx / .csv")
