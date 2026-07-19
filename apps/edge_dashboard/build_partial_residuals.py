"""For the partial FoW1 batches (04,05,06), write a residual input with only the
matches still missing, so we don't re-fetch the ones already done."""
import json

for i in (4, 5, 6):
    inp = json.load(open(f"enrich4/pbatch_{i:02d}.json", encoding="utf-8"))
    try:
        done = {m["match"] for m in json.load(open(f"enrich4/pbatch_{i:02d}_out.json", encoding="utf-8"))}
    except Exception:
        done = set()
    rem = [m for m in inp if m["match"] not in done]
    json.dump(rem, open(f"enrich4/pbatch_{i:02d}r.json", "w", encoding="utf-8"), indent=1)
    print(f"pbatch_{i:02d}r: {len(rem)} remaining matches")
