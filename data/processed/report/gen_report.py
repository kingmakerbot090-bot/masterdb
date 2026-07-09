"""Generate a self-contained HTML arb/value-bet report from the logged data."""
import json, html, time, datetime
from pathlib import Path

P = Path(__file__).resolve().parent.parent          # data/processed
def load(f):
    p = P / f
    return [json.loads(l) for l in p.read_text(encoding="utf-8").splitlines() if l.strip()] if p.exists() else []
def hh(t): return time.strftime("%H:%M:%S", time.localtime(t))
def hd(t): return time.strftime("%d %b %Y", time.localtime(t))
def e(x): return html.escape(str(x))

hist = sorted(load("arb_history.jsonl"), key=lambda r: r["ts"])
cash = sorted(load("arb_cashable.jsonl"), key=lambda r: -r["best_edge_pct"])
vb   = load("value_bets.jsonl")

matches = sorted({r["match"] for r in hist if r.get("match")})
edges = [r["edge_pct"] for r in hist]
n_arb = sum(1 for r in hist if r["kind"] == "arb")
n_mid = sum(1 for r in hist if r["kind"] == "middle")
best = max(edges) if edges else 0
avg = sum(edges)/len(edges) if edges else 0
cash_profit = sum(r["stake10k"]["profit"] for r in cash)
span = f'{hh(hist[0]["ts"])}–{hh(hist[-1]["ts"])}' if hist else "—"
gen_ts = datetime.datetime.now().strftime("%d %b %Y, %H:%M")

def chip(kind):
    return f'<span class="chip chip-{kind}">{kind}</span>'
def edgecell(v):
    cls = "pos" if v > 0 else "zero"
    return f'<td class="num edge {cls}">{v:+.2f}%</td>'

# ── cashable rows ──
cash_rows = ""
for i, r in enumerate(cash, 1):
    p, s, st = r["prem"], r["sess"], r["stake10k"]
    cash_rows += f"""<tr>
      <td class="num idx">{i}</td>
      <td class="num">{hh(r['first_ts'])}</td>
      <td class="num held">{r['duration_s']:.0f}s</td>
      {edgecell(r['best_edge_pct'])}
      <td>{chip(r['kind'])}</td>
      <td class="mkt">{e(r['event'])}</td>
      <td class="leg">{e(p['book'])} <b>{e(p['side'])}</b> {p['line']:g} @ {p['decimal']:.2f}</td>
      <td class="leg">{e(s['book'])} <b>{e(s['side'])}</b> {s['line']:g} @ {s['decimal']:.2f}</td>
      <td class="num profit">+{st['profit']:.0f}</td>
    </tr>"""

# ── all sightings rows ──
all_rows = ""
for r in hist:
    p, s = r["prem"], r["sess"]
    all_rows += f"""<tr>
      <td class="num">{hh(r['ts'])}</td>
      <td class="mtag">{e(r['match'].split(' v ')[0][:3]).upper()}</td>
      {edgecell(r['edge_pct'])}
      <td>{chip(r['kind'])}</td>
      <td class="mkt">{e(r['event'])}</td>
      <td class="leg">{e(p['book'])} {e(p['side'])} {p['line']:g}@{p['decimal']:.2f}</td>
      <td class="leg">{e(s['book'])} {e(s['side'])} {s['line']:g}@{s['decimal']:.2f}</td>
      <td class="num">+{r['stake10k']['profit']:.0f}</td>
    </tr>"""

# ── value bets ──
vb_rows = ""
for b in vb:
    res = b.get("result") or "pending"
    rc = "lost" if res == "lost" else ("won" if res == "won" else "pending")
    vb_rows += f"""<tr>
      <td class="num">{hh(b['ts'])}</td>
      <td>{e(b['player'])}</td>
      <td><b>{e(b['side'])}</b></td>
      <td class="num">{b['line']:g}</td>
      <td class="num">{b.get('sim_median','—')}</td>
      <td class="num">{b.get('sim_p_under','—')}</td>
      <td class="num">{b.get('actual','—')}</td>
      <td><span class="pill pill-{rc}">{res.upper()}</span></td>
    </tr>"""
if not vb_rows:
    vb_rows = '<tr><td colspan="8" class="empty">No value bets recorded.</td></tr>'

