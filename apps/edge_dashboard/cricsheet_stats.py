"""
cricsheet_stats.py — real fair lines + batter-vs-bowler H2H from Cricsheet.

Windows:
  • Fair line PREFERS the last ~16 innings within 6 months (form decays). If a
    player has <8 innings there, it falls back to up to 12 months and flags it.
  • The cache is built over 12 months so that fallback data exists.
  • Matchup H2H uses the full 12-month cache (more balls; style is less form-volatile).

Also tracks balls-faced/innings → batting phase (opener / anchor / finisher), which
drives a variance/confidence read.

Cache (cricsheet_stats.json):
  innings[player] = [[date, score, balls], ...]
  matchup["bat|bowl"] = [balls, runs, dismissals]
"""
from __future__ import annotations

import json
import glob
import statistics
from datetime import date, timedelta
from pathlib import Path

HERE  = Path(__file__).parent
DATA  = HERE / "cricsheet"
CACHE = HERE / "cricsheet_stats.json"

TODAY        = date.today().isoformat()
BUILD_DAYS   = 1095           # keep up to 36 months (3 years) in the cache to support historical ODI data
PREFER_DAYS  = 183           # but fair line prefers the last 6 months
RECENT_N     = 16
LEAGUES = ["mlc", "sat", "ilt", "ipl", "t20s", "cpl", "odis"]

_build_cut  = (date.fromisoformat(TODAY) - timedelta(days=BUILD_DAYS)).isoformat()
_prefer_cut = (date.fromisoformat(TODAY) - timedelta(days=PREFER_DAYS)).isoformat()

NAME_MAP = {
    "kock": ["de kock"], "pooran": ["pooran"], "monank": ["md patel"],
    "plessis": ["du plessis"], "ferreira": ["ferreira"],
    "maharaj": ["maharaj"], "hosein": ["hosein"], "burger": ["burger"],
    "viljoen": ["viljoen"], "milne": ["milne"],
    "boult": ["boult"], "bosch": ["bosch"], "shepherd": ["shepherd"],
    "auguste": ["auguste"], "campbell": ["campbell"], "carty": ["carty"],
    "rutherford": ["rutherford"], "hope": ["hope"], "young": ["young"],
    "nicholls": ["nicholls"], "latham": ["latham"], "mitchell": ["mitchell"],
    "chapman": ["chapman"], "duffy": ["duffy"], "smith": ["smith"],
    
    # India
    "rohit": ["rg sharma", "rohit sharma"],
    "gill": ["shubman gill", "s gill"],
    "kohli": ["v kohli"],
    "iyer": ["ss iyer"],
    "rahul": ["kl rahul"],
    "pandya": ["hh pandya"],
    "jadeja": ["ra jadeja"],
    "axar": ["ar patel"],
    
    # England
    "salt": ["pd salt"],
    "jacks": ["wg jacks"],
    "root": ["je root"],
    "brook": ["hc brook"],
    "duckett": ["bm duckett"],
    "livingstone": ["ls livingstone"],
    "curran": ["sm curran"],
    "buttler": ["jc buttler"],
    "bethell": ["jg bethell", "jacob bethell"],
}


_BOWLER_TYPES = {
    # England
    "archer": "pace", "tongue": "pace", "curran": "LA pace", "rashid": "spin", "topley": "LA pace", "atkinson": "pace", "wood": "pace", "woakes": "pace", "ali": "spin", "root": "spin", "jacks": "spin", "dawson": "LA spin", "ahmed": "spin", "carse": "pace", "potts": "pace",
    # India
    "bumrah": "pace", "siraj": "pace", "arshdeep": "LA pace", "kuldeep": "LA spin", "axar": "LA spin", "shami": "pace", "hardik": "pace", "jadeja": "LA spin", "ashwin": "spin", "chahal": "spin", "sundar": "spin", "prasidh": "pace", "bishnoi": "spin", "mukesh": "pace", "mavi": "pace", "umran": "pace", "krishna": "pace",
    # West Indies
    "joseph": "pace", "shepherd": "pace", "motie": "LA spin", "russell": "pace", "holder": "pace", "cottoy": "spin", "forde": "pace", "sinclair": "spin",
    # New Zealand
    "boult": "LA pace", "southee": "pace", "henry": "pace", "santner": "LA spin", "sodhi": "spin", "ferguson": "pace", "ravindra": "LA spin", "bracewell": "spin", "sears": "pace", "duffy": "pace", "milne": "pace", "shipley": "pace",
}


