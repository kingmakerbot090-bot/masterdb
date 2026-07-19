"""
live_panel.py — flicker-free live display for newdash (the "stock-market" panel).

Instead of reloading the whole Streamlit page every few seconds (which makes the
page jump and blink), we render the dynamic display — score, opportunities,
predictions, research value and the odds table — to an HTML string and serve it
from a tiny background HTTP server. A JS poller in the page swaps that HTML into a
single <div> ONLY when it changes, so values tick in place and the page stays put.

This mirrors the dash project's proven 8765 live-render approach. The interactive
controls (match selector, hedge calculator) stay in Streamlit; only the read-only
live display is polled here.
"""
from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import odds_source as src
import live_bridge
import research
import cricsheet_stats as cs
import model
import ai_briefing
from hedge_engine import implied_prob, find_hedges

PANEL_PORT = 8531           # display feed (kept off 8530 so Streamlit isn't shadowed)

# A cell untouched this long during live play is a SETTLED/dead market, not a quiet one — e.g. a
# dismissed batsman's run line that the book (SkyExch) keeps listing at a frozen number long after
# he is out. The detection engine already ignores anything staler than CELL_FRESH_S (30s); this is
# the DISPLAY threshold: past it we do not print the frozen odds at all, so a settled market reads
# as gone rather than live. 90s is well past any normal between-tick gap but far below the minutes
# a truly-dead cell reaches (observed Salt's at 232s). Detection is untouched.
_STALE_HIDE_S = 90

# ── small render helpers (shared shape with app.py) ───────────────────────────
SPARK = "▁▂▃▄▅▆▇█"


def _spark(h):
    if not h:
        return ""
    lo, hi = min(h), max(h)
    rng = (hi - lo) or 1
    return "".join(SPARK[int((v - lo) / rng * 7)] for v in h)


_CHIP = {"W": ("#da3633", "#fff"), "6": ("#8957e5", "#fff"), "4": ("#1f6feb", "#fff")}


def _chip(b):
    bs = str(b)
    if bs in (".", "0", "•"):
        bg, fg, bs = "#21262d", "#7d8590", "•"
    else:
        bg, fg = _CHIP.get(bs, ("#30363d", "#e6edf3"))
    return f'<span class="chip" style="background:{bg};color:{fg}">{bs}</span>'


# Cache cricsheet stats in-process; reload at most once a minute (file is tiny but
# we poll ~every 2s, so skip needless re-reads).
_stats_cache = {"stats": None, "polls": 0}


def _get_stats():
    if _stats_cache["polls"] % 30 == 0:
        _stats_cache["stats"] = cs.load()
    _stats_cache["polls"] += 1
    return _stats_cache["stats"]