DOC = f"""<div class="wrap">
  <header class="head">
    <div class="eyebrow">Arbitrage &amp; value-bet log · independent cross-reference</div>
    <h1>Cricket Exchange Arbitrage Report</h1>
    <p class="sub">{e(' · '.join(matches))}</p>
    <p class="meta">Session window {span} &nbsp;·&nbsp; generated {gen_ts} &nbsp;·&nbsp; stakes modelled at ₹10,000 per leg</p>
  </header>

  <section class="kpis">
    <div class="kpi"><div class="k-n num">{len(hist)}</div><div class="k-l">opportunities logged</div></div>
    <div class="kpi hl"><div class="k-n num">{len(cash)}</div><div class="k-l">cashable (held ≥12s)</div></div>
    <div class="kpi"><div class="k-n num pos">+{best:.2f}%</div><div class="k-l">best edge</div></div>
    <div class="kpi"><div class="k-n num">+{avg:.2f}%</div><div class="k-l">average edge</div></div>
    <div class="kpi"><div class="k-n num">{n_arb}/{n_mid}</div><div class="k-l">arbs / middles</div></div>
  </section>

  <section class="note">
    <h2>How to read this</h2>
    <p>Each opportunity pairs a <b>Premium</b> (decimal-odds) quote against a complementary <b>session/fancy</b>
    quote on another book. A session rate <i>r</i> is decimal odds <i>1&nbsp;+&nbsp;r/100</i>. The two legs cover
    mutually-exclusive integer-run outcomes, so when the implied probabilities sum below 1 the position is a
    locked profit regardless of result:</p>
    <p class="formula">edge&nbsp;% = 100 × ( 1 − 1/prem_odds − 1/session_odds )</p>
    <p><b>Cashable</b> = the opportunity persisted for at least <b>12 seconds</b> (the dwell time needed to place
    both legs). <b>Held</b> shows how long each survived — longer is safer to execute. <b>Profit/10k</b> is the
    guaranteed lock if both legs fill at ₹10,000 stake each. A <b>middle</b> can win <i>both</i> legs (upside above
    the stated edge). Raw per-tick data and a full market-state snapshot for every opportunity are in the
    accompanying <code>arbs_all_sightings.csv</code>, <code>arbs_cashable.csv</code> and <code>arb_dumps/</code>.</p>
  </section>

  <section>
    <h2>Cashable arbitrages <span class="count">{len(cash)}</span></h2>
    <p class="lead">Opportunities that survived long enough to realistically place both legs, ranked by edge.
    Total locked profit if all were taken at ₹10k/leg: <b class="pos">+₹{cash_profit:,.0f}</b>
    <span class="dim">(a few rows are the same market via different session books — take one, not both).</span></p>
    <div class="scroll">
      <table>
        <thead><tr><th>#</th><th>First seen</th><th>Held</th><th>Edge</th><th>Type</th><th>Market</th>
          <th>Premium leg</th><th>Session leg</th><th>Profit/10k</th></tr></thead>
        <tbody>{cash_rows}</tbody>
      </table>
    </div>
  </section>

  <section>
    <h2>All opportunities logged <span class="count">{len(hist)}</span></h2>
    <p class="lead">Every +EV sighting captured, including transient ones that vanished before they were placeable.</p>
    <div class="scroll tall">
      <table class="dense">
        <thead><tr><th>Time</th><th>Match</th><th>Edge</th><th>Type</th><th>Market</th>
          <th>Premium leg</th><th>Session leg</th><th>Profit/10k</th></tr></thead>
        <tbody>{all_rows}</tbody>
      </table>
    </div>
  </section>

  <section>
    <h2>Value bets (model-based) <span class="count">{len(vb)}</span></h2>
    <p class="lead">Directional player-runs leans from the simulator, settled against the final scorecard.
    These are <b>prediction</b>-based (not price-locked) and, as recorded here, did not beat the market.</p>
    <div class="scroll">
      <table>
        <thead><tr><th>Time</th><th>Player</th><th>Side</th><th>Line</th><th>Sim median</th>
          <th>Sim P(under)</th><th>Actual</th><th>Result</th></tr></thead>
        <tbody>{vb_rows}</tbody>
      </table>
    </div>
  </section>

  <footer class="foot">
    <p><b>Provenance.</b> Odds captured live from Peach, SkyExch, SkyExch(Prem), TomExch and LuckyExch via the
    project's scraper; arbs detected by the aligned Premium↔session matcher with a line-scale guard; only in-play
    (match-started) opportunities with edge &gt; 0 are logged. Every cashable arb carries a timestamped market-state
    dump for line-by-line verification.</p>
    <p class="dim">Figures are modelled locked profit assuming both legs fill at the quoted odds; real returns are
    net of exchange commission and subject to execution (a leg moving before the second is placed breaks the lock).
    Directional in nature, not financial advice.</p>
  </footer>
</div>"""