def _canon(name: str) -> str | None:
    n = (name or "").lower()
    for key, subs in NAME_MAP.items():
        if any(s in n for s in subs):
            return key
    return None


def build_cache() -> dict:
    innings: dict[str, list] = {}
    matchup: dict[str, list[int]] = {}
    venues: dict[str, list] = {}        # "venue::city" -> [[date, total]]
    leagues_tot: dict[str, list] = {}   # league code -> [[date, total]] (env par fallback)

    files = [(lg, f) for lg in LEAGUES for f in glob.glob(str(DATA / lg / "*.json"))]

    used = 0
    for lg, f in files:
        try:
            d = json.load(open(f, encoding="utf-8"))
        except Exception:
            continue
        info = d.get("info", {})
        mdate = max(info.get("dates", []) or ["2000-01-01"])
        if mdate < _build_cut:
            continue
        used += 1
        # 1st-innings total at this ground (pitch behaviour signal)
        if d.get("innings"):
            first = d["innings"][0]
            balls = sum(len(ov.get("deliveries", [])) for ov in first.get("overs", []))
            if balls >= 100:               # ignore rain-shortened innings
                tot = sum(dl.get("runs", {}).get("total", 0)
                          for ov in first.get("overs", []) for dl in ov.get("deliveries", []))
                mtype = info.get("match_type", "T20").lower()
                vk = f"{info.get('venue','')}::{info.get('city','')}"
                vk_fmt = f"{vk}::{mtype}".lower()
                venues.setdefault(vk_fmt, []).append([mdate, tot])
                leagues_tot.setdefault(lg, []).append([mdate, tot])
        for inn_idx, inn in enumerate(d.get("innings", [])):
            innings_no = inn_idx + 1
            runs_by_bat: dict[str, int] = {}
            balls_by_bat: dict[str, int] = {}
            batters_seen = []
            
            for ov in inn.get("overs", []):
                for dl in ov.get("deliveries", []):
                    cb = _canon(dl.get("batter", ""))
                    cw = _canon(dl.get("bowler", ""))
                    rb = dl.get("runs", {}).get("batter", 0)
                    is_wide = "wides" in dl.get("extras", {})
                    if cb:
                        if cb not in batters_seen:
                            batters_seen.append(cb)
                        runs_by_bat[cb] = runs_by_bat.get(cb, 0) + rb
                        if not is_wide:
                            balls_by_bat[cb] = balls_by_bat.get(cb, 0) + 1
                    if cb and cw:
                        m = matchup.setdefault(f"{cb}|{cw}", [0, 0, 0])
                        if not is_wide:
                            m[0] += 1
                        m[1] += rb
                        for w in dl.get("wickets", []):
                            if w.get("player_out", "") == dl.get("batter", ""):
                                m[2] += 1
                                
                        # Accumulate bowler type fallback
                        btype = _BOWLER_TYPES.get(cw)
                        if btype:
                            mt = matchup.setdefault(f"{cb}|type:{btype}", [0, 0, 0])
                            if not is_wide:
                                mt[0] += 1
                            mt[1] += rb
                            for w in dl.get("wickets", []):
                                if w.get("player_out", "") == dl.get("batter", ""):
                                    mt[2] += 1
            for cb, sc in runs_by_bat.items():
                pos = batters_seen.index(cb) + 1 if cb in batters_seen else 3
                innings.setdefault(cb, []).append([mdate, sc, balls_by_bat.get(cb, 0), pos, innings_no])

    cache = {"innings": innings, "matchup": matchup, "venues": venues,
             "leagues_tot": leagues_tot,
             "meta": {"matches_in_window": used, "build_cutoff": _build_cut,
                      "prefer_cutoff": _prefer_cut, "today": TODAY,
                      "built_at": date.today().isoformat(),
                      "leagues": LEAGUES}}
    CACHE.write_text(json.dumps(cache), encoding="utf-8")
    return cache


