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

# Thresholds that decide whether a missing quote is EVIDENCE or IGNORANCE. Imported from the
# modules that own them so the writer and the reader cannot drift apart; the fallbacks keep this
# script runnable standalone.
try:
    from live_bridge import BOOK_FRESH_S               # noqa: E402  book has stopped extracting
except Exception:                                      # pragma: no cover
    BOOK_FRESH_S = 10
try:
    from shadow_exec import LEG_GONE_S                 # noqa: E402  leg absent long enough to be real
except Exception:                                      # pragma: no cover
    LEG_GONE_S = 1.0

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


def _load(include_legacy: bool = False):
    """Load shadow orders, EXCLUDING the pre-dedup (v1) log by default.

    v1 orders were written before shadow_exec deduped continuously-present arbs: a standing
    quote pair was re-logged every ~3.35s and each copy carries the full P&L, so summing them
    multiplies the result by however many times each arb happened to be re-counted (measured:
    281 rows for 48 distinct arbs). They are not a larger sample of the same thing — they are
    the same thing counted repeatedly. Abandoned orders (feed died mid-flight) are dropped too:
    they were never checked at every horizon."""
    if not ORDERS.exists():
        return [], 0
    allo = [json.loads(l) for l in ORDERS.read_text(encoding="utf-8").splitlines() if l.strip()]
    legacy = [o for o in allo if o.get("v", 1) < 2]
    if include_legacy:
        return [o for o in allo if not o.get("abandoned")], len(legacy)
    keep = [o for o in allo if o.get("v", 1) >= 2 and not o.get("abandoned")]
    return keep, len(legacy)


