"""
exec_report.py — REALISTIC sequential-execution P&L over the shadow orders. Separate from
gen_report.py (which reports detected opportunities). This one answers the execution question:

    if we actually tried to place each detected arb, what would we CASH, and what would we
    LOSE when the second leg can't be secured (legging)?

Model (stated so the numbers are auditable):
  * Policy: place the PREMIUM (decimal) leg FIRST at its detected odds — it is the fleeting,
    mispriced leg — then place the SESSION leg. We evaluate at an execution-latency checkpoint L.
  * CASHED  — the arb still holds at L: both legs secured, realised lock profit computed from
    each leg's ACTUAL odds at L when available (shadow now records them), else detected odds.
  * LEGGED  — the arb has collapsed at L: the premium leg is filled but the session leg is
    aborted. We unwind the premium leg at its then-current price (green-up P&L
    = prem_stake * (odds_placed - odds_now) / odds_now). If the premium quote was itself pulled
    (no unwind price) or the order predates per-leg capture, we book a CONSERVATIVE modelled
    loss = prem_stake * detected_edge% (assume the rich leg fully reverts). Marked "est".

Commission: REAL per-book, per-leg — the premium (decimal) leg is charged its book's premium
  rate and the session (fancy) leg its book's session rate, from apps/edge_dashboard/commission.py
  (a single editable table). Each winning outcome bears its own leg's rate; the guaranteed cashed
  P&L is the worse of the two outcomes after commission. `--commission-override R` forces one flat
  fractional rate on both legs for what-if analysis.

Run (system python, from this dir):  python exec_report.py [--latency 1.0] [--commission-override 0.02]
Writes exec_report.html + exec_orders.csv here; prints a summary.
"""
from __future__ import annotations

import argparse
import csv
import html
import json
import sys
import time
from pathlib import Path

P = Path(__file__).resolve().parent.parent            # data/processed

# Per-book commission model lives in the edge_dashboard app. Add it to the path and import.
_EDGE = P.parent.parent / "apps" / "edge_dashboard"
if str(_EDGE) not in sys.path:
    sys.path.insert(0, str(_EDGE))
import commission as comm_model                        # noqa: E402

ORDERS = P / "shadow" / "shadow_orders.jsonl"
HORIZONS = ["0.5", "1.0", "2.0", "3.0"]


def leg_commissions(o: dict, override: float | None = None) -> tuple[float, float]:
    """(premium-leg commission, session-leg commission) for one order. When `override` is set,
    force that single flat rate on both legs (what-if analysis)."""
    if override is not None:
        return override, override
    prem_book = o["legs"]["prem"]["book"]
    sess_book = o["legs"]["sess"]["book"]
    return (comm_model.commission_for(prem_book, comm_model.PREMIUM),
            comm_model.commission_for(sess_book, comm_model.SESSION))


def _load():
    if not ORDERS.exists():
        return []
    return [json.loads(l) for l in ORDERS.read_text(encoding="utf-8").splitlines() if l.strip()]


def evaluate(o: dict, L: str, override: float | None = None) -> dict | None:
    """Realised outcome of one order at latency checkpoint L, net of PER-LEG commission (the
    premium leg is charged its book's premium rate, the session leg its book's session rate;
    see commission.py). `override` forces a single flat rate on both legs. None if not checked
    at L."""
    if L not in o.get("surv", {}):
        return None
    comm_prem, comm_sess = leg_commissions(o, override)
    prem0 = o["legs"]["prem"]["odds"]
    sess0 = o["legs"]["sess"]["odds"]
    ps = o["stake"]["prem"]
    total = o["stake"]["total"]
    legs = o.get("legs_now", {}).get(L, {})
    edge_L = o["surv"].get(L)

    if edge_L is not None:                              # ── CASHED ──
        d1 = legs.get("prem") or prem0
        d2 = legs.get("sess") or sess0
        inv = 1.0 / d1 + 1.0 / d2
        ret = total / inv
        s1, s2 = ret / d1, ret / d2                    # stakes that equalise the return
        # exactly one leg wins; commission bites the WINNING leg's profit at THAT book's rate.
        # The GUARANTEED amount after commission is the worse of the two outcomes.
        prof_prem_wins = (ret - s1) * (1.0 - comm_prem) - s2
        prof_sess_wins = (ret - s2) * (1.0 - comm_sess) - s1
        measured = bool(legs.get("prem") and legs.get("sess"))
        return {"outcome": "cashed", "pnl": round(min(prof_prem_wins, prof_sess_wins), 2),
                "gross": round(ret - total, 2),
                "basis": "measured" if measured else "quoted",
                "unwind": None, "edge_L": edge_L}

    # ── LEGGED — premium filled, session aborted, unwind the premium leg ──
    prem_now = legs.get("prem")
    if prem_now:
        g = ps * (prem0 - prem_now) / prem_now          # green-up on the held leg
        pnl = g * (1.0 - comm_prem) if g > 0 else g     # premium-book commission on a winning unwind
        return {"outcome": "legged", "pnl": round(pnl, 2), "gross": round(g, 2),
                "basis": "measured", "unwind": prem_now, "edge_L": None}
    # no unwind price available (quote pulled, or legacy order): conservative modelled loss
    pnl = -ps * (o.get("detected_edge", 0.0) / 100.0)
    return {"outcome": "legged", "pnl": round(pnl, 2), "gross": round(pnl, 2), "basis": "est",
            "unwind": None, "edge_L": None}


