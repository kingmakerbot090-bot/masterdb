"""Collect the still-undated matches (batch 06 killed mid-run + batch 07's
not-found Hundred games) into one small residual batch for a final agent."""
import json

def load(p):
    return json.load(open(p, encoding="utf-8"))

out = []

# batch 06: input matches missing from the (partial) output
in06 = load("enrich2/dbatch_06.json")
done06 = {m["match"] for m in load("enrich2/dbatch_06_out.json")}
for m in in06:
    if m["match"] not in done06:
        out.append(m)

# batch 07: output matches that never got a venue (fell back to guess / not-found)
in07 = {m["match"]: m for m in load("enrich2/dbatch_07.json")}
for m in load("enrich2/dbatch_07_out.json"):
    if not m.get("venue"):
        src = in07.get(m["match"])
        if src:
            out.append(src)

json.dump(out, open("enrich2/residual.json", "w", encoding="utf-8"), indent=1)
print(f"residual batch: {len(out)} matches")
for m in out:
    print(" ", m["match"][:50], "| guess", m.get("sequence_guess_date"))