def evaluate(o: dict, L: str, override: float | None = None,
             naked: str = "worst") -> dict | None:
    """Realised outcome of one order at latency checkpoint L, net of PER-LEG commission (the
    premium leg is charged its book's premium rate, the session leg its book's session rate;
    see commission.py). `override` forces a single flat rate on both legs. None if not checked
    at L.

    `naked` controls the un-exitable legged case (no opposite quote):
      "worst" (default) — you hold the leg to settlement and can lose the FULL stake.
      "est"             — legacy: loss = stake * detected_edge%. Optimistic; kept for comparison.
    """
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
        # SEQUENTIAL, as the stated policy says: the premium leg was placed FIRST, at its
        # DETECTED odds (prem0) — that price is already struck and cannot be re-chosen. Only the
        # session leg is placed at time L. Re-splitting BOTH legs at their L-time prices (the
        # old behaviour) is hindsight-optimal sizing: it silently lets the premium leg drift
        # richer and books the gain.
        d1 = prem0
        d2 = legs.get("sess")
        measured = d2 is not None
        if d2 is None:                                 # legacy order: no per-leg capture
            d2 = sess0
        s1 = ps                                        # premium stake, committed at detection
        ret = s1 * d1                                  # return if the premium leg wins
        s2 = ret / d2                                  # session stake that equalises the return
        outlay = s1 + s2
        # exactly one leg wins; commission bites the WINNING leg's profit at THAT book's rate.
        # The GUARANTEED amount after commission is the worse of the two outcomes.
        prof_prem_wins = (ret - s1) * (1.0 - comm_prem) - s2
        prof_sess_wins = (ret - s2) * (1.0 - comm_sess) - s1
        return {"outcome": "cashed", "pnl": round(min(prof_prem_wins, prof_sess_wins), 2),
                "gross": round(ret - outlay, 2),
                "basis": "measured" if measured else "quoted",
                "outlay": round(outlay, 2),
                "unwind": None, "edge_L": edge_L}

    # ── LEGGED — premium filled, session aborted, unwind the premium leg ──
    # To exit a stranded premium BACK bet you must BACK THE OPPOSITE SIDE at the book's own
    # quote. Unwinding at the same-side price (the old behaviour) assumes a zero spread and
    # therefore books a loss of ~0 whenever the quote hasn't moved — which is why legging
    # looked free. The opposite-side price carries the book's margin, and that margin IS the
    # cost of being legged.
    opp = legs.get("prem_opp")
    if opp and opp > 1.0:
        # Stake o2 on the opposite side to equalise payout across both outcomes:
        #   original side wins -> s1*d1 - s1 - o2 ;  opposite wins -> o2*opp - s1 - o2
        # Choose o2 = s1*d1/opp so both outcomes pay the same; that common value is the P&L.
        o2 = ps * prem0 / opp
        pnl = ps * prem0 - ps - o2                     # identical under either outcome
        if pnl > 0:
            pnl *= (1.0 - comm_prem)
        return {"outcome": "legged", "pnl": round(pnl, 2), "gross": round(pnl, 2),
                "basis": "measured", "unwind": opp, "edge_L": None}
    # No opposite quote. Before charging the full stake, ask WHY it is missing — the answer
    # decides whether this is a proven loss or simply an unobserved price.
    #
    #   market really closed  -> naked hold to settlement, the full stake is at risk. Real.
    #   cell blinked          -> the producer omits cells it failed to scrape, so a quote can
    #                            vanish for one snapshot on a book that is extracting fine. The
    #                            exit price existed; we just did not see it.
    #   book died             -> nothing from that book is being scraped; we know nothing at all.
    #
    # Charging the last two -ps converts IGNORANCE into a measured loss, and one such row is
    # enough to swallow a whole session's cashed P&L. They are excluded from net (pnl None) and
    # surfaced separately so the blind spot stays visible instead of masquerading as a result.
    gone = legs.get("prem_gone_s")
    b_age = legs.get("prem_book_age")
    if gone is None:                                   # pre-LEG_GONE_S order: no presence data
        return {"outcome": "legged", "pnl": None, "gross": None, "basis": "unmeasured-legacy",
                "unwind": None, "edge_L": None}
    if b_age is not None and b_age >= BOOK_FRESH_S:
        return {"outcome": "legged", "pnl": None, "gross": None, "basis": "unmeasured-dead-book",
                "unwind": None, "edge_L": None}
    if gone < LEG_GONE_S:
        return {"outcome": "legged", "pnl": None, "gross": None, "basis": "unmeasured-blink",
                "unwind": None, "edge_L": None}
    if naked == "worst":
        pnl = -ps
        basis = "naked-worst"
    else:                                              # legacy behaviour, for comparison only
        pnl = -ps * (o.get("detected_edge", 0.0) / 100.0)
        basis = "est"
    return {"outcome": "legged", "pnl": round(pnl, 2), "gross": round(pnl, 2), "basis": basis,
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


def summarize(orders, L, override=None, naked="worst"):
    rows = []
    for o in orders:
        ev = evaluate(o, L, override, naked)
        if ev:
            rows.append((o, ev))
    n = len(rows)
    cashed = [r for r in rows if r[1]["outcome"] == "cashed"]
    all_legged = [r for r in rows if r[1]["outcome"] == "legged"]
    # A legged row with pnl None is one whose exit price was never observed (blink / dead book /
    # legacy). It is a hole in the data, not a loss. Keep it out of every total and count it.
    legged = [r for r in all_legged if r[1]["pnl"] is not None]
    unmeasured = [r for r in all_legged if r[1]["pnl"] is None]
    cash_pnl = sum(r[1]["pnl"] for r in cashed)
    legg_pnl = sum(r[1]["pnl"] for r in legged)
    legg_loss = sum(r[1]["pnl"] for r in legged if r[1]["pnl"] < 0)
    est = sum(1 for r in legged if r[1]["basis"] == "est")
    # worst case if EVERY unmeasured leg turns out to be a genuine naked hold: the bound the net
    # would collapse to. Printed alongside the net so the exposure is never invisible.
    unmeasured_worst = -sum(r[0]["stake"]["prem"] for r in unmeasured)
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
    # size_scale() (min over legs of cap/stake).
    #
    # Where a leg publishes NO size we cannot prove a fill of ANY amount. The old code fell back
    # to the flat-stake P&L — i.e. it silently assumed a FULL fill — which is how "median fill
    # 100%, 0 capped" was produced from a log in which almost no order had both legs sized. An
    # unsized arb is EXCLUDED from net_at_size and reported separately. net_at_size is therefore
    # the net over arbs we can actually prove fillable, and `unsized_n` is the size of the
    # blind spot. Legging P&L is left at flat stake (conservative: it only shrinks a loss).
    # net_at_size must be a net over ONE consistent subset — the orders whose legs both publish a
    # size — counting BOTH their cashed and their legged outcomes. Adding sized cashed P&L to the
    # legging losses of unsized orders (an earlier form of this) mixes populations: if a leg's size
    # is unknown you cannot prove you filled leg 1 either, so that order's legging loss is no more
    # substantiated than its profit.
    cash_pnl_sized = 0.0          # cashed P&L over PROVABLY-FILLABLE rows only
    cash_pnl_unsized = 0.0        # cashed P&L we cannot substantiate (reported, never added)
    legg_pnl_sized = 0.0          # legging P&L over those SAME provably-fillable rows
    sized_n = 0                   # cashed rows we could actually size
    scales = []                   # observed fill fractions (< 1 == capacity-limited)
    for o, ev in cashed:
        sc = size_scale(o)
        if sc is None:
            cash_pnl_unsized += ev["pnl"]              # UNPROVEN — excluded from net_at_size
        else:
            cash_pnl_sized += ev["pnl"] * sc
            sized_n += 1
            scales.append(sc)
    for o, ev in legged:
        sc = size_scale(o)
        if sc is not None:
            legg_pnl_sized += ev["pnl"] * sc
    net_at_size = cash_pnl_sized + legg_pnl_sized
    med_scale = round(sorted(scales)[len(scales) // 2], 3) if scales else None
    capped_n = sum(1 for s in scales if s < 0.999)      # arbs where liquidity actually binds
    return {"L": L, "n": n, "cashed": len(cashed), "legged": len(legged),
            "unmeasured_n": len(unmeasured),
            "unmeasured_worst": round(unmeasured_worst, 2),
            "size_known": size_known,
            "cash_rate": round(len(cashed) / n * 100, 1) if n else None,
            "cash_pnl": round(cash_pnl, 2), "legg_pnl": round(legg_pnl, 2),
            "legg_loss": round(legg_loss, 2), "net": round(cash_pnl + legg_pnl, 2),
            "hi_edge_n": len(hi), "hi_edge_pnl": round(hi_pnl, 2),
            "net_fillable": round(cash_pnl - hi_pnl + legg_pnl, 2),
            "cash_pnl_at_size": round(cash_pnl_sized, 2), "net_at_size": round(net_at_size, 2),
            "cash_pnl_unsized": round(cash_pnl_unsized, 2),
            "legg_pnl_at_size": round(legg_pnl_sized, 2),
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
        # pnl None = exit price never observed. Render it as "?" rather than a number: an
        # unmeasured row must not read as a break-even one.
        _p = ev["pnl"]
        pcls = "unk" if _p is None else ("pos" if _p >= 0 else "neg")
        pnl_txt = "?" if _p is None else f"{_p:+.1f}"
        pl, sl = o["legs"]["prem"], o["legs"]["sess"]
        unwind = (f"@ {ev['unwind']:.2f}" if ev["unwind"]
                  else (ev["basis"] if oc == "legged" else ""))
        det += f"""<tr>
          <td class=num>{hh(o['t0'])}</td>
          <td class=mtag>{e(o['match'].split(' v ')[0][:3]).upper()}</td>
          <td class=mkt>{e(o['event'])}</td>
          <td class=num>{o['detected_edge']:+.2f}%</td>
          <td><span class="pill pill-{oc}">{oc.upper()}</span></td>
          <td class=leg>{e(pl['book'])} {e(pl['side'])} {pl['line']:g}@{pl['odds']:.2f}</td>
          <td class=leg>{e(sl['book'])} {e(sl['side'])} {sl['line']:g}@{sl['odds']:.2f}</td>
          <td class=num>{e(unwind)}</td>
          <td class="num {pcls}">{pnl_txt}</td>
        </tr>"""

    fcls = "pos" if s["net_fillable"] >= 0 else "neg"
    fmsg = ("still positive after removing the unfillable spikes"
            if s["net_fillable"] >= 0 else
            "NEGATIVE — the headline profit is a liquidity mirage from a few unfillable spikes")
    # REALIZABLE-AT-SIZE line — only meaningful once shadow orders carry live leg sizes
    if s["sized_n"]:
        scls = "pos" if s["net_at_size"] >= 0 else "neg"
        ms = f"{s['med_scale']*100:.0f}%" if s['med_scale'] is not None else "—"
        sized_html = (f'<p><b>Realizable at size:</b> over the <b>{s["sized_n"]}</b> of {s["cashed"]} '
                      f'cashed arbs whose legs BOTH publish a fillable size, the net is '
                      f'<b class={scls}>{s["net_at_size"]:+.0f}</b> '
                      f'(cashed, sized to caps = +{s["cash_pnl_at_size"]:.0f}); '
                      f'<b>{s["capped_n"]}</b> were liquidity-capped (median fill {ms}). '
                      f'The other <b>{s["unsized_n"]}</b> cashed arbs publish no size on at least one '
                      f'leg: no fill of any amount can be proven, so their '
                      f'+{s["cash_pnl_unsized"]:.0f} is <b>EXCLUDED</b> from this figure rather than '
                      f'assumed to fill.</p>')
    else:
        sized_html = (f'<p><b>Realizable at size: UNKNOWN.</b> Not one cashed arb carries a published '
                      f'size on <i>both</i> legs, so no fill can be proven and the entire '
                      f'+{s["cash_pnl_unsized"]:.0f} of cashed P&amp;L is unsubstantiated. The flat-stake '
                      f'net above assumes every leg fills in full — treat it as an upper bound, not an '
                      f'expectation. Get size_feed.py matching more legs (premium legs publish no size '
                      f'at all) before believing any of it.</p>')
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
.pos{color:var(--pos)}.neg{color:var(--neg)}.unk{color:#8b949e;font-style:italic}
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
    ap.add_argument("--naked", choices=["worst", "est"], default="worst",
                    help="un-exitable legged leg: 'worst' = lose the full stake (default, honest); "
                         "'est' = legacy stake*edge%% (optimistic, for comparison only)")
    ap.add_argument("--include-legacy", action="store_true",
                    help="ALSO count pre-dedup (v1) orders. They re-log a standing arb every "
                         "~3.35s, so their P&L is inflated several-fold. Diagnostic use only.")
    args = ap.parse_args()
    L = args.latency if args.latency in HORIZONS else "1.0"
    override = args.commission_override

    orders, n_legacy = _load(args.include_legacy)
    if n_legacy and not args.include_legacy:
        print(f"[exec_report] EXCLUDED {n_legacy} pre-dedup (v1) orders — a standing arb was "
              f"re-logged every ~3.35s there, inflating P&L several-fold.")
    if not orders:
        print(f"[exec_report] no usable (v2) shadow orders yet at {ORDERS}")
        print(f"  Run `python shadow_exec.py --watch --stake 500` during a live match to "
              f"collect them.")
        return
    all_s = [summarize(orders, h, override, args.naked) for h in HORIZONS]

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
            ev = evaluate(o, L, override, args.naked)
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
    print(f"  {'lat':>4} {'placed':>7} {'cashed':>7} {'legged':>7} {'unmeas':>7} {'cash%':>6} "
          f"{'cashPnL':>8} {'legPnL':>8} {'net':>7}")
    for x in all_s:
        print(f"  {x['L']:>4} {x['n']:>7} {x['cashed']:>7} {x['legged']:>7} {x['unmeasured_n']:>7} "
              f"{str(x['cash_rate'])+'%':>6} {x['cash_pnl']:>+8.1f} {x['legg_pnl']:>+8.1f} {x['net']:>+7.1f}")
    sL = next(x for x in all_s if x["L"] == L)
    print(f"  @ {L}s: NET {sL['net']:+.1f}  (cashed {sL['cashed']} = +{sL['cash_pnl']:.1f}, "
          f"legged {sL['legged']} = {sL['legg_pnl']:+.1f}, of which {sL['est_legged']} estimated)")
    if sL["unmeasured_n"]:
        print(f"  UNMEASURED @ {L}s: {sL['unmeasured_n']} legged row(s) had NO observable exit price "
              f"(cell blinked / book dead / legacy order) — EXCLUDED from net, not charged.")
        print(f"    if every one is a genuine naked hold, they would cost {sL['unmeasured_worst']:+.1f} "
              f"-> worst-case net {sL['net'] + sL['unmeasured_worst']:+.1f}. That gap is the blind spot.")
    print(f"  REALIZABLE @ {L}s: {sL['hi_edge_n']} high-edge(>=8%, liquidity-suspect) = "
          f"+{sL['hi_edge_pnl']:.1f}  ->  NET EXCLUDING them = {sL['net_fillable']:+.1f}  "
          f"{'(still positive)' if sL['net_fillable']>=0 else '(NEGATIVE — profit is a liquidity mirage)'}")
    print(f"  SIZE COVERAGE: {sL['size_known']}/{sL['n']} arbs carry a known fillable size — "
          f"{'liquidity measurable' if sL['size_known'] else 'liquidity STILL UNCONFIRMED (net assumes fills not yet proven)'}")
    if sL['sized_n']:
        ms = f"{sL['med_scale']*100:.0f}%" if sL['med_scale'] is not None else "—"
        print(f"  REALIZABLE-AT-SIZE @ {L}s: NET {sL['net_at_size']:+.1f} over the "
              f"{sL['sized_n']} of {sL['cashed']} cashed arbs with BOTH leg sizes known "
              f"(sized P&L +{sL['cash_pnl_at_size']:.1f}; {sL['capped_n']} liquidity-capped, "
              f"median fill {ms})")
        print(f"    the other {sL['unsized_n']} cashed arbs publish no size on some leg: their "
              f"+{sL['cash_pnl_unsized']:.1f} is EXCLUDED (no fill provable), not assumed filled")
    else:
        print(f"  REALIZABLE-AT-SIZE @ {L}s: UNKNOWN — not one cashed arb carries both leg sizes, "
              f"so none of the +{sL['cash_pnl_unsized']:.1f} cashed P&L can be shown fillable.")
        print(f"    The flat net above assumes every leg fills in full: an UPPER BOUND, not an "
              f"expectation.")


if __name__ == "__main__":
    main()
