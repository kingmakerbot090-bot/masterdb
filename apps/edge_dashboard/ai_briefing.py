"""
ai_briefing.py — the AI value-betting briefing (reasoning layer over the math core).

Design principle: the LLM RANKS and EXPLAINS pre-computed numbers — it never invents
them. All fair lines come from Cricsheet medians, all edges from the hedge engine, the
pitch from the model. We hand Claude that structured data and ask for a concise, ranked
shortlist with a rationale + risk per pick, plus an explicit "skip" list.

Cost control: a background thread rebuilds the grounded payload every ~15s but only
calls the API when the DECISION-RELEVANT data actually changed (hash dedup) — lines
don't move every second, so this keeps calls (and spend) low during a match.

API key: read from env ANTHROPIC_API_KEY, else from newdash/.anthropic_key (gitignored).
No key → the card shows setup instructions instead of erroring.
"""
from __future__ import annotations

import json
import os
import threading
import time
from pathlib import Path

import requests

import live_bridge
import odds_source as src
import research
import cricsheet_stats as cs
import model

MODEL = "claude-opus-4-8"          # deep reasoning for the briefing; change if you like
_MIN_INTERVAL = 15                  # seconds between payload checks
_API = "https://api.anthropic.com/v1/messages"
_KEY_FILE = Path(__file__).with_name(".anthropic_key")

_state = {"briefing": None, "hash": None, "ts": 0.0, "err": None, "started": False}
_lock = threading.Lock()


def _api_key() -> str | None:
    k = os.environ.get("ANTHROPIC_API_KEY")
    if k:
        return k.strip()
    try:
        if _KEY_FILE.exists():
            return _KEY_FILE.read_text(encoding="utf-8").strip() or None
    except Exception:
        pass
    return None


# ── assemble the grounded payload (all numbers pre-computed) ──────────────────
def _payload() -> dict | None:
    live = live_bridge.get_snapshot()
    snap = live if (live is not None and live.rows) else src.get_snapshot()
    hedges, values = src.opportunities(snap)
    pos = [h for h in hedges if h.edge_pct > 0]
    intel = research.get_intel(snap.match)
    intel = research.apply_live_info(intel, getattr(snap, "match_info", None))
    rvalues = research.value_reads(snap, intel)
    stats = cs.load()
    pitch = model.pitch_read(snap, intel, stats) if intel else None
    preds = model.predict(snap, intel, stats, pitch) if (intel and stats) else []
    mi = getattr(snap, "match_info", None) or {}

    return {
        "match": snap.match, "fmt": snap.fmt, "score": snap.score,
        "is_sample": snap.is_sample,
        "toss": {"winner": mi.get("toss_winner"), "elected": mi.get("elected"),
                 "bat_first": mi.get("bat_first")} if mi else None,
        "pitch": ({"class": pitch["cls"], "index": pitch.get("idx"),
                   "six_over_line": pitch.get("pp"), "innings_total_line": pitch.get("total"),
                   "par": pitch.get("par"), "note": pitch.get("note")} if pitch else None),
        "arbs": [{"market": h.pretty, "edge_pct": h.edge_pct, "kind": h.kind,
                  "legs": (f"BACK Premium {h.premium.side} {h.premium.line} @ {h.premium.decimal} "
                           f"+ session {h.session.side} {h.session.line} @ {round(h.session.decimal,2)}")}
                 for h in pos],
        "predictions": [{"player": p["player"], "preferred_market": p["pref"]["mkt"],
                         "line": p["pref"]["line"], "fair": p["pref"]["fair"],
                         "cv": p["pref"]["cv"], "verdict": p["pref"]["verdict"],
                         "confidence": p["conf"], "basis": p["basis"],
                         "why_market": p.get("why_pref", ""),
                         "all_markets": [{"market": m["mkt"], "line": m["line"], "fair": m["fair"],
                                          "cv": m["cv"], "verdict": m["verdict"]} for m in p["markets"]]}
                        for p in preds],
        "venue_reads": [{"market": v["market"], "read": v["text"]} for v in rvalues[:6]],
        "line_outliers": [{"market": v["market"], "site": v["site"], "line": v["line"],
                           "consensus": v["consensus"], "gap": v["gap"]} for v in values[:6]],
    }


def _decision_hash(p: dict) -> str:
    """Hash only the fields that would change a recommendation, so we don't re-call
    Claude when nothing material moved."""
    key = {
        "match": p.get("match"),
        "pitch": (p.get("pitch") or {}).get("class"),
        "arbs": [(a["market"], a["edge_pct"]) for a in p.get("arbs", [])],
        "preds": [(x["player"], x["preferred_market"], x["line"], x["fair"], x["verdict"], x["confidence"])
                  for x in p.get("predictions", [])],
    }
    return json.dumps(key, sort_keys=True)


_SYSTEM = (
    "You are a sharp cricket value-betting analyst. You are given PRE-COMPUTED numbers "
    "from a live odds engine: fair lines are Cricsheet historical medians, arb edges are "
    "exact hedge math, the pitch read is model-derived. Your job is to RANK and EXPLAIN — "
    "you must NOT invent, round, or change any number; use ONLY what is provided. "
    "Priorities: (1) price-locked arbs first (they are the only risk-free edge); "
    "(2) player lines where |line - fair| is large AND confidence is not LOW; "
    "(3) for a high-variance fast scorer (high cv) prefer the BALLS market over RUNS to "
    "dodge a 1-run overshoot. Always fill 'skip' with weak/false signals (e.g. linear "
    "venue-par reads, thin samples). Be concise and decisive. This is directional "
    "analysis for the user's own judgement, not financial advice."
)

