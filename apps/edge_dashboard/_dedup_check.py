import re
import pandas as pd

norm = lambda s: re.sub(r"\s+", " ", str(s).strip().lower())
today = pd.read_csv("playertoday_combined.csv")
lat = pd.read_csv("playertoday_combined_all.csv")
lat = lat[lat["sheet"].astype(str).str.startswith("latest:")]

# rebuild the full concat the same way to inspect duplicate GROUPS
all_ = pd.read_csv("playertoday_combined_all.csv")  # already deduped
# reconstruct pre-dedup to study collapses
import openpyxl  # noqa
# Instead, study within playertoday only:
t = today.copy()
t["_k"] = (t["date"].astype(str) + "|" + t["match"].map(norm) + "|" +
           t["player"].map(norm) + "|" + t["market"].map(norm))
grp = t.groupby("_k")
sizes = grp.size()
dupk = sizes[sizes > 1]
print(f"playertoday internal duplicate keys: {len(dupk)}  covering {dupk.sum()} rows "
      f"({dupk.sum()-len(dupk)} would be removed)")

# how many collapsed groups have empty player (partnership) ?
t_dup = t[t["_k"].isin(dupk.index)]
emptyp = t_dup[t_dup["player"].isna() | (t_dup["player"].astype(str).str.strip() == "")]
print(f"  of those dup rows, empty-player (partnership): {len(emptyp)}")

# groups where collapsed rows disagree on RESULT (danger: losing a distinct bet)
def disagree(g):
    return g["result"].nunique() > 1
bad_res = grp.filter(lambda g: len(g) > 1 and g["result"].nunique() > 1)
print(f"  dup rows whose group has CONFLICTING results (won&lost): {len(bad_res)}")
# groups where book differs (maybe distinct exchange lays)
bad_book = grp.filter(lambda g: len(g) > 1 and g["book"].nunique() > 1)
print(f"  dup rows whose group has DIFFERENT books: {len(bad_book)}")
# groups where line differs
bad_line = grp.filter(lambda g: len(g) > 1 and g["line"].nunique() > 1)
print(f"  dup rows whose group has DIFFERENT lines: {len(bad_line)}")

print("\nsample conflicting-result groups:")
if len(bad_res):
    for k, g in bad_res.groupby("_k"):
        print("  KEY:", k[:70])
        print(g[["date", "match", "player", "book", "line", "result", "sheet"]].to_string(index=False))
        break
print("\nsample different-book groups:")
if len(bad_book):
    shown = 0
    for k, g in bad_book.groupby("_k"):
        print(g[["date", "match", "player", "book", "line", "result"]].to_string(index=False))
        shown += 1
        if shown >= 2:
            break
