"""
newdash — the mockup, made real. Single page: arb Opportunities on top, enhanced
odds table below, functional hedge calculator.

Run standalone:  python -m streamlit run app.py --server.port 8530
Or as a tab in the merged dashboard: apps/dashboard/app.py (sets EDGE_EMBED=1 and
calls render() itself, so nothing here runs at import).

The live display (score, opportunities, predictions, odds table) is rendered by a
background HTTP server (live_panel.py) and polled by JS that swaps it into one div
ONLY when it changes — so the page stays put and values tick in place like a stock
ticker, with NO full-page reload. The match selector and hedge calculator stay in
Streamlit (they need interactivity). Standalone — does not touch the `dash` project.
"""
from __future__ import annotations

import os as _os

import streamlit as st

import odds_source as src
import live_bridge
import research
import cricsheet_stats as cs
import model
import live_panel

# Set by apps/dashboard/app.py, which renders this app inside a tab and owns
# st.set_page_config for the whole page. Guards the import-time render() at the bottom.
EMBEDDED = _os.environ.get("EDGE_EMBED") == "1"

# Ten of these class names (tb, tb-mn, tb-r, tb-ts, sbar, sbar-lbl, sbar-inn, vy, vn)
# are ALSO defined, differently, by the odds dashboard's stylesheet — the two apps share a
# design language. Merged into one page both stylesheets are live at once and whichever
# loaded last would win, restyling the other tab. Every one of those classes appears only
# inside this app's live panel div, so they are scoped to `#newdash-live` here: an id beats
# the other app's bare class, and these rules can no longer reach the odds tab.
# Page-level rules (:root vars, .stApp, html/body) stay global on purpose — they are the
# shared dark theme. `.block-container` is settled once by the merged entry.
CSS = """
<style>
:root{--bg:#0d1117;--panel:#161b27;--panel2:#1c2538;--line:#30363d;--txt:#e6edf3;
--txt2:#c9d1d9;--mut:#7d8590;--yes:#58a6ff;--yesb:#1f6feb;--no:#f85149;--grn:#3fb950;
--grnln:#1a7f37;--amb:#d29922;--ambln:#9e6a03;--prp:#a371f7;--wkt:#da3633;}
/* Page width here is for STANDALONE :8530. Merged, the odds app's `.main .block-container`
   outranks it, so the merged entry sets the page width once, explicitly, for both tabs. */
.stApp{background:var(--bg)} .block-container{padding-top:1rem;max-width:1560px}
html,body,[class*="css"]{font-family:'Segoe UI',system-ui,sans-serif;color:var(--txt)}
header[data-testid="stHeader"]{background:transparent}

#newdash-live .tb{display:flex;align-items:center;justify-content:space-between;background:var(--panel);
border:1px solid var(--line);border-radius:10px;padding:9px 18px;margin-bottom:8px}
#newdash-live .tb-mn{font-size:1.05rem;font-weight:700}#newdash-live .tb-ts{font-size:.7rem;color:var(--mut)}
#newdash-live .tb-r{font-size:.68rem;color:var(--mut);text-align:right;line-height:1.6}
.smp{display:inline-block;background:#3a2a00;color:#e3b341;border:1px solid #9e6a03;border-radius:5px;
padding:1px 8px;font-size:.6rem;font-weight:700;margin-left:10px;vertical-align:middle}
#newdash-live .sbar{background:#0a1423;border:1px solid #1f6feb;border-radius:8px;padding:8px 16px;margin-bottom:6px}
#newdash-live .sbar-lbl{color:var(--mut);font-size:.6rem;font-weight:700;text-transform:uppercase;letter-spacing:.8px;margin-right:8px}
#newdash-live .sbar-inn{font-size:.9rem;font-weight:600}
.chip{display:inline-flex;align-items:center;justify-content:center;min-width:21px;height:21px;
padding:0 5px;margin-right:4px;border-radius:11px;font-size:.68rem;font-weight:700}

.opp-head{display:flex;align-items:center;gap:9px;margin:14px 0 8px}
.opp-title{font-size:.95rem;font-weight:700}
.opp-count{background:#0f2d1f;color:var(--grn);border:1px solid var(--grnln);border-radius:20px;
font-size:.6rem;font-weight:700;padding:2px 9px}
.opp-sub{font-size:.66rem;color:var(--mut)}
.opp-grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(340px,1fr));gap:10px;margin-bottom:6px}
.opp{border-radius:10px;padding:11px 13px}
.opp.arb{background:linear-gradient(180deg,#0f2d1f66,#0d1117);border:1px solid var(--grnln);box-shadow:0 0 14px -6px #3fb95088}
.opp.mid{background:linear-gradient(180deg,#0f2030,#0d1117);border:1px solid #2a5fb0}
.opp.val{background:linear-gradient(180deg,#1c1a0066,#0d1117);border:1px solid var(--ambln)}
.opp .tag{font-size:.56rem;font-weight:800;letter-spacing:1px;padding:2px 7px;border-radius:5px;text-transform:uppercase}
.opp.arb .tag{background:var(--grn);color:#04260f}.opp.mid .tag{background:#2a5fb0;color:#fff}.opp.val .tag{background:var(--amb);color:#241b00}
.opp .edge{float:right;font-size:1.15rem;font-weight:800}
.opp.arb .edge{color:var(--grn)}.opp.mid .edge{color:#6ea8ff}.opp.val .edge{color:var(--amb)}
.opp .mkt{font-weight:700;font-size:.9rem;margin-left:6px}
.opp .legs{font-size:.78rem;color:var(--txt2);margin-top:7px;line-height:1.55}
.opp .b{color:var(--yes);font-weight:700}.opp .l{color:var(--no);font-weight:700}.opp .s{color:var(--mut)}
.opp .cav{font-size:.64rem;color:var(--mut);margin-top:8px}

table.ot{width:100%;border-collapse:collapse;font-size:.84rem;background:var(--panel);table-layout:fixed;margin-top:6px}
.ot col.c0{width:230px}
.ot th{background:var(--panel2);color:var(--txt);font-size:.74rem;font-weight:700;text-align:center;padding:8px 6px;border:1px solid var(--line)}
.ot th.l{text-align:left}.ot th .imp{display:block;font-size:.56rem;font-weight:600;color:var(--mut);margin-top:2px}
.ot td{border:1px solid var(--line);text-align:center;padding:6px}
.ot td.l{text-align:left;padding:6px 10px}
.ot tr.sec td{background:#0a1423;color:#388bfd;font-weight:700;font-size:.58rem;text-transform:uppercase;letter-spacing:1px;text-align:left}
#newdash-live .vy{color:var(--yes);font-weight:600}#newdash-live .vn{color:var(--no);font-size:.78rem}
.imp{display:block;color:var(--mut);font-size:.56rem}
.mv-u{color:var(--grn);font-size:.62rem;font-weight:700}.mv-d{color:var(--no);font-size:.62rem;font-weight:700}
.rt{color:var(--mut);font-size:.6rem}
td.stale{opacity:.4;filter:grayscale(.6)}
td.bestedge{background:#0c2a18;box-shadow:inset 0 0 0 1px var(--grnln)}
td.besty{background:#0b2040;box-shadow:inset 0 0 0 1px var(--yesb)}
.spark{color:#6ea8ff;font-size:.8rem;letter-spacing:-1px;margin-left:6px}
.eb{font-size:.54rem;font-weight:800;padding:1px 6px;border-radius:4px;margin-left:6px}
.eb-arb{background:var(--grn);color:#04260f}.eb-val{background:var(--amb);color:#241b00}
.legend{margin-top:12px;font-size:.68rem;color:var(--mut);display:flex;gap:16px;flex-wrap:wrap}
.legend b{color:var(--txt2)}
.calc-h{font-size:.95rem;font-weight:700;margin:18px 0 4px}
#newdash-live{min-height:200px}
</style>
"""
import threading