CSS = """
:root{
  --paper:#f5f7f5; --card:#ffffff; --ink:#14191b; --ink-soft:#5c666a; --ink-faint:#8a9599;
  --line:#dde3df; --line-soft:#e9eeea; --accent:#0e7a4c; --pos:#0e7a4c; --loss:#b13a24;
  --arb-bg:#e4f1e9; --arb-fg:#0c6b43; --mid-bg:#f6ecd6; --mid-fg:#8a6410; --hl:#eef5f0;
}
@media (prefers-color-scheme:dark){:root{
  --paper:#0d1012; --card:#151b1d; --ink:#e7ecea; --ink-soft:#9aa4a0; --ink-faint:#6c7773;
  --line:#232b2d; --line-soft:#1c2325; --accent:#41c08c; --pos:#41c08c; --loss:#e0745c;
  --arb-bg:#123024; --arb-fg:#5cd39e; --mid-bg:#2e2814; --mid-fg:#d6ac54; --hl:#141d19;
}}
:root[data-theme="light"]{
  --paper:#f5f7f5; --card:#ffffff; --ink:#14191b; --ink-soft:#5c666a; --ink-faint:#8a9599;
  --line:#dde3df; --line-soft:#e9eeea; --accent:#0e7a4c; --pos:#0e7a4c; --loss:#b13a24;
  --arb-bg:#e4f1e9; --arb-fg:#0c6b43; --mid-bg:#f6ecd6; --mid-fg:#8a6410; --hl:#eef5f0;
}
:root[data-theme="dark"]{
  --paper:#0d1012; --card:#151b1d; --ink:#e7ecea; --ink-soft:#9aa4a0; --ink-faint:#6c7773;
  --line:#232b2d; --line-soft:#1c2325; --accent:#41c08c; --pos:#41c08c; --loss:#e0745c;
  --arb-bg:#123024; --arb-fg:#5cd39e; --mid-bg:#2e2814; --mid-fg:#d6ac54; --hl:#141d19;
}
*{box-sizing:border-box}
body{margin:0;background:var(--paper);color:var(--ink);
  font-family:system-ui,-apple-system,"Segoe UI",Roboto,sans-serif;line-height:1.55;
  -webkit-font-smoothing:antialiased}
.num{font-variant-numeric:tabular-nums;
  font-family:ui-monospace,"SF Mono","Cascadia Code",Consolas,monospace}
.wrap{max-width:1080px;margin:0 auto;padding:56px 28px 80px}
.head{border-bottom:2px solid var(--ink);padding-bottom:22px;margin-bottom:32px}
.eyebrow{font-size:.72rem;letter-spacing:.14em;text-transform:uppercase;color:var(--accent);font-weight:600}
h1{font-family:Georgia,"Times New Roman",serif;font-weight:600;font-size:2.5rem;line-height:1.08;
  margin:.35em 0 .1em;text-wrap:balance;letter-spacing:-.01em}
.sub{font-family:Georgia,serif;font-size:1.15rem;color:var(--ink-soft);margin:.2em 0 .3em}
.meta{font-size:.82rem;color:var(--ink-faint);margin:.4em 0 0}
.kpis{display:grid;grid-template-columns:repeat(5,1fr);gap:1px;background:var(--line);
  border:1px solid var(--line);border-radius:10px;overflow:hidden;margin-bottom:36px}
.kpi{background:var(--card);padding:18px 16px}
.kpi.hl{background:var(--hl)}
.k-n{font-size:1.7rem;font-weight:600;letter-spacing:-.02em}
.k-l{font-size:.74rem;color:var(--ink-soft);margin-top:3px;letter-spacing:.02em}
.pos{color:var(--pos)}
section{margin-bottom:40px}
h2{font-family:Georgia,serif;font-size:1.35rem;font-weight:600;margin:0 0 4px;display:flex;
  align-items:baseline;gap:10px}
.count{font-family:ui-monospace,monospace;font-size:.8rem;font-weight:600;color:var(--card);
  background:var(--accent);border-radius:20px;padding:2px 9px}
.lead{color:var(--ink-soft);font-size:.92rem;margin:.2em 0 16px;max-width:70ch}
.dim{color:var(--ink-faint)}
.note{background:var(--card);border:1px solid var(--line);border-left:3px solid var(--accent);
  border-radius:8px;padding:20px 24px}
.note h2{font-size:1.05rem;margin-bottom:8px}
.note p{font-size:.9rem;color:var(--ink-soft);margin:.55em 0;max-width:74ch}
.note b{color:var(--ink)}
.formula{font-family:ui-monospace,monospace;font-size:.9rem;background:var(--paper);
  border:1px solid var(--line);border-radius:6px;padding:10px 14px;color:var(--ink)!important;
  display:inline-block}
.scroll{overflow-x:auto;border:1px solid var(--line);border-radius:10px;background:var(--card)}
.scroll.tall{max-height:520px;overflow-y:auto}
table{width:100%;border-collapse:collapse;font-size:.86rem}
thead th{position:sticky;top:0;background:var(--card);text-align:left;font-size:.7rem;
  text-transform:uppercase;letter-spacing:.06em;color:var(--ink-faint);font-weight:600;
  padding:11px 12px;border-bottom:1px solid var(--line);white-space:nowrap;z-index:1}
tbody td{padding:9px 12px;border-bottom:1px solid var(--line-soft);vertical-align:middle}
tbody tr:last-child td{border-bottom:none}
tbody tr:hover{background:var(--hl)}
.idx{color:var(--ink-faint);width:34px}
.edge{font-weight:600}.edge.pos{color:var(--pos)}.edge.zero{color:var(--ink-faint)}
.held{color:var(--ink-soft)}
.profit{color:var(--pos);font-weight:600}
.mkt{font-weight:500;white-space:nowrap}
.leg{color:var(--ink-soft);white-space:nowrap;font-size:.82rem}
.leg b{color:var(--ink);text-transform:uppercase;font-size:.76rem;letter-spacing:.02em}
.mtag{font-family:ui-monospace,monospace;font-size:.7rem;color:var(--ink-faint);letter-spacing:.03em}
.dense td{padding:7px 12px}
.chip{font-size:.68rem;font-weight:600;text-transform:uppercase;letter-spacing:.04em;
  padding:2px 8px;border-radius:20px;white-space:nowrap}
.chip-arb{background:var(--arb-bg);color:var(--arb-fg)}
.chip-middle{background:var(--mid-bg);color:var(--mid-fg)}
.pill{font-size:.7rem;font-weight:700;letter-spacing:.05em;padding:3px 10px;border-radius:5px}
.pill-lost{background:var(--loss);color:#fff}
.pill-won{background:var(--accent);color:#fff}
.pill-pending{background:var(--line);color:var(--ink-soft)}
.empty{text-align:center;color:var(--ink-faint);padding:20px}
.foot{border-top:1px solid var(--line);padding-top:20px;margin-top:8px}
.foot p{font-size:.8rem;color:var(--ink-soft);margin:.5em 0;max-width:80ch}
.foot b{color:var(--ink)}
@media(max-width:720px){.kpis{grid-template-columns:repeat(2,1fr)}h1{font-size:1.9rem}.wrap{padding:36px 16px 60px}}
"""

out = f"<title>Cricket Arbitrage Report</title>\n<style>{CSS}</style>\n{DOC}"
dest = P / "report" / "arb_report.html"
dest.write_text(out, encoding="utf-8")
print("wrote", dest, len(out), "bytes |", len(hist), "sightings,", len(cash), "cashable,", len(vb), "value bets")