def build_html() -> str:
    """Render the full live display as one HTML string."""
    _live = live_bridge.get_snapshot()
    snap = _live if (_live is not None and _live.rows) else src.get_snapshot()
    hedges, values = src.opportunities(snap)
    pos = [h for h in hedges if h.edge_pct > 0]
    intel = research.get_intel(snap.match)
    intel = research.apply_live_info(intel, getattr(snap, "match_info", None))
    rvalues = research.value_reads(snap, intel)
    stats = _get_stats()
    pitch = model.pitch_read(snap, intel, stats) if intel else None
    preds = model.predict(snap, intel, stats, pitch) if (intel and stats) else []
    cache_age = cs.cache_age_days(stats) if stats else None

    out = []

    # ── Title + score ──
    smp = ('<span class="smp">SAMPLE DATA</span>' if snap.is_sample else
           '<span class="smp" style="background:#0f2d1f;color:#3fb950;border-color:#1a7f37">● LIVE (dash)</span>')
    out.append(
        f'<div class="tb"><div><div class="tb-mn">🏏 {snap.match}{smp}</div>'
        f'<div class="tb-ts">updates live · no reload</div></div>'
        f'<div class="tb-r">{len(pos) + len(values)} opportunities<br>'
        f'<span style="color:#3fb950">● LIVE</span></div></div>')
    out.append(
        f'<div class="sbar"><span class="sbar-lbl">🏏 {snap.fmt}</span>'
        f'<span class="sbar-inn">{snap.score} <span style="color:#7d8590">({snap.overs})</span> '
        f'<span style="color:#3fb950;font-size:.62rem">● LIVE</span></span>'
        f'<div style="margin-top:6px"><span class="sbar-lbl">LAST 6</span>'
        + "".join(_chip(b) for b in snap.last6) + '</div></div>')

    # ── AI briefing (Claude ranks the engine's numbers; never invents them) ──
    try:
        out.append(ai_briefing.render_html())
    except Exception as exc:
        out.append(f'<div class="opp mid"><span class="mkt">AI briefing error: {exc}</span></div>')

    # ── Opportunities ──
    out.append(
        f'<div class="opp-head"><span class="opp-title">⚡ Opportunities</span>'
        f'<span class="opp-count">{len(pos) + len(values)} live</span>'
        f'<span class="opp-sub">auto-detected · arbs price-locked, value directional</span></div>')
    cards = []
    for h in pos:
        sp = h.stake_split(1000)
        cls = "arb" if h.kind == "arb" else "mid"
        tag = "Arb · Lock" if h.kind == "arb" else "Middle"
        cards.append(
            f'<div class="opp {cls}"><span class="edge">+{h.edge_pct}%</span>'
            f'<span class="tag">{tag}</span><span class="mkt">{h.pretty}</span>'
            f'<div class="legs"><span class="b">BACK Prem {h.premium.side} {h.premium.line} @ {h.premium.decimal}</span>'
            f' &nbsp;+&nbsp; <span class="l">{h.session.side.upper()} session {h.session.line} @ {h.session.decimal:.2f}</span>'
            f' <span class="s">(rate {int(h.session.rate)})</span><br>'
            f'₹1000 → ₹{sp["premium_stake"]} / ₹{sp["session_stake"]} · '
            f'<b style="color:#3fb950">locks ₹{sp["profit"]} ({sp["profit_pct"]}%) either way</b></div>'
            f'<div class="cav">⚠ both legs must fill before prices move · check max stake</div></div>')
    for v in values:
        cards.append(
            f'<div class="opp val"><span class="edge">{abs(v["gap"]):g} pt</span>'
            f'<span class="tag">Value</span><span class="mkt">{v["market"]}</span>'
            f'<div class="legs"><span class="b">{v["site"]} {v["line"]:g}</span> vs consensus '
            f'<span class="s">{v["consensus"]:g}</span> ({v["others"]})<br>'
            f'line sits {abs(v["gap"]):g} {"below" if v["gap"]<0 else "above"} market — '
            f'{"back-the-line" if v["gap"]<0 else "lay-the-line"} value</div>'
            f'<div class="cav">directional opinion — not risk-free · size accordingly</div></div>')
    if not cards:
        cards.append('<div class="opp mid"><span class="mkt">No live edge right now.</span></div>')
    out.append('<div class="opp-grid">' + "".join(cards) + '</div>')

    # ── Predictions ──
    if preds:
        out.append(
            '<div class="opp-head"><span class="opp-title">🎯 Player predictions (runs vs balls)</span>'
            f'<span class="opp-count" style="background:#10233f;color:#6ea8ff;border-color:#1f6feb">'
            f'{len(preds)}</span>'
            '<span class="opp-sub">Cricsheet fair × matchup × pitch, vs live line · '
            + (("refreshing stats…" if cache_age is None else
               (f"stats {'built today' if cache_age == 0 else f'{cache_age}d old'}"))
               if cache_age is not None else "stats: sample") +
            '</span></div>')
        _mi = getattr(snap, "match_info", None)
        if _mi and (_mi.get("toss_winner") or _mi.get("bat_first")):
            _xi = _mi.get("lineups") or {}
            _xi_badge = (' <span class="s" style="color:#3fb950">✓ XI confirmed</span>'
                         if intel and intel.get("_xi_confirmed") else
                         ' <span class="s" style="color:#7d8590">XI pending</span>')
            _toss = (f'{_mi.get("toss_winner")} won, elected to {_mi.get("elected","?")}'
                     if _mi.get("toss_winner") else "toss tbd")
            _xi_txt = " · ".join(f'{t}: {len(v)}' for t, v in _xi.items()) if _xi else ""
            out.append(
                f'<div style="font-size:.74rem;color:#c9d1d9;margin:-2px 0 8px;'
                f'border-left:3px solid #1f6feb;padding-left:8px">'
                f'<b style="color:#6ea8ff">🪙 TOSS:</b> {_toss} → '
                f'<b>{_mi.get("bat_first","?")}</b> bats first{_xi_badge}'
                + (f'<br><span class="s" style="color:#7d8590">📋 XI: {_xi_txt}</span>'
                   if _xi_txt else '') + '</div>')
        if pitch and pitch.get("idx"):
            _pc = {"batting": "#3fb950", "bowling": "#f0883e", "neutral": "#7d8590"}[pitch["cls"]]
            _vr = pitch.get("venue_recent")
            _vr_txt = (f" · ground history: {_vr['recent']}" if _vr else "")
            _lean = ("prefer BALLS" if pitch["cls"] == "batting"
                     else "prefer RUNS (under)" if pitch["cls"] == "bowling"
                     else "use tighter market")
            out.append(
                f'<div style="font-size:.74rem;color:#c9d1d9;margin:-2px 0 8px;'
                f'border-left:3px solid {_pc};padding-left:8px">'
                f'<b style="color:{_pc}">PITCH: {pitch["cls"].upper()}</b> '
                f'<span class="s" style="color:#7d8590">(index {pitch["idx"]}) → {_lean}</span><br>'
                f'<span class="s" style="color:#7d8590">6-over ~{pitch["pp"]} · 1st-inns total '
                f'~{pitch["total"]} · par {pitch["par"]} ({pitch.get("par_src")}){_vr_txt}</span>'
                + (f'<br><span class="s" style="color:#8b949e">📋 {pitch["note"]}</span>'
                   if pitch.get("note") else "") + '</div>')
        pcards = []
        for p in preds:
            pr = p["pref"]
            if pr["verdict"].startswith("BACK"):
                cls, vc = "arb", "#3fb950"
            elif pr["verdict"].startswith("LAY"):
                cls, vc = "val", "#f85149"
            else:
                cls, vc = "mid", "#7d8590"
            h2h_html = " · ".join(
                f"{nm} {m['runs']}/{m['balls']}{'•'+str(m['outs'])+'w' if m['outs'] else ''}@{m['sr']}"
                for nm, m in p["h2h"][:4]) or "no H2H sample"
            mkt_rows = "<br>".join(
                f'<span class="s">{m["mkt"]}:</span> line <b>{m["line"]:g}</b> vs fair '
                f'<b>{m["fair"]:g}</b> · cv {m["cv"]} · {m["verdict"]}'
                + (' <b style="color:#6ea8ff">◄ use this</b>' if m["mkt"] == pr["mkt"] else '')
                for m in p["markets"])
            reasons = (" · ".join(p["reasons"])) if p["reasons"] else ""
            pcards.append(
                f'<div class="opp {cls}"><span class="edge" style="color:{vc};font-size:.92rem">'
                f'{pr["verdict"]} {pr["mkt"]}</span>'
                f'<span class="tag" style="background:{vc};color:#0d1117">{p["player"].upper()}</span>'
                f'<span class="mkt">{p["note"].split(chr(8212))[0].strip() or p["player"]}</span>'
                f'<div class="legs">{mkt_rows}'
                + (f'<br><span class="s" style="color:#6ea8ff">→ {p["why_pref"]}</span>' if p["why_pref"] else '') +
                f'<br><span class="s">{p["basis"]} · conf {p["conf"]}</span><br>'
                f'<span class="s">vs {p["opp"]}:</span> {h2h_html}'
                + (f'<br><span class="s">{reasons}</span>' if reasons else '') +
                f'</div><div class="cav">directional — fair from form + real H2H; '
                f'lay a fast scorer\'s BALLS to dodge a 1-run overshoot</div></div>')
        out.append('<div class="opp-grid">' + "".join(pcards) + '</div>')

    # ── Research-backed value ──
    if rvalues:
        out.append('<div class="opp-head"><span class="opp-title">📚 Research-backed value</span>'
                   f'<span class="opp-count" style="background:#1c1a00;color:#d29922;border-color:#9e6a03">'
                   f'{len(rvalues)}</span>'
                   '<span class="opp-sub">from H2H · venue par · player form — directional</span></div>')
        rcards = []
        for rv in rvalues[:8]:
            tag = "VENUE" if rv["kind"] == "venue" else "FORM"
            rcards.append(
                f'<div class="opp val"><span class="tag">{tag}</span>'
                f'<span class="mkt">{rv["market"]}</span>'
                f'<div class="legs">{rv["text"]}</div>'
                f'<div class="cav">directional — based on research, confirm vs live line</div></div>')
        out.append('<div class="opp-grid">' + "".join(rcards) + '</div>')

    # ── Odds table ──
    edge_markets = {h.pretty for h in pos}
    val_markets = {v["market"] for v in values}
    tbl = ['<table class="ot"><colgroup><col class="c0">'
           + "".join("<col>" for _ in src.SITES) + "</colgroup><tr><th class='l'>Market</th>"]
    for s in src.SITES:
        tbl.append(f'<th>{s}</th>')
    tbl.append('</tr>')
    last_sec = None
    for r in snap.rows:
        # Skip a fully-SETTLED market: no book has a live value (all cells dead or empty). This is
        # what removes an out batsman's run line — the book keeps listing it frozen, but nothing is
        # live, so it should not appear at all. Checked BEFORE the section header so a dead-only
        # section prints no header either.
        if not any((c.yes is not None or c.no is not None) and c.stale_s < _STALE_HIDE_S
                   for c in r.cells.values()):
            continue
        if r.section != last_sec:
            tbl.append(f'<tr class="sec"><td colspan="{len(src.SITES)+1}">{r.section}</td></tr>')
            last_sec = r.section
        fresh = [(s, c.yes) for s, c in r.cells.items()
                 if c.yes is not None and not s.endswith("(Prem)") and c.stale_s < 8]
        best_site = max(fresh, key=lambda x: x[1])[0] if fresh else None
        badge = ""
        if r.market in edge_markets:
            badge = '<span class="eb eb-arb">ARB</span>'
        elif r.market in val_markets:
            badge = '<span class="eb eb-val">VALUE</span>'
        tbl.append(f'<tr><td class="l">{r.market}{badge}<span class="spark">{_spark(r.history)}</span></td>')
        for s in src.SITES:
            c = r.cells.get(s)
            if c is None or (c.yes is None and c.no is None):
                tbl.append('<td><span style="color:#3d444d">—</span></td>')
                continue
            # This book's cell is dead (settled market it never removed) while another book is still
            # live on this row — blank the frozen odds so they cannot be read as current.
            if c.stale_s >= _STALE_HIDE_S:
                tbl.append('<td><span style="color:#3d444d">—</span></td>')
                continue
            cls = []
            if c.stale_s >= 8:
                cls.append("stale")
            if s == best_site:
                cls.append("bestedge" if r.market in edge_markets else "besty")
            mv = ""
            if c.move > 0:
                mv = f' <span class="mv-u">▲{c.move}</span>'
            elif c.move < 0:
                mv = f' <span class="mv-d">▼{abs(c.move)}</span>'
            _g = lambda x: f"{x:g}" if x is not None else "—"
            if s.endswith("(Prem)"):
                imp = f'{implied_prob(c.yes)*100:.0f}%' if c.yes else ''
                inner = (f'<span class="vy">o {_g(c.yes)}</span>{mv}<br><span class="vn">u {_g(c.no)}</span>'
                         f'<span class="imp">{imp} impl</span>')
            else:
                rt = (f' <span class="rt">@{int(c.yes_rate)}</span>'
                      if c.yes_rate and c.yes_rate != 100 else '')
                inner = (f'<span class="vy">{_g(c.yes)}{rt}</span>{mv}<br><span class="vn">{_g(c.no)}</span>'
                         f'<span class="imp">line</span>')
            stale = f'<span class="imp" style="color:#d29922">stale {c.stale_s}s</span>' if c.stale_s >= 8 else ''
            tbl.append(f'<td class="{" ".join(cls)}">{inner}{stale}</td>')
        tbl.append('</tr>')
    tbl.append('</table>')
    out.append("".join(tbl))

    out.append(
        '<div class="legend">'
        '<span><b>▲▼</b> moved since last poll</span>'
        '<span><b style="color:#3fb950">green</b> best line + edge</span>'
        '<span><b style="color:#1f6feb">blue</b> best line</span>'
        '<span><b style="opacity:.5">dimmed</b> stale — don\'t act</span>'
        '<span><b style="color:#d29922">ARB/VALUE</b> auto-flagged</span>'
        '<span><b>o/u + impl</b> Premium decimal + implied %</span></div>')

    return "".join(out)


# ── background HTTP server (started once per process) ──────────────────────────
_started = {"port": None}


def _make_handler():
    class _H(BaseHTTPRequestHandler):
        def do_GET(self):
            try:
                payload = json.dumps({"html": build_html()})
            except Exception as exc:
                payload = json.dumps({"html": f'<div class="opp mid">render error: {exc}</div>'})
            body = payload.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *a):
            pass
    return _H


def start() -> int:
    """Start the panel server once; return its port."""
    if _started["port"]:
        return _started["port"]
    ai_briefing.start()          # kick off the throttled AI briefing thread
    srv = ThreadingHTTPServer(("127.0.0.1", PANEL_PORT), _make_handler())
    threading.Thread(target=srv.serve_forever, daemon=True, name="newdash-live").start()
    _started["port"] = PANEL_PORT
    return PANEL_PORT