def size_scale(o: dict) -> float | None:
    """Fraction of the logged stake the arb can ACTUALLY be filled to, given each leg's published
    fillable cap (shadow legs carry .size from the live size feed). The binding leg wins:

        scale = min(1, prem_size/prem_stake, sess_size/sess_stake)

    None when max_fillable is None (i.e. a leg publishes no size) -> caller falls back to the flat
    stake and counts the arb as UNSIZED. A scale < 1 means the flat-stake P&L overstates reality."""
    if o.get("max_fillable") is None:                   # set only when BOTH legs published a size
        return None
    ps = o["stake"].get("prem") or 0.0
    ss = o["stake"].get("sess") or 0.0
    pz = o["legs"]["prem"].get("size")
    sz = o["legs"]["sess"].get("size")
    scale = 1.0
    if pz is not None and ps > 0:
        scale = min(scale, float(pz) / ps)
    if sz is not None and ss > 0:
        scale = min(scale, float(sz) / ss)
    return max(0.0, min(1.0, scale))


def summarize(orders, L, override=None):
    rows = []
    for o in orders:
        ev = evaluate(o, L, override)
        if ev:
            rows.append((o, ev))
    n = len(rows)
    cashed = [r for r in rows if r[1]["outcome"] == "cashed"]
    legged = [r for r in rows if r[1]["outcome"] == "legged"]
    cash_pnl = sum(r[1]["pnl"] for r in cashed)
    legg_pnl = sum(r[1]["pnl"] for r in legged)
    legg_loss = sum(r[1]["pnl"] for r in legged if r[1]["pnl"] < 0)
    est = sum(1 for r in legged if r[1]["basis"] == "est")
    stake_at_risk = sum(r[0]["stake"]["prem"] for r in rows)
    # REALIZABLE split: high-edge (>=8%) cashed arbs are liquidity-suspect (momentary premium-book
    # lags whose premium leg publishes no fillable size), so they are likely NOT executable at size.
    # net_fillable strips them out — the honest bottom line on realistically-fillable arbs.
    HI = 8.0
    hi = [r for r in cashed if abs(float(r[0].get("detected_edge", 0.0))) >= HI]
    hi_pnl = sum(r[1]["pnl"] for r in hi)
    # liquidity coverage: how many attempts carry a KNOWN fillable size (both legs published one).
    # 0 => the net figures assume fills we cannot yet confirm (the last open question).
    size_known = sum(1 for r in rows if r[0].get("max_fillable") is not None)

    # ── REALIZABLE-AT-SIZE net ────────────────────────────────────────────────
    # Re-price each CASHED arb to what its published liquidity actually supports: scale its P&L by
    # size_scale() (min over legs of cap/stake). Where a leg publishes no size (scale None) we can't
    # prove a fill, so we FALL BACK to the flat-stake P&L and count the arb as UNSIZED. Legging P&L
    # is left at flat stake (conservative: it only ever shrinks a loss, never inflates profit).
    cash_pnl_sized = 0.0          # cashed P&L after sizing (sized rows scaled, unsized at flat)
    sized_n = 0                   # cashed rows we could actually size
    scales = []                   # observed fill fractions (< 1 == capacity-limited)
    for o, ev in cashed:
        sc = size_scale(o)
        if sc is None:
            cash_pnl_sized += ev["pnl"]                 # unsized -> flat fallback (current behaviour)
        else:
            cash_pnl_sized += ev["pnl"] * sc
            sized_n += 1
            scales.append(sc)
    net_at_size = cash_pnl_sized + legg_pnl
    med_scale = round(sorted(scales)[len(scales) // 2], 3) if scales else None
    capped_n = sum(1 for s in scales if s < 0.999)      # arbs where liquidity actually binds
    return {"L": L, "n": n, "cashed": len(cashed), "legged": len(legged),
            "size_known": size_known,
            "cash_rate": round(len(cashed) / n * 100, 1) if n else None,
            "cash_pnl": round(cash_pnl, 2), "legg_pnl": round(legg_pnl, 2),
            "legg_loss": round(legg_loss, 2), "net": round(cash_pnl + legg_pnl, 2),
            "hi_edge_n": len(hi), "hi_edge_pnl": round(hi_pnl, 2),
            "net_fillable": round(cash_pnl - hi_pnl + legg_pnl, 2),
            "cash_pnl_at_size": round(cash_pnl_sized, 2), "net_at_size": round(net_at_size, 2),
            "sized_n": sized_n, "unsized_n": len(cashed) - sized_n,
            "capped_n": capped_n, "med_scale": med_scale,
            "leg1_stake_total": round(stake_at_risk, 2), "est_legged": est, "rows": rows}


def hh(t):
    return time.strftime("%H:%M:%S", time.localtime(t))


def e(x):
    return html.escape(str(x))


def build_html(orders, L, all_s, comm_desc, override=None):
    s = next(x for x in all_s if x["L"] == L)
    gen = time.strftime("%d %b %Y, %H:%M")
    matches = sorted({o["match"] for o in orders if o.get("match")})
    net = s["net"]
    net_cls = "pos" if net >= 0 else "neg"

    # commission summary — per-book rates actually applied, with their provenance
    if override is not None:
        comm_meta = f"flat override <b>{override*100:.1f}%</b> (what-if, both legs)"
        comm_foot = f"a flat <b>{override*100:.1f}%</b> override commission on both legs"
        comm_rows_html = (f"<tr><td>ALL (override)</td><td>both</td>"
                          f"<td class=num>{override*100:.2f}%</td>"
                          f"<td>forced flat what-if rate</td></tr>")
    else:
        parts = "".join(f"{e(c['book'])} {e(c['market_type'])} <b>{c['pct']:.1f}%</b>"
                        for c in comm_desc)
        comm_meta = "per-book commission (" + " · ".join(
            f"{e(c['book'])}/{e(c['market_type'])} {c['pct']:.1f}%" for c in comm_desc) + ")"
        comm_foot = ("<b>per-book commission</b> — each winning leg charged its own book/market "
                     "rate (see table above), not one flat rate")
        comm_rows_html = "".join(
            f"<tr><td>{e(c['book'])}</td><td>{e(c['market_type'])}</td>"
            f"<td class=num>{c['pct']:.2f}%</td><td class=src>{e(c['source'])}</td></tr>"
            for c in comm_desc)

    # per-latency sensitivity table
    hz_rows = ""
    for x in all_s:
        cls = "pos" if x["net"] >= 0 else "neg"
        hz_rows += (f"<tr{' class=hl' if x['L']==L else ''}><td class=num>{x['L']}s</td>"
                    f"<td class=num>{x['n']}</td><td class=num>{x['cashed']}</td>"
                    f"<td class=num>{x['legged']}</td><td class=num>{x['cash_rate']}%</td>"
                    f"<td class='num pos'>+{x['cash_pnl']:.0f}</td>"
                    f"<td class='num neg'>{x['legg_pnl']:.0f}</td>"
                    f"<td class='num {cls}'>{x['net']:+.0f}</td></tr>")

    # per-order detail
    det = ""
    for o, ev in sorted(s["rows"], key=lambda r: r[0]["t0"]):
        oc = ev["outcome"]
        pcls = "pos" if ev["pnl"] >= 0 else "neg"
        pl, sl = o["legs"]["prem"], o["legs"]["sess"]
        unwind = f"@ {ev['unwind']:.2f}" if ev["unwind"] else ("est" if oc == "legged" else "")
        det += f"""<tr>
          <td class=num>{hh(o['t0'])}</td>
          <td class=mtag>{e(o['match'].split(' v ')[0][:3]).upper()}</td>
          <td class=mkt>{e(o['event'])}</td>
          <td class=num>{o['detected_edge']:+.2f}%</td>
          <td><span class="pill pill-{oc}">{oc.upper()}</span></td>
          <td class=leg>{e(pl['book'])} {e(pl['side'])} {pl['line']:g}@{pl['odds']:.2f}</td>
          <td class=leg>{e(sl['book'])} {e(sl['side'])} {sl['line']:g}@{sl['odds']:.2f}</td>
          <td class=num>{e(unwind)}</td>
          <td class="num {pcls}">{ev['pnl']:+.1f}</td>
        </tr>"""

    fcls = "pos" if s["net_fillable"] >= 0 else "neg"
    fmsg = ("still positive after removing the unfillable spikes"
            if s["net_fillable"] >= 0 else
            "NEGATIVE — the headline profit is a liquidity mirage from a few unfillable spikes")
    # REALIZABLE-AT-SIZE line — only meaningful once shadow orders carry live leg sizes
    if s["sized_n"]:
        scls = "pos" if s["net_at_size"] >= 0 else "neg"
        ms = f"{s['med_scale']*100:.0f}%" if s['med_scale'] is not None else "—"
        sized_html = (f'<p><b>Realizable at size:</b> re-pricing each cashed arb to the liquidity its '
                      f'legs actually publish (SkyExch fancy / TomExch dabba caps from the live size '
                      f'feed), the net becomes <b class={scls}>{s["net_at_size"]:+.0f}</b> '
                      f'(cashed sized to caps = +{s["cash_pnl_at_size"]:.0f}). '
                      f'{s["sized_n"]} of {s["cashed"]} cashed arbs could be sized, of which '
                      f'<b>{s["capped_n"]}</b> were liquidity-capped (median fill {ms}); '
                      f'the remaining {s["unsized_n"]} publish no size on some leg and stay at flat stake.</p>')
    else:
        sized_html = ('<p><b>Realizable at size:</b> no cashed arb yet carries a published size on '
                      '<i>both</i> legs, so the size-fed net equals the flat-stake net for now. '
                      'The live size feed (size_feed.py) is running; restart shadow_exec so new orders '
                      'capture leg caps, and this figure will diverge from the flat net.</p>')
    body = f"""<div class=wrap>
  <header>
    <div class=eyebrow>Execution P&amp;L · sequential placement · shadow-simulated</div>
    <h1>Arbitrage Execution Report</h1>
    <p class=sub>{e(' · '.join(matches)) or '—'}</p>
    <p class=meta>Modelled at execution latency <b>{L}s</b> · {comm_meta} · stake {int(orders[0]['stake']['total']) if orders else '—'} per arb · generated {gen}</p>
  </header>

  <section class=kpis>
    <div class=kpi><div class=k-n>{s['n']}</div><div class=k-l>arbs placed (attempted)</div></div>
    <div class=kpi><div class="k-n pos">{s['cashed']}</div><div class=k-l>cashed (both legs) · {s['cash_rate']}%</div></div>
    <div class=kpi><div class="k-n neg">{s['legged']}</div><div class=k-l>legged (2nd leg lost)</div></div>
    <div class=kpi><div class="k-n pos">+{s['cash_pnl']:.0f}</div><div class=k-l>profit from cashed</div></div>
    <div class=kpi><div class="k-n neg">{s['legg_loss']:.0f}</div><div class=k-l>legging losses</div></div>
    <div class="kpi hl"><div class="k-n {net_cls}">{net:+.0f}</div><div class=k-l>NET realised P&amp;L</div></div>
  </section>

  <section class=note style="border-left-color:var(--neg)">
    <h2>Realizable reality check</h2>
    <p>Of the {s['cashed']} cashed arbs, <b>{s['hi_edge_n']}</b> are high-edge (&ge;8%) — momentary
    premium-book lags whose premium leg publishes <b>no fillable size</b>, so they are likely NOT
    executable at stake. They alone contribute <b class=pos>+{s['hi_edge_pnl']:.0f}</b>. Strip them out and
    the net on realistically-fillable arbs is <b class={fcls}>{s['net_fillable']:+.0f}</b> — {fmsg}.</p>
    {sized_html}
  </section>

  <section class=note>
    <h2>How this is modelled</h2>
    <p>We place the <b>premium (decimal) leg first</b> — it is the fleeting, mispriced side — then the
    session leg. At <b>{L}s</b> (the modelled detect&#8594;placed latency) the arb either still holds
    (<b>cashed</b> — both legs secured, lock profit realised) or has collapsed (<b>legged</b> — the
    premium leg is filled but the session leg is aborted and the premium leg is <b>unwound</b> at its
    then-current price). Legging P&amp;L is the green-up on the held leg,
    <code>stake&nbsp;&times;&nbsp;(placed&minus;now)/now</code> — a small <i>gain</i> if the rich leg
    reverted in our favour, a <b>loss</b> if it drifted against us. Rows marked <b>est</b> had no live
    unwind price (quote pulled or captured before per-leg logging) and book a conservative modelled loss.
    {f'<b>{s["est_legged"]} of {s["legged"]} legged rows are estimated</b> — they firm up as new shadow data lands.' if s['legged'] else ''}
    Capital fielded on the first leg across all attempts: {s['leg1_stake_total']:.0f}.</p>
  </section>

  <section>
    <h2>Commission applied <span class=count>per book &amp; market type</span></h2>
    <div class=scroll><table>
      <thead><tr><th>Book</th><th>Market</th><th>Rate</th><th>Source / basis</th></tr></thead>
      <tbody>{comm_rows_html}</tbody>
    </table></div>
    <p class=commnote>Each winning leg is charged its own book's rate on that leg's profit; the
    guaranteed cashed P&amp;L is the worse of the two win-outcomes after commission. The repo held
    <b>no authoritative per-book rates</b> — premium/decimal legs are modelled at 0% and
    session/fancy legs at the project-convention 2%; edit <code>apps/edge_dashboard/commission.py</code>
    when real terms are known.</p>
  </section>

  <section>
    <h2>Latency sensitivity <span class=count>how speed changes the result</span></h2>
    <div class=scroll><table>
      <thead><tr><th>Latency</th><th>Placed</th><th>Cashed</th><th>Legged</th><th>Cash rate</th>
        <th>Cash P&amp;L</th><th>Legging P&amp;L</th><th>Net</th></tr></thead>
      <tbody>{hz_rows}</tbody>
    </table></div>
  </section>

  <section>
    <h2>Every attempt <span class=count>{s['n']}</span></h2>
    <div class="scroll tall"><table class=dense>
      <thead><tr><th>Time</th><th>Match</th><th>Market</th><th>Det. edge</th><th>Outcome</th>
        <th>Premium leg (1st)</th><th>Session leg (2nd)</th><th>Unwind</th><th>P&amp;L</th></tr></thead>
      <tbody>{det}</tbody>
    </table></div>
  </section>

  <footer>
    <p><b>Reading it.</b> Net P&amp;L is realised money after unwinding failed legs — not the modelled
    lock of the opportunities report. A negative net at low latency with a positive net at higher latency
    means speed is your constraint; a negative net everywhere means the detected edges do not survive real
    execution. P&amp;L is net of {comm_foot} but
    still ignores <b>session stake caps</b> — the profit assumes full fills on liquidity-limited markets, so
    treat it as an optimistic-on-size, realistic-on-price figure, not a settled P&amp;L statement.</p>
  </footer>
</div>"""

    css = """
:root{--pg:#f6f7f8;--cd:#fff;--ink:#161a1d;--sf:#5b6569;--ft:#8a9296;--ln:#e2e6e9;--pos:#0e7a4c;--neg:#b1362a;--hl:#eef4f1}
@media(prefers-color-scheme:dark){:root{--pg:#0d0f11;--cd:#161a1d;--ink:#e8ecee;--sf:#9aa2a6;--ft:#6b7377;--ln:#252b2f;--pos:#45c98d;--neg:#e0745c;--hl:#13201a}}
:root[data-theme=light]{--pg:#f6f7f8;--cd:#fff;--ink:#161a1d;--sf:#5b6569;--ft:#8a9296;--ln:#e2e6e9;--pos:#0e7a4c;--neg:#b1362a;--hl:#eef4f1}
:root[data-theme=dark]{--pg:#0d0f11;--cd:#161a1d;--ink:#e8ecee;--sf:#9aa2a6;--ft:#6b7377;--ln:#252b2f;--pos:#45c98d;--neg:#e0745c;--hl:#13201a}
*{box-sizing:border-box}body{margin:0;background:var(--pg);color:var(--ink);font-family:system-ui,-apple-system,"Segoe UI",Roboto,sans-serif;line-height:1.5}
.num{font-variant-numeric:tabular-nums;font-family:ui-monospace,Consolas,monospace}
.wrap{max-width:1080px;margin:0 auto;padding:48px 24px 72px}
header{border-bottom:2px solid var(--ink);padding-bottom:18px;margin-bottom:28px}
.eyebrow{font-size:.7rem;letter-spacing:.13em;text-transform:uppercase;color:var(--pos);font-weight:600}
h1{font-family:Georgia,serif;font-size:2.3rem;margin:.3em 0 .1em;letter-spacing:-.01em}
.sub{font-family:Georgia,serif;color:var(--sf);font-size:1.1rem;margin:.1em 0}
.meta{font-size:.8rem;color:var(--ft)}
.kpis{display:grid;grid-template-columns:repeat(6,1fr);gap:1px;background:var(--ln);border:1px solid var(--ln);border-radius:10px;overflow:hidden;margin-bottom:30px}
.kpi{background:var(--cd);padding:16px 14px}.kpi.hl{background:var(--hl)}
.k-n{font-size:1.55rem;font-weight:650;letter-spacing:-.02em}.k-l{font-size:.72rem;color:var(--sf);margin-top:3px}
.pos{color:var(--pos)}.neg{color:var(--neg)}
section{margin-bottom:34px}h2{font-family:Georgia,serif;font-size:1.25rem;display:flex;gap:10px;align-items:baseline;margin:0 0 12px}
.count{font-size:.72rem;font-weight:600;color:var(--sf);font-family:ui-monospace,monospace}
.note{background:var(--cd);border:1px solid var(--ln);border-left:3px solid var(--pos);border-radius:8px;padding:18px 22px}
.note p{font-size:.88rem;color:var(--sf);margin:.4em 0;max-width:82ch}.note b{color:var(--ink)}
.commnote{font-size:.8rem;color:var(--sf);margin:.7em 0 0;max-width:84ch}.commnote b{color:var(--ink)}
.commnote code{font-family:ui-monospace,monospace;background:var(--cd);padding:1px 5px;border-radius:4px;color:var(--ink)}
.src{color:var(--ft);font-size:.78rem;white-space:normal}
.note code{font-family:ui-monospace,monospace;background:var(--pg);padding:1px 5px;border-radius:4px;color:var(--ink)}
.scroll{overflow-x:auto;border:1px solid var(--ln);border-radius:10px;background:var(--cd)}.scroll.tall{max-height:520px;overflow-y:auto}
table{width:100%;border-collapse:collapse;font-size:.85rem}
thead th{position:sticky;top:0;background:var(--cd);text-align:left;font-size:.68rem;text-transform:uppercase;letter-spacing:.05em;color:var(--ft);font-weight:600;padding:10px 12px;border-bottom:1px solid var(--ln);white-space:nowrap}
tbody td{padding:8px 12px;border-bottom:1px solid var(--ln);white-space:nowrap}tbody tr:hover{background:var(--hl)}
tr.hl{background:var(--hl)}.dense td{padding:6px 12px}
.mkt{font-weight:500}.leg{color:var(--sf);font-size:.8rem}.mtag{font-family:ui-monospace,monospace;font-size:.7rem;color:var(--ft)}
.pill{font-size:.68rem;font-weight:700;letter-spacing:.04em;padding:3px 9px;border-radius:5px}
.pill-cashed{background:var(--pos);color:#fff}.pill-legged{background:var(--neg);color:#fff}
footer{border-top:1px solid var(--ln);padding-top:18px}footer p{font-size:.79rem;color:var(--sf);max-width:84ch}footer b{color:var(--ink)}
@media(max-width:760px){.kpis{grid-template-columns:repeat(2,1fr)}h1{font-size:1.8rem}}
"""
    return f"<title>Arbitrage Execution Report</title>\n<style>{css}</style>\n{body}"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--latency", default="1.0", help="execution-latency checkpoint (0.5/1.0/2.0/3.0)")
    ap.add_argument("--commission-override", type=float, default=None,
                    help="what-if: force ONE flat fractional rate on both legs (0.02 = 2%%). "
                         "Omit to use the real per-book model in commission.py.")
    args = ap.parse_args()
    L = args.latency if args.latency in HORIZONS else "1.0"
    override = args.commission_override

    orders = _load()
    if not orders:
        print(f"[exec_report] no shadow orders yet at {ORDERS}")
        return
    all_s = [summarize(orders, h, override) for h in HORIZONS]

    # per-book/market rates actually in play (for the report header, note, and console)
    used_pairs = ([(o["legs"]["prem"]["book"], comm_model.PREMIUM) for o in orders]
                  + [(o["legs"]["sess"]["book"], comm_model.SESSION) for o in orders])
    comm_desc = comm_model.describe(used_pairs)

    # CSV detail at the chosen latency
    with (P / "report" / "exec_orders.csv").open("w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["time", "match", "event", "detected_edge", "latency_s", "outcome",
                    "pnl", "basis", "prem_book", "prem_side", "prem_line", "prem_odds",
                    "sess_book", "sess_side", "sess_line", "sess_odds", "unwind_odds"])
        for o in orders:
            ev = evaluate(o, L, override)
            if not ev:
                continue
            pl, sl = o["legs"]["prem"], o["legs"]["sess"]
            w.writerow([time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(o["t0"])), o["match"],
                        o["event"], o["detected_edge"], L, ev["outcome"], ev["pnl"], ev["basis"],
                        pl["book"], pl["side"], pl["line"], pl["odds"],
                        sl["book"], sl["side"], sl["line"], sl["odds"], ev["unwind"] or ""])

    (P / "report" / "exec_report.html").write_text(
        build_html(orders, L, all_s, comm_desc, override), encoding="utf-8")

    if override is not None:
        comm_line = f"commission: FLAT OVERRIDE {override*100:.1f}% (both legs, what-if)"
    else:
        comm_line = "commission (per-book): " + ", ".join(
            f"{c['book']}/{c['market_type']} {c['pct']:.1f}%" for c in comm_desc)
    print(f"[exec_report] {len(orders)} shadow orders  ->  exec_report.html + exec_orders.csv")
    print(f"  {comm_line}")
    print(f"  {'lat':>4} {'placed':>7} {'cashed':>7} {'legged':>7} {'cash%':>6} "
          f"{'cashPnL':>8} {'legPnL':>8} {'net':>7}")
    for x in all_s:
        print(f"  {x['L']:>4} {x['n']:>7} {x['cashed']:>7} {x['legged']:>7} "
              f"{str(x['cash_rate'])+'%':>6} {x['cash_pnl']:>+8.1f} {x['legg_pnl']:>+8.1f} {x['net']:>+7.1f}")
    sL = next(x for x in all_s if x["L"] == L)
    print(f"  @ {L}s: NET {sL['net']:+.1f}  (cashed {sL['cashed']} = +{sL['cash_pnl']:.1f}, "
          f"legged {sL['legged']} = {sL['legg_pnl']:+.1f}, of which {sL['est_legged']} estimated)")
    print(f"  REALIZABLE @ {L}s: {sL['hi_edge_n']} high-edge(>=8%, liquidity-suspect) = "
          f"+{sL['hi_edge_pnl']:.1f}  ->  NET EXCLUDING them = {sL['net_fillable']:+.1f}  "
          f"{'(still positive)' if sL['net_fillable']>=0 else '(NEGATIVE — profit is a liquidity mirage)'}")
    print(f"  SIZE COVERAGE: {sL['size_known']}/{sL['n']} arbs carry a known fillable size — "
          f"{'liquidity measurable' if sL['size_known'] else 'liquidity STILL UNCONFIRMED (net assumes fills not yet proven)'}")
    if sL['sized_n']:
        ms = f"{sL['med_scale']*100:.0f}%" if sL['med_scale'] is not None else "—"
        print(f"  REALIZABLE-AT-SIZE @ {L}s: NET {sL['net_at_size']:+.1f}  "
              f"(cashed sized to real caps = +{sL['cash_pnl_at_size']:.1f}; "
              f"{sL['sized_n']} of {sL['cashed']} cashed sized, {sL['capped_n']} liquidity-capped, "
              f"median fill {ms}; {sL['unsized_n']} unsized at flat stake)")
    else:
        print(f"  REALIZABLE-AT-SIZE @ {L}s: no cashed arb yet carries both leg sizes — "
              f"restart shadow_exec (matcher now wired) to begin size capture; net_at_size == flat net.")


if __name__ == "__main__":
    main()
