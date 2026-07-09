"""
Layer 1: DATA COLLECTION
Parse Cricsheet YAML match files into one flat table of deliveries.

Each row = one ball: match, innings, over, batter, bowler, runs off bat,
extras, wicket flag. This is the raw material every later layer feeds on.

Usage: python parse_data.py <folder_of_yaml_files> <output_csv>
"""
import sys, glob, os
import yaml
import pandas as pd


def parse_match(path):
    with open(path) as f:
        doc = yaml.safe_load(f)
    info = doc["info"]
    rows = []
    for inn_idx, inn_wrap in enumerate(doc.get("innings", []), start=1):
        # each innings is a dict with a single key like "1st innings"
        (inn_name, inn), = inn_wrap.items()
        batting_team = inn["team"]
        for entry in inn["deliveries"]:
            (ball_key, d), = entry.items()
            over = int(float(ball_key))          # "12.3" -> over 12 (0-indexed)
            extras = d.get("extras", {})
            is_wide_or_nb = ("wides" in extras) or ("noballs" in extras)
            rows.append({
                "match_id": os.path.basename(path).split(".")[0],
                "date": str(info["dates"][0]),
                "venue": info.get("venue", "unknown"),
                "innings": inn_idx,
                "batting_team": batting_team,
                "over": over,                     # 0..19
                "batter": d["batsman"],
                "bowler": d["bowler"],
                "runs_bat": d["runs"]["batsman"],
                "extras": d["runs"]["extras"],
                "illegal": int(is_wide_or_nb),    # wide/no-ball: ball is re-bowled
                "wicket": int("wicket" in d),
            })
    return rows


def main(folder, out_csv):
    files = sorted(glob.glob(os.path.join(folder, "*.yaml")))
    print(f"Parsing {len(files)} match files...")
    all_rows = []
    for i, path in enumerate(files):
        try:
            all_rows.extend(parse_match(path))
        except Exception as e:
            print(f"  skipped {path}: {e}")
        if (i + 1) % 100 == 0:
            print(f"  {i+1}/{len(files)} done")
    df = pd.DataFrame(all_rows)
    # Phase of the innings: powerplay / middle / death
    df["phase"] = pd.cut(df["over"], bins=[-1, 5, 14, 19],
                         labels=["powerplay", "middle", "death"])
    df.to_csv(out_csv, index=False)
    print(f"Wrote {len(df):,} deliveries from {df['match_id'].nunique()} matches -> {out_csv}")


if __name__ == "__main__":
    main(sys.argv[1], sys.argv[2])