def load() -> dict | None:
    if not CACHE.exists():
        return None
    try:
        return json.loads(CACHE.read_text(encoding="utf-8"))
    except Exception:
        return None


def cache_age_days(stats: dict) -> int | None:
    try:
        built = stats.get("meta", {}).get("built_at")
        return (date.fromisoformat(TODAY) - date.fromisoformat(built)).days
    except Exception:
        return None


def fair_line(stats: dict, player: str):
    """Returns dict(median, n, span, balls_avg) or None.

    span = '6mo' (preferred) or '12mo' (fallback when <8 innings in 6 months).
    """
    rows = sorted((stats or {}).get("innings", {}).get(player, []),
                  key=lambda r: r[0], reverse=True)
    if not rows:
        return None
    recent6 = [r for r in rows if r[0] >= _prefer_cut][:RECENT_N]
    if len(recent6) >= 8:
        use, span = recent6, "6mo"
    else:
        use, span = rows[:RECENT_N], "12mo"
    scores = [r[1] for r in use]
    balls = [r[2] for r in use if r[2]]
    if len(scores) < 5:
        return None
    return {"median": round(statistics.median(scores), 1), "n": len(scores),
            "span": span, "balls_avg": round(statistics.mean(balls), 1) if balls else None}


def dist(stats: dict, player: str):
    """Both runs AND balls distributions (median + CV) for a batter, plus
    extended machine learning model features.
    """
    rows = sorted((stats or {}).get("innings", {}).get(player, []),
                  key=lambda r: r[0], reverse=True)
    if not rows:
        return None
    recent6 = [r for r in rows if r[0] >= _prefer_cut][:RECENT_N]
    use, span = (recent6, "6mo") if len(recent6) >= 8 else (rows[:RECENT_N], "12mo")
    runs  = [r[1] for r in use]
    balls = [r[2] for r in use if r[2]]
    if len(runs) < 5:
        return None

    # Extract positions and innings splits
    pos = [r[3] for r in use if len(r) > 3 and r[3] is not None]
    pos_med = float(statistics.median(pos)) if pos else 3.0
    
    inns_nos = [r[4] for r in use if len(r) > 4 and r[4] is not None]
    
    prior_1st = [r[1] for r in use if len(r) > 4 and r[4] == 1]
    prior_chase = [r[1] for r in use if len(r) > 4 and r[4] == 2]
    
    runs_med_1st = float(statistics.median(prior_1st)) if prior_1st else float(statistics.median(runs))
    runs_med_chase = float(statistics.median(prior_chase)) if prior_chase else float(statistics.median(runs))
    runs_diff_chase = runs_med_chase - runs_med_1st
    
    runs_std = float(statistics.pstdev(runs)) if len(runs) > 1 else 0.0
    runs_mean = float(statistics.mean(runs))
    
    srs = [r[1] * 100 / r[2] for r in use if r[2] and r[2] > 0]
    sr_mean = float(statistics.mean(srs)) if srs else 130.0
    balls_mean = float(statistics.mean([r[2] for r in use if r[2]])) if any(r[2] for r in use) else 15.0
    
    duck_rate = float(sum(1 for r in use if r[1] == 0) / len(runs))
    
    form5 = [r[1] for r in rows[:5]]
    form5_mean = float(statistics.mean(form5)) if form5 else runs_mean

    def _stat(xs):
        if not xs:
            return None
        med = statistics.median(xs)
        cv = statistics.pstdev(xs) / (med or 1) if len(xs) > 1 else 0.0
        return {"median": round(med, 1), "cv": round(cv, 2), "n": len(xs)}

    return {
        "runs": _stat(runs), 
        "balls": _stat(balls), 
        "span": span,
        "balls_avg": round(statistics.mean(balls), 1) if balls else None,
        # ML model fields:
        "runs_std": runs_std,
        "runs_mean": runs_mean,
        "sr_mean": sr_mean,
        "balls_mean": balls_mean,
        "pos_med": pos_med,
        "duck_rate": duck_rate,
        "form5_mean": form5_mean,
        "runs_med_1st": runs_med_1st,
        "runs_med_chase": runs_med_chase,
        "runs_diff_chase": runs_diff_chase,
        "n_prior": len(rows),
    }


