"""
meter_tab.py — the "Meter" tab of the merged dashboard.

Surfaces Peach "meter" (linear per-run) stacking opportunities: you enter a meter
position on a batsman, and this ranks combinations of the live binary run lines that
maximise P(net positive) against the MARKET's own run distribution (de-vigged from the
premium over/under ladder). All maths comes from meter_hedge.analyse() — the same
engine the CLI uses, so the tab and the script can never disagree.

Rendered as a function (render()) called by apps/dashboard/app.py inside st.tabs, like
the odds and edge tabs. Never calls st.set_page_config or st.stop (both would break the
sibling tabs on a shared page).
"""
from __future__ import annotations

import streamlit as st

import meter_hedge as mh

# Scoped to #meter-tab so nothing here can restyle the odds/edge tabs (their stylesheets
# share generic class names; ids beat bare classes). Dark theme, matches the edge tab.
_CSS = """
<style>
#meter-tab .mt-head{font-size:1.0rem;font-weight:700;margin:4px 0 2px;color:#e6edf3}
#meter-tab .mt-sub{font-size:.72rem;color:#7d8590;margin-bottom:10px}
#meter-tab .mt-dist{background:#0a1423;border:1px solid #1f6feb;border-radius:8px;
  padding:9px 14px;margin:8px 0;font-size:.8rem;color:#c9d1d9}
#meter-tab .mt-card{border-radius:10px;padding:11px 14px;margin:8px 0;
  background:linear-gradient(180deg,#0f2d1f55,#0d1117);border:1px solid #1a7f37}
#meter-tab .mt-card.neg{background:linear-gradient(180deg,#1c1a0055,#0d1117);border-color:#9e6a03}
#meter-tab .mt-p{font-size:1.15rem;font-weight:800;color:#3fb950}
#meter-tab .mt-p.neg{color:#d29922}
#meter-tab .mt-legs{font-size:.82rem;color:#c9d1d9;margin-top:6px;line-height:1.5}
#meter-tab .mt-curve{font-family:ui-monospace,Consolas,monospace;font-size:.72rem;
  color:#8b949e;margin-top:7px}
#meter-tab .mt-pos{color:#3fb950;font-weight:600}
#meter-tab .mt-loss{color:#f85149;font-weight:600}
#meter-tab .mt-warn{background:#3a2a00;border:1px solid #9e6a03;border-radius:8px;
  padding:10px 14px;color:#e3b341;font-size:.82rem;margin-top:8px}
</style>
"""


def _curve_html(st_struct, rmax: int) -> str:
    m = st_struct.meter
    pts = sorted(set([0, int(m.line) - 5, int(m.line), int(m.line) + 5,
                      int(m.line) + 15, rmax]))
    cells = []
    for r in pts:
        if not 0 <= r <= rmax:
            continue
        v = st_struct.combined(r)
        cls = "mt-pos" if v > 0 else "mt-loss"
        cells.append(f"{r}r <span class='{cls}'>{v:+.0f}</span>")
    return " &nbsp; ".join(cells)


