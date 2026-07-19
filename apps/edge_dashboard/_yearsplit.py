import pandas as pd
df = pd.read_csv("playertoday_combined_all.csv")
df["src"] = df["sheet"].astype(str).str.startswith("latest:").map({True: "playerlatest", False: "playertoday"})
df["ym"] = pd.to_datetime(df["date"], errors="coerce").dt.to_period("M").astype(str)
for src in ["playerlatest", "playertoday"]:
    d = df[df.src == src]
    yr = pd.to_datetime(d["date"], errors="coerce").dt.year.value_counts().sort_index()
    print(f"\n{src}: {len(d)} rows | date {d['date'].min()} -> {d['date'].max()}")
    print("  by year:", {int(k): int(v) for k, v in yr.items()})
    print("  by month:", d["ym"].value_counts().sort_index().to_dict())
