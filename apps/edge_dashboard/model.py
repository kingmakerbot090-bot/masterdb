"""
model.py — prediction = real fair line (Cricsheet) × matchup tilt vs the live exchange line.

Pipeline per key batter:
  1. fair line  = median of their last ~16 innings (6 months), from Cricsheet.
  2. matchup    = real H2H vs the opposition's listed bowlers (SR + dismissal rate)
                  → a small multiplier, with the raw numbers shown.
  3. refined    = fair × matchup tilt.
  4. verdict    = compare refined to the LIVE exchange line → BACK / LAY / HOLD,
                  with confidence driven by the innings sample size.

Confidence is honest: a 5-innings fair line or thin H2H is flagged LOW.
"""
from __future__ import annotations

import joblib
from pathlib import Path
import pandas as pd
import re
import math
import cricsheet_stats as cs
import research

try:
    from cricketlib.paths import PROCESSED
    MODEL_PATH = PROCESSED / "player_xgb_model.joblib"
except Exception:
    MODEL_PATH = Path(__file__).resolve().parent.parent.parent / "data" / "processed" / "player_xgb_model.joblib"

_model = None
def _load_model():
    global _model
    if _model is None:
        if MODEL_PATH.exists():
            try:
                _model = joblib.load(MODEL_PATH)
            except Exception as e:
                print(f"[model] Error loading ML model: {e}")
                _model = None
    return _model

def _ml_verdict(p_under):
    tau = 0.58
    diff = round((p_under - 0.5) * 100, 1)
    if p_under >= tau:
        return "LAY under", diff
    if p_under <= (1.0 - tau):
        return "BACK over", diff
    return "HOLD", diff



def _opp_attack(intel, team):
    for t, bowlers in intel.get("attack", {}).items():
        if t != team:
            return t, bowlers
    return None, []


def _bowl_key(name: str) -> str:
    return name.lower().split()[-1]


def matchup_tilt(h2h):
    """h2h: [(bowler_name, statdict)]. Returns (multiplier, [reason strings])."""
    h2h = [(n, m) for n, m in h2h if m]
    if not h2h:
        return 1.0, []
    tot = sum(m["balls"] for _, m in h2h) or 1
    score, reasons = 0.0, []
    for name, m in h2h:
        w = m["balls"] / tot
        sr_term = (m["sr"] - 130) / 130
        dismiss = m["outs"] / m["balls"]
        d_term = -(dismiss - 0.05) / 0.05 * 0.5
        score += w * (sr_term * 0.6 + d_term * 0.4)
        src_label = m.get("src", "H2H")
        if m["sr"] >= 160 and m["balls"] >= 8:
            reasons.append(f"dominates {name} ({m['runs']}/{m['balls']}, SR {m['sr']}, src: {src_label})")
        elif m["sr"] <= 95 or (m["outs"] and m["balls"] / m["outs"] < 8):
            reasons.append(f"struggles vs {name} ({m['runs']}/{m['balls']}, {m['outs']} out, src: {src_label})")
    return round(max(0.85, min(1.15, 1 + score * 0.3)), 3), reasons


# Generic men's-T20 baselines for ABSOLUTE classification (not relative to the
# ground's own par — a 194-par ground is a batting deck even if today's lines sit
# at its par). Signals combined: live 6-over line, live 1st-innings total line,
# Cricsheet ground history, and the expert-preview venue par.
_PP_BASE, _TOTAL_BASE = 50.0, 165.0