def render() -> None:
    st.markdown(_CSS, unsafe_allow_html=True)
    st.markdown('<div id="meter-tab">', unsafe_allow_html=True)
    st.markdown('<div class="mt-head">📏 Meter Stacks — per-run edge finder</div>'
                '<div class="mt-sub">Enter a Peach meter position; this ranks live '
                'run-line combinations by probability of a net-positive result, priced on '
                "the market's own de-vigged run distribution.</div>",
                unsafe_allow_html=True)

    batsmen = mh.list_batsmen()
    if not batsmen:
        st.markdown('<div class="mt-warn">No batsman currently has run markets in the '
                    'live feed. When a batsman is at the crease and the run lines are up, '
                    'they appear here automatically.</div></div>', unsafe_allow_html=True)
        return

    c1, c2, c3, c4, c5 = st.columns([2, 1.3, 1.3, 1.3, 1])
    player = c1.selectbox("Batsman", batsmen, key="mt_player",
                          help="players with live run markets right now")
    side = c2.selectbox("Meter side", ["no", "yes"], key="mt_side",
                        help="no = sell his runs (win low); yes = buy (win high)")
    line = c3.number_input("Meter line", 0.0, 300.0, 26.0, 1.0, key="mt_line")
    stake = c4.number_input("₹ / run", 10.0, 100000.0, 100.0, 10.0, key="mt_stake")
    max_legs = c5.selectbox("Legs", [1, 2, 3], index=1, key="mt_legs",
                            help="binary legs to stack onto the meter")

    a = mh.analyse(player, float(line), side, float(stake),
                   int(max_legs), rmax=90, top=6)

    st.caption(f"{a.match} · {a.score} {a.overs}" if a.match else "no live match")

    if a.status == "no_ladder":
        msg = ("No premium run ladder for this batsman right now — the market has no "
               "over/under lines to derive a distribution from (he may be off strike, "
               "or the lines are suspended between deliveries).")
        if a.all_legs:
            msg += " Binary legs that DO exist: " + ", ".join(l.label for l in a.all_legs[:6])
        st.markdown(f'<div class="mt-warn">{msg}</div></div>', unsafe_allow_html=True)
        return

    b = a.baseline
    dist = ("Market run distribution (de-vigged from "
            f"{len(a.cdf)} premium lines): <b>E[runs]={a.exp_runs:.1f}</b> &nbsp; "
            + " &nbsp; ".join(f"P(&gt;{L:g})={s:.0%}" for L, s in a.cdf)
            + f"<br>80% of the mass in <b>[{a.band[0]}, {a.band[1]}]</b> runs &nbsp;·&nbsp; "
            f"naked meter: P(net+)=<b>{b.p_pos:.0%}</b> EV=₹{b.ev:+.0f} "
            f"worst ₹{b.worst:+.0f}@{b.worst_at}r")
    st.markdown(f'<div class="mt-dist">{dist}</div>', unsafe_allow_html=True)

    if a.status == "no_edge":
        st.markdown('<div class="mt-warn">No stack beats the naked meter on the current '
                    'distribution — the binary lines are priced in line with the meter, so '
                    'stacking only rearranges where you win, without adding EV. This is the '
                    'honest "no edge here right now" state; re-check as prices move.</div>'
                    '</div>', unsafe_allow_html=True)
        return

    st.markdown(f'<div class="mt-sub">Top {len(a.stacks)} stacks, ranked by P(net '
                'positive) then EV. Green cards clear the naked-meter baseline on both.'
                '</div>', unsafe_allow_html=True)

    for stt in a.stacks:
        neg = " neg" if stt.ev <= 0 else ""
        legs_html = "<br>".join(
            [f"⚓ {stt.meter.label}"] +
            [f"+ ₹{s:.0f} on {l.label}" for l, s in stt.legs])
        flag = " &nbsp;<span style='color:#d29922'>[rate assumed]</span>" if stt.rate_assumed else ""
        st.markdown(
            f'<div class="mt-card{neg}">'
            f'<span class="mt-p{neg}">P(net+) {stt.p_pos:.0%}</span> &nbsp; '
            f'EV ₹{stt.ev:+.0f} &nbsp; worst ₹{stt.worst:+.0f}@{stt.worst_at}r &nbsp; '
            f'outlay ₹{stt.outlay:.0f}{flag}'
            f'<div class="mt-legs">{legs_html}</div>'
            f'<div class="mt-curve">P&amp;L: {_curve_html(stt, a.rmax)}</div>'
            f'</div>', unsafe_allow_html=True)

    st.markdown('<div class="mt-sub" style="margin-top:10px">↻ <b>Re-entry:</b> this is '
                'the static structure. When he clears an early line, fresh binary lines '
                'open higher — add a YES then at better-conditioned odds to lift P(net+) '
                'beyond what is shown. Distribution is the market\'s own, not a forecast; '
                'ties/NR ignored; [rate assumed] legs use evens — verify on screen.</div>',
                unsafe_allow_html=True)
    st.markdown('</div>', unsafe_allow_html=True)