def phase(balls_avg):
    if balls_avg is None:
        return "?"
    if balls_avg >= 24:
        return "opener/long"
    if balls_avg >= 16:
        return "anchor"
    return "finisher (high variance)"


def recent_scores(stats: dict, player: str, n: int = 8):
    rows = sorted((stats or {}).get("innings", {}).get(player, []),
                  key=lambda r: r[0], reverse=True)[:n]
    return [r[1] for r in rows]


def venue_par(stats: dict, venue_name: str, league: str | None = None):
    """Ground par from Cricsheet, tiered so brand-new grounds still get a number:

      1. exact venue/city history (≥2 games) — most specific, best.
      2. else the league's scoring ENVIRONMENT (e.g. all MLC grounds) — a new
         drop-in pitch borrows from peers (≥6 games).
      3. else None.

    Returns dict(par, n, recent, src). Grounds have multiple strips, so recent[]
    is exposed to show the spread, not just the median.
    """
    toks = [t for t in (venue_name or "").lower().replace(",", " ").split() if len(t) >= 4]
    rows = []
    fmt_suffix = "::odi" if league == "odis" else "::t20"
    for vk, lst in (stats or {}).get("venues", {}).items():
        if toks and any(t in vk for t in toks) and vk.endswith(fmt_suffix):
            rows += lst
    if len(rows) >= 2:
        rows.sort(key=lambda r: r[0], reverse=True)
        recent = rows[:10]
        totals = [t for _, t in recent]
        return {"par": round(statistics.median(totals)), "n": len(totals),
                "recent": totals, "src": "this ground"}

    if league:
        lr = sorted((stats or {}).get("leagues_tot", {}).get(league, []),
                    key=lambda r: r[0], reverse=True)[:30]
        if len(lr) >= 6:
            totals = [t for _, t in lr]
            return {"par": round(statistics.median(totals)), "n": len(totals),
                    "recent": totals[:10], "src": f"{league.upper()} grounds (new venue)"}
    return None


def matchup(stats: dict, bat: str, bowl: str, bowl_type: str | None = None):
    # Try individual head-to-head first
    v = (stats or {}).get("matchup", {}).get(f"{bat}|{bowl}")
    if v and v[0] >= 10:
        balls, runs, outs = v
        return {"balls": balls, "runs": runs, "outs": outs,
                "sr": round(runs / balls * 100, 1),
                "avg": round(runs / outs, 1) if outs else None,
                "src": "H2H"}
    
    # Fallback to bowler-type matchup if provided and has sufficient samples
    if bowl_type:
        vt = (stats or {}).get("matchup", {}).get(f"{bat}|type:{bowl_type}")
        if vt and vt[0] >= 5:
            balls, runs, outs = vt
            return {"balls": balls, "runs": runs, "outs": outs,
                    "sr": round(runs / balls * 100, 1),
                    "avg": round(runs / outs, 1) if outs else None,
                    "src": f"type:{bowl_type}"}
            
    if not v or v[0] < 6:
        return None
    balls, runs, outs = v
    return {"balls": balls, "runs": runs, "outs": outs,
            "sr": round(runs / balls * 100, 1),
            "avg": round(runs / outs, 1) if outs else None,
            "src": "thin H2H"}


if __name__ == "__main__":
    c = build_cache()
    print("built:", c["meta"])
    for k in sorted(c["innings"]):
        fl = fair_line(c, k)
        if fl:
            print(f"  {k:9} median={fl['median']} n={fl['n']} span={fl['span']} "
                  f"balls~{fl['balls_avg']} ({phase(fl['balls_avg'])})")