_SCHEMA_HINT = (
    "Respond with ONLY valid JSON, no prose, no code fences, matching exactly:\n"
    '{"headline":"<=12 word summary of the current edge",'
    '"top":[{"action":"LAY|BACK|WATCH|ARB","market":"e.g. de Kock runs",'
    '"strength":"strong|medium|watch","rationale":"one line, cite the numbers",'
    '"risk":"one line"}],'
    '"arb_note":"one line on arbs (or none right now)",'
    '"skip":["market — one-line reason", "..."]}'
)


def _call_claude(payload: dict, key: str) -> dict:
    body = {
        "model": MODEL,
        "max_tokens": 1100,
        "system": _SYSTEM,
        "messages": [{"role": "user", "content":
                      "LIVE DATA (pre-computed, do not alter numbers):\n"
                      + json.dumps(payload, indent=1) + "\n\n" + _SCHEMA_HINT}],
    }
    r = requests.post(_API, headers={
        "x-api-key": key, "anthropic-version": "2023-06-01",
        "content-type": "application/json"}, json=body, timeout=40)
    r.raise_for_status()
    txt = "".join(b.get("text", "") for b in r.json().get("content", []) if b.get("type") == "text")
    txt = txt.strip()
    if txt.startswith("```"):
        txt = txt.split("```", 2)[1].lstrip("json").strip() if "```" in txt else txt
    return json.loads(txt)


def _loop():
    while True:
        try:
            key = _api_key()
            if not key:
                with _lock:
                    _state["err"] = "no_key"
                time.sleep(_MIN_INTERVAL)
                continue
            p = _payload()
            if p is None:
                time.sleep(_MIN_INTERVAL)
                continue
            h = _decision_hash(p)
            if h != _state["hash"]:
                brief = _call_claude(p, key)
                with _lock:
                    _state.update(briefing=brief, hash=h, ts=time.time(), err=None)
        except Exception as exc:
            with _lock:
                _state["err"] = f"{type(exc).__name__}: {exc}"[:160]
        time.sleep(_MIN_INTERVAL)


def start():
    with _lock:
        if _state["started"]:
            return
        _state["started"] = True
    threading.Thread(target=_loop, daemon=True, name="ai-briefing").start()


def get() -> dict:
    with _lock:
        return dict(_state)


# ── HTML card for the live panel ──────────────────────────────────────────────
_STRENGTH = {"strong": "#3fb950", "medium": "#d29922", "watch": "#6ea8ff"}
_ACT = {"ARB": "#3fb950", "LAY": "#f85149", "BACK": "#3fb950", "WATCH": "#6ea8ff"}


def render_html() -> str:
    st = get()
    head = ('<div class="opp-head"><span class="opp-title">🤖 AI value briefing</span>'
            '<span class="opp-sub">Claude ranks the engine\'s numbers — never invents them · '
            'directional, not advice</span></div>')

    if st.get("err") == "no_key":
        return head + (
            '<div class="opp mid"><span class="mkt">Set your Anthropic API key to enable</span>'
            '<div class="legs">Drop your key in <b>newdash/.anthropic_key</b> '
            '(one line), or set the <b>ANTHROPIC_API_KEY</b> env var, then restart newdash. '
            'Get a key at console.anthropic.com → API Keys.</div>'
            '<div class="cav">The briefing only ranks &amp; explains the numbers the engine already computed.</div></div>')

    b = st.get("briefing")
    if not b:
        msg = ("thinking…" if not st.get("err") else f"error: {st['err']}")
        return head + f'<div class="opp mid"><span class="mkt">{msg}</span></div>'

    age = int(time.time() - st["ts"]) if st.get("ts") else 0
    cards = []
    for t in (b.get("top") or [])[:5]:
        ac = _ACT.get((t.get("action") or "").upper(), "#7d8590")
        sc = _STRENGTH.get((t.get("strength") or "").lower(), "#7d8590")
        cls = "arb" if (t.get("action") or "").upper() in ("ARB", "BACK") else (
            "val" if (t.get("action") or "").upper() == "LAY" else "mid")
        cards.append(
            f'<div class="opp {cls}"><span class="edge" style="color:{ac};font-size:.82rem">'
            f'{t.get("action","")}</span>'
            f'<span class="tag" style="background:{sc};color:#0d1117">{t.get("strength","")}</span>'
            f'<span class="mkt">{t.get("market","")}</span>'
            f'<div class="legs">{t.get("rationale","")}</div>'
            f'<div class="cav">⚠ {t.get("risk","")}</div></div>')
    skips = b.get("skip") or []
    skip_html = ("<div style='font-size:.66rem;color:#7d8590;margin-top:6px'>"
                 "<b>Skip:</b> " + " · ".join(skips) + "</div>") if skips else ""
    arb = b.get("arb_note", "")
    return (head +
            f'<div style="font-size:.8rem;color:#e6edf3;margin:-2px 0 8px;border-left:3px solid #a371f7;'
            f'padding-left:8px"><b style="color:#a371f7">{b.get("headline","")}</b>'
            f'<span class="s" style="color:#7d8590"> · {arb} · updated {age}s ago</span></div>'
            '<div class="opp-grid">' + "".join(cards) + '</div>' + skip_html)