def pitch_read(snap, intel, stats=None):
    is_odi = (snap.fmt == "ODI" or "50 overs" in str(snap.match).lower() or "odi" in str(snap.match).lower())
    pp_base = 45.0 if is_odi else 50.0
    tot_base = 240.0 if is_odi else 165.0

    def _med(prefix):
        xs = []
        for r in snap.rows:
            m = r.market.lower()
            if m.startswith(prefix) and not any(w in m for w in
                    (" only", " odd", " even", " run ", " total", " session")):
                for s, c in r.cells.items():
                    if c.yes is not None and not s.endswith("(Prem)"):
                        xs.append(c.yes)
        xs.sort()
        return xs[len(xs) // 2] if xs else None

    pp = _med("10 over") if is_odi else _med("6 over")
    tot = _med("50 over") if is_odi else _med("20 over")

    # Ground par: prefer Cricsheet history, else expert-preview par.
    # Par hierarchy: exact-ground Cricsheet → expert preview → league environment.
    vp, par, par_src = None, None, None
    if stats and intel and intel.get("venue"):
        vp = cs.venue_par(stats, intel["venue"], intel.get("league"))
    preview = (intel or {}).get("par")
    if vp and vp.get("src") == "this ground":
        par, par_src = vp["par"], f"Cricsheet this ground ({vp['n']}g)"
    elif preview:
        par, par_src = preview, "expert preview"
    elif vp:
        par, par_src = vp["par"], f"Cricsheet {vp['src']}"

    sig = ([pp / pp_base] if pp else []) + ([tot / tot_base] if tot else []) \
        + ([par / tot_base] if par else [])
    if not sig:
        return {"cls": "neutral", "pp": pp, "total": tot, "par": par,
                "par_src": par_src, "idx": None,
                "note": (intel or {}).get("pitch_note", ""), "venue_recent": vp}
    idx = sum(sig) / len(sig)
    
    # Dynamic in-play pitch decay based on actual runs vs. expectations
    overs_val = 0.0
    if snap.overs:
        m_over = re.match(r'([\d.]+)', str(snap.overs))
        if m_over:
            overs_val = float(m_over.group(1))
            
    runs_val = 0.0
    if snap.score:
        m_run = re.search(r'\b(\d+)\b', str(snap.score))
        if m_run:
            runs_val = float(m_run.group(1))
            
    max_overs = float((intel or {}).get("max_overs", 50.0))
    expected_par = par or tot_base
    
    if overs_val >= 2.0 and expected_par > 0:
        actual_rpo = runs_val / overs_val
        expected_rpo = expected_par / max_overs
        rpo_ratio = actual_rpo / expected_rpo if expected_rpo > 0 else 1.0
        
        # Alpha is proportional to overs bowled, capped at 0.50 for safety
        alpha = min(0.50, overs_val / max_overs)
        idx = (1.0 - alpha) * idx + alpha * rpo_ratio
        
    cls = "batting" if idx >= 1.08 else ("bowling" if idx <= 0.92 else "neutral")
    return {"cls": cls, "pp": pp, "total": tot, "par": par, "par_src": par_src,
            "idx": round(idx, 2), "note": (intel or {}).get("pitch_note", ""),
            "venue_recent": vp}


# pitch -> (runs fair multiplier, balls fair multiplier)
_PITCH_MULT = {"batting": (1.08, 0.93), "bowling": (0.92, 1.08), "neutral": (1.0, 1.0)}


def _verdict(line, fair):
    diff = line - fair
    margin = max(2.0, 0.15 * fair)
    if diff <= -margin:
        return "BACK over", round(diff, 1)
    if diff >= margin:
        return "LAY under", round(diff, 1)
    return "HOLD", round(diff, 1)


def _innings_class(par_inn, tot_base=165.0):
    if not par_inn:
        return "neutral"
    idx = par_inn / tot_base
    return "batting" if idx >= 1.08 else ("bowling" if idx <= 0.92 else "neutral")


def predict(snap, intel, stats, pitch=None):
    if pitch is None:
        pitch = pitch_read(snap, intel)
    is_odi = (snap.fmt == "ODI" or "50 overs" in str(snap.match).lower() or "odi" in str(snap.match).lower())
    tot_base_current = 240.0 if is_odi else 165.0
    bat_first = (intel or {}).get("bat_first")
    par1 = (intel or {}).get("par")
    par2 = (intel or {}).get("par_2nd", par1)
    out = []
    for sn, info in intel.get("key_players", {}).items():
        if "team" not in info:
            continue
        # Innings-specific pitch: the team batting first gets the 1st-innings deck;
        # the chasing team gets the (often tougher) 2nd-innings deck.
        if bat_first:
            inn = 1 if info["team"] == bat_first else 2
            inn_cls = _innings_class(par1 if inn == 1 else par2, tot_base_current)
        else:
            inn, inn_cls = None, pitch["cls"]
        rmult, bmult = _PITCH_MULT.get(inn_cls, (1.0, 1.0))
        d = cs.dist(stats, sn)
        if d is None:
            continue
        runs_line  = research.player_line(snap, sn)
        balls_line = research.player_balls_line(snap, sn)
        if runs_line is None and balls_line is None:
            continue

        # Get raw innings history for EWMA runs form calculation
        raw_inns = sorted(stats.get("innings", {}).get(sn, []), key=lambda r: r[0], reverse=True)
        recent_inns = [r for r in raw_inns if r[0] >= cs._prefer_cut][:cs.RECENT_N]
        use_inns = recent_inns if len(recent_inns) >= 8 else raw_inns[:cs.RECENT_N]
        runs_hist = [r[1] for r in use_inns if r[1] is not None]
        
        if len(runs_hist) >= 3:
            weights = [math.exp(-0.5 * (len(runs_hist) - 1 - i)) for i in range(len(runs_hist))]
            sum_w = sum(weights)
            ewma_runs = sum(w * r for w, r in zip(weights, runs_hist)) / sum_w
            runs_med = round(ewma_runs, 1)
        else:
            runs_med = d["runs"]["median"]

        opp_team, attack = _opp_attack(intel, info["team"])
        
        # Bowler-Type Matchup Fallback lookup
        h2h = []
        for b in attack:
            bkey = _bowl_key(b["name"])
            btype = b.get("type")
            mu = cs.matchup(stats, sn, bkey, btype)
            if mu:
                h2h.append((b["name"], mu))
                
        mult, reasons = matchup_tilt(h2h)
        
        # Apply Ball-Age and Phase Behavior Multiplier based on position (England ground sweep)
        ball_mult = 1.0
        pos = round(d.get("pos_med") or 3.0)
        if is_odi:
            if pos in [1, 2]:
                ball_mult = 0.70
                reasons.append(f"new-ball swing phase (pos {pos}) -> runs mult 0.70")
            elif pos in [3, 4]:
                ball_mult = 0.95
                reasons.append(f"middle-overs transition (pos {pos}) -> runs mult 0.95")
            elif pos >= 5:
                ball_mult = 0.70
                reasons.append(f"old-ball finish/slog (pos {pos}) -> runs mult 0.70")
                
        ph = cs.phase(d["balls_avg"])
        span, n = d["span"], d["runs"]["n"]
        win = "6mo" if span == "6mo" else "12mo fallback (thin in 6mo)"
        conf = "OK" if (span == "6mo" and n >= 10) else ("FAIR" if n >= 8 else "LOW")

        markets = []
        if runs_line is not None and d.get("runs"):
            # Check format
            is_odi = (snap.fmt == "ODI" or "50 overs" in str(snap.match).lower() or "odi" in str(snap.match).lower())
            vpar = float(pitch["par"]) if (pitch and pitch.get("par")) else 165.0
            
            # Compile ML features
            feats = {
                "line": float(runs_line),
                "runs_med": float(runs_med),
                "runs_std": float(d["runs_std"]),
                "sr_mean": float(d["sr_mean"]),
                "balls_mean": float(d["balls_mean"]),
                "pos_med": float(d["pos_med"]),
                "duck_rate": float(d["duck_rate"]),
                "form5_mean": float(d["form5_mean"]),
                "venue_par": float(vpar),
                "is_odi": bool(is_odi),
                "is_chase": bool(inn == 2),
                "matchup_mult": float(mult),
                "runs_diff_chase": float(d["runs_diff_chase"])
            }
            
            clf = _load_model()
            if clf:
                cols = ["line", "runs_med", "runs_std", "sr_mean", "balls_mean",
                        "pos_med", "duck_rate", "form5_mean", "venue_par",
                        "is_odi", "is_chase", "matchup_mult", "runs_diff_chase"]
                df_feat = pd.DataFrame([feats])[cols]
                p_under = float(clf.predict_proba(df_feat)[0, 1])
                v, diff = _ml_verdict(p_under)
                fr = round(runs_med * mult * rmult * ball_mult, 1)
            else:
                fr = round(runs_med * mult * rmult * ball_mult, 1)
                v, diff = _verdict(runs_line, fr)
                
            markets.append({"mkt": "runs", "line": runs_line, "fair": fr,
                            "cv": d["runs"]["cv"], "verdict": v, "diff": diff})
        if balls_line is not None and d.get("balls"):
            fb = round(d["balls"]["median"] * bmult, 1)
            v, diff = _verdict(balls_line, fb)
            markets.append({"mkt": "balls", "line": balls_line, "fair": fb,
                            "cv": d["balls"]["cv"], "verdict": v, "diff": diff})
        if not markets:
            continue

        # Market choice: innings pitch first (your rule), then variance (CV).
        actionable = [m for m in markets if not m["verdict"].startswith("HOLD")]
        pool = actionable or markets
        by_mkt = {m["mkt"]: m for m in pool}
        inn_txt = f"{inn}{'st' if inn == 1 else 'nd'} inns" if inn else "match"
        why_pref = ""
        if (inn_cls == "bowling" or (pitch and pitch.get("idx") is not None and pitch["idx"] < 0.95)) and "runs" in by_mkt:
            pref = by_mkt["runs"]
            why_pref = f"{inn_txt} slow/tough deck (par {par2 or (pitch and pitch.get('par'))}) → runs (under prioritized due to strike rate drag)"
        elif inn_cls == "batting" and "balls" in by_mkt:
            pref = by_mkt["balls"]
            why_pref = f"{inn_txt} batting deck (par {par1 if inn == 1 else par2}) → balls"
        else:
            pref = min(pool, key=lambda m: m["cv"])
            if len(markets) == 2:
                other = [m for m in markets if m["mkt"] != pref["mkt"]][0]
                if pref["cv"] < other["cv"]:
                    why_pref = (f"{inn_txt} neutral → tighter market: {pref['mkt']} "
                                f"(cv {pref['cv']} vs {other['cv']})")

        out.append({
            "player": sn, "note": info.get("note", ""),
            "markets": markets, "pref": pref, "why_pref": why_pref,
            "basis": f"Cricsheet {n} inns · {win} · {ph} · bats {inn_txt} ({inn_cls})",
            "conf": conf, "mult": mult, "reasons": reasons, "opp": opp_team,
            "h2h": [(nm, m) for nm, m in h2h if m],
        })

    # actionable first, then by edge size of the preferred market
    out.sort(key=lambda x: (x["pref"]["verdict"].startswith("HOLD"),
                            -abs(x["pref"]["diff"])))
    return out