# Guard against stacking up Cricsheet refresh threads. Module-level, not a globals()
# .setdefault() inside the page body: embedded, this module is imported once and render()
# is called per rerun, so this dict now genuinely persists across reruns. Standalone,
# Streamlit re-executes the file each rerun and it resets — exactly as it did before.
_REFRESH = {"on": False}


def render(configure_page: bool = True) -> None:
    """Draw the whole Edge page.

    Was module-level code that ran on import. It is a function so the merged dashboard
    can call it inside a tab; `streamlit run app.py` still works via the guard at the
    bottom of this file. Returning from here ends only THIS tab's content, which is why
    the empty-state below returns instead of calling st.stop() — st.stop() halts the whole
    script, which merged would take the odds tab down with it.
    """
    if configure_page:
        st.set_page_config(page_title="Edge Dashboard", page_icon="⚡", layout="wide",
                           initial_sidebar_state="collapsed")
    st.markdown(CSS, unsafe_allow_html=True)

    # ── Match selector (drives dash's active match) + live controls ───────────────
    # Matches come from dash's SkyExch discovery (live /inplay page + lobby), live-first.
    _meta, _active = live_bridge.get_matches_meta()
    _matches = [m["name"] for m in _meta]
    _live_names = {m["name"] for m in _meta if m.get("inplay")}
    _n_live = len(_live_names)
    _csel, _clive, _cauto = st.columns([5, 1, 1])
    if _matches:
        # Show the dash's CURRENTLY-ACTIVE match; the options are sorted live-first.
        _idx = _matches.index(_active) if _active in _matches else 0

        def _mlabel(n):
            return ("🔴 LIVE — " + n) if n in _live_names else ("• " + n)

        # Request a switch ONLY on a genuine user pick (on_change fires on interaction, never on an
        # auto-rerun). The old `if _sel != _active: request_match(_sel)` fired on EVERY rerun: this
        # page auto-refreshes, the option list is sorted live-first, so each refresh re-requested
        # whatever sorted to the top (the newest in-play match) and yanked the dash off the match the
        # user was actually watching. Observed 2026-07-10: the dash kept flipping to 'Namibia v
        # Vidarbha' (newest live) off England W, which then starved Peach. on_change ends the flapping.
        # Key is "edge_match_sel", NOT "match_sel": merged into apps/dashboard, the Live Odds
        # tab already owns a selectbox keyed "match_sel" on the same page, and Streamlit widget
        # keys are page-global — two widgets sharing one key raise StreamlitDuplicateElementKey.
        # Standalone on :8530 there is no such clash; the distinct key is harmless there.
        def _on_match_change():
            _pick = st.session_state.get("edge_match_sel")
            if _pick:
                live_bridge.request_match(_pick)

        _sel = _csel.selectbox("🏏 Match (drives dash)", _matches, index=_idx,
                               format_func=_mlabel, key="edge_match_sel",
                               on_change=_on_match_change)
        if _sel and _sel != _active:
            _csel.info(f"Switching dash to **{_sel}** … odds appear in a few seconds.")
        _clive.metric("Live now", _n_live)
    else:
        _csel.caption("dash not live — showing SAMPLE. Start dash, select a match, and this "
                      "dropdown fills with live fixtures.")
    _auto = _cauto.checkbox("Live", value=True, help="Tick values in place every 2s (no reload)")

    # ── Daily auto-refresh of the Cricsheet cache (background; no system scheduler) ──
    _stats = cs.load()

    def _maybe_refresh_stats():
        if _REFRESH["on"]:
            return
        age = cs.cache_age_days(_stats) if _stats else None
        if _stats is None or (age is not None and age >= 1):
            _REFRESH["on"] = True
            def _bg():
                try:
                    import refresh
                    refresh.refresh()
                except Exception:
                    pass
                finally:
                    _REFRESH["on"] = False
            threading.Thread(target=_bg, daemon=True, name="cs-refresh").start()
    _maybe_refresh_stats()

    # ── LIVE DISPLAY: rendered by the background panel server, polled in place ─────
    # No full-page reload — the JS below fetches fresh HTML and swaps it into the div
    # ONLY when it changed, so the page stays put and values tick like a ticker.
    _port = live_panel.start()
    st.markdown('<div id="newdash-live"><div class="opp mid"><span class="mkt">'
                'connecting to live feed…</span></div></div>', unsafe_allow_html=True)
    _poll_ms = 2000 if _auto else 10**9   # effectively off when "Live" is unchecked
    st.components.v1.html(
        f"""
        <script>
        (function() {{
            var last = '';
            function tick() {{
                fetch('http://127.0.0.1:{_port}/')
                    .then(function(r) {{ return r.json(); }})
                    .then(function(d) {{
                        if (d.html !== last) {{
                            var el = window.parent.document.getElementById('newdash-live');
                            if (el) {{ el.innerHTML = d.html; last = d.html; }}
                        }}
                    }})
                    .catch(function() {{}});
            }}
            tick();
            if (window.__newdashTimer) clearInterval(window.__newdashTimer);
            window.__newdashTimer = setInterval(tick, {_poll_ms});
        }})();
        </script>
        """,
        height=0,
    )

    # ── Snapshot for the interactive widgets (calculator + intel) ─────────────────
    # NOTE: live-price capture is handled headlessly by price_poller.py (reads the live
    # feed directly, no browser needed) — NOT hooked here, so capture doesn't depend on
    # this tab being open with auto-refresh on.
    _live = live_bridge.get_snapshot()
    # NEVER silently substitute the demo fixture for a live feed. src.get_snapshot() returns a
    # hardcoded "Ireland v India" sample that yields two fabricated arbs ('11 over' 2.38%,
    # '2 wkt' 1.92%). `_live.rows` is empty for perfectly ordinary reasons — a book mid-setup, an
    # innings break, every cell dropped as stale — and this line then rendered those fake arbs under
    # whatever match the user believed they were watching. Reported live on 2026-07-10: "8530 is
    # still giving me arbs of an old default match", while the feed was correctly on England W v
    # India W. Show an empty state instead; a dashboard with no data must say so.
    _demo = _os.environ.get("EDGE_DEMO") == "1"
    snap = _live if (_live is not None and _live.rows) else (src.get_snapshot() if _demo else _live)
    if snap is None or not getattr(snap, "rows", None):
        st.warning(
            "**No live odds.** The 8501 feed has no usable rows right now — a book may be "
            "mid-setup, the match may be between innings, or every cell was dropped as stale. "
            "This panel shows nothing rather than guessing. "
            "(Set `EDGE_DEMO=1` to load the offline sample fixture.)"
        )
        st.caption(f"feed match: {getattr(_live, 'match', '—') or '—'} · "
                   f"premium quotes: {len(getattr(_live, 'premiums', []) or [])} · "
                   f"session quotes: {len(getattr(_live, 'sessions', []) or [])}")
        return
    hedges, _values = src.opportunities(snap)
    pos = [h for h in hedges if h.edge_pct > 0]
    intel = research.get_intel(snap.match)
    intel = research.apply_live_info(intel, getattr(snap, "match_info", None))

    # ── MATCH INTEL (H2H / form / venue) ──────────────────────────────────────────
    if intel:
        with st.expander(f"🧠 Match Intel — {intel['label']}", expanded=False):
            st.markdown(f"**Venue:** {intel['venue']} · par ~{intel['par']} "
                        f"(1st inns), ~{intel.get('par_2nd', intel['par'])} (2nd)")
            st.markdown(f"**H2H:** {intel['h2h']}")
            for team, f in intel["form"].items():
                st.markdown(f"**{team}:** {f}")
            st.markdown(f"**Lean:** {intel['lean']}")
            st.caption("Background research — shapes value reads above, not a standalone signal.")

    # ── HEDGE CALCULATOR (functional) ─────────────────────────────────────────────
    st.markdown('<div class="calc-h">🧮 Hedge calculator</div>', unsafe_allow_html=True)
    if pos:
        labels = [f"{h.pretty}  (+{h.edge_pct}% {h.kind})" for h in pos]
        i = st.selectbox("Pick an arb", range(len(pos)), format_func=lambda i: labels[i])
        total = st.number_input("Total stake (₹)", 100, 50000, 1000, 100)
        h = pos[i]; sp = h.stake_split(total)
        a, b, c = st.columns(3)
        a.metric("Premium leg", f"₹{sp['premium_stake']}",
                 f"{h.premium.side} {h.premium.line} @ {h.premium.decimal}")
        b.metric("Session leg", f"₹{sp['session_stake']}",
                 f"{h.session.side} {h.session.line} @ {h.session.decimal:.2f}")
        c.metric("Locked profit", f"₹{sp['profit']}", f"{sp['profit_pct']}% either way")
        st.caption("UI only — no bet is placed. Placement is a later, separate phase.")
    else:
        st.caption("No +EV hedge to calculate right now (the live panel above still ticks).")


if not EMBEDDED:
    render()   # `streamlit run app.py` on :8530 — unchanged behaviour
