# Multi-match cross-book session arbs — findings + safe path

Goal: watch SEVERAL in-play matches at once for cross-book session arbs, instead of only the
single "active" match. This note explains why only one match has odds today, what it would take to
get many, the placement reality, and the safe code that landed alongside it.

TL;DR: **detection is single-match because the FEED is single-match, not because the scanner is.**
The producer (`odds_dashboard/live_dashboard.py`) extracts odds from exactly ONE browser tab per
book — the active match — and every other book/consumer downstream inherits that. Placement is also
pinned to one match (the Peach keep-alive tab). So the safe win is: **detect across many matches,
rank them, and tell the human which single match to align the active tab to — then place only on the
aligned match.** No rotation of the live Peach tab. New code (`scan_multi`, `rank_matches`) does the
detect-and-rank half offline-safely; it is wired to nothing live.

---

## 1. How the active match is selected and scraped today, and why only ONE match has odds

### Selection
- `live_dashboard._SharedState.active_match` (a `{name,eventId,marketId,...}` dict) is the single
  active match. Default is `MATCHES[0]`; changed only via `set_active_match(match)` (~L428), which
  bumps `match_version`, nulls every book's `SiteState.snapshot`, and resets score/roster/match_info.
- The edge side never calls `set_active_match` directly. `live_bridge.request_match(name)` writes
  `data/live/match_request.json` (atomic tmp+replace); the producer's export loop picks it up in
  `_write_live_export()` (~L2664) and calls `set_active_match`. One-shot, then the file is unlinked.

### Scraping — the crux of why it's one match
`_run_site()` (~L1352) is a **tab-pool** loop: one browser per book, potentially N tabs (the active
match + any user-"selected" preload matches). But the pool is about **session warmth, not odds**:

- Only the **active tab** is ever extracted: `scraper._extract_from_page(tabs[active_name], ...)`
  at **L2205**, and its result is stored in `ss.snapshot`.
- Every **other** open tab gets only a keepalive `hb_page.evaluate("1")` heartbeat every 45s
  (L2300–2315). Its markets are **never read**. So even a fully-loaded tab for another in-play match
  contributes **zero odds**.
- `build_data()` (L1063) then aggregates **only** snapshots whose `match_name == active_match`
  (L1077–1079, explicit cross-match contamination guard), and `_write_live_export()` dumps that into
  `data/live/live_odds.json` under a single `"active"` + one `"data"` block.

So the whole pipeline is single-match by construction:
```
one active tab extracted  ->  ss.snapshot (active only)  ->  build_data() (active only)
   ->  live_odds.json {"active", "data"}  ->  live_bridge.get_snapshot() (one Snapshot)
   ->  xbook_scan.scan(snap.sessions)  ->  one match's candidates
```
`live_odds.json` confirms it: `matches`/`matches_meta` list ~21 matches (8 `inplay:true` right now),
but `data` holds only the active match's rows (e.g. `"70 over ind w 2"` — England W v India W).
`get_snapshot()` reads that one `data` block; `scan()` is inherently correct but only ever sees one
match's `sessions`.

**Why it's built this way (do not naively "fix"):** each book is one authenticated browser session.
Extracting N matches concurrently means N live tabs *actively scraped* per book. For Peach that is the
WAF hazard the whole codebase is organised around (see `memory/ops-peach-runbook.md`,
`peach-cloudflare-waf-fix.md`): document GETs / navigations are what warm Cloudflare until it 403s a
working origin and sets a global cooldown that starves the REAL match. The pool already refuses
speculative Peach home-GETs for non-active matches (L2029–2047) precisely for this reason.

---

## 2. What it would take to get SESSION odds for multiple in-play matches CONCURRENTLY and SAFELY

### Option (a) — a multi-match API (BEST, if a book exposes one)
Does any book hand back several matches' session prices without per-match navigation?
- **SkyExch / Betfair-clone JSON**: the exchanges already expose **per-event** market JSON
  (`fullMarket?eventId=...&marketId=...`; Tom `sports/eventmarkets/{eventId}`). Discovery resolves an
  `eventId` for every listed match (now exported as `matches_meta[].eid`, e.g. Sky `size_feed.py`
  polls public size endpoints by eid). That means Sky/Tom session odds for a *second* match are
  reachable by **hitting another eid's endpoint**, not opening another rendered tab — far cheaper and
  lower-risk than a browser tab, and read-only.
- **Peach**: session prices come from an **AES-encrypted API behind Cloudflare** driven through the
  UI (see `cross-book-placement-method.md`). There is **no safe headless multi-match pull**; every
  extra Peach match is another WAF-warming navigation. **Peach is the hard constraint on breadth.**
- Feasibility: Sky/Tom multi-match via eid endpoints is feasible and low-risk as a **read-only sidecar
  feed** (a second producer that polls a handful of in-play eids for session markets only). It needs
  the user's help only to confirm the endpoint shapes/auth cookies. Peach cannot join this; it stays
  single-active-tab.

### Option (b) — time-division rotation of the active match
Rotate `active_match` across in-play matches on a timer, sampling each for a few seconds.
- Feasible in principle (the machinery exists: `request_match` / `set_active_match`), and cheap for
  Sky/Tom/Lucky (a tab switch is "zero navigation" once the tab is pooled — L1358).
- **Risky for Peach specifically and NOT allowed here.** A rotation forces the active Peach tab to
  re-resolve/re-navigate on each cycle; for any match Peach must look up by name it loads **home**
  (the rate-limited document GET). Rotating through 8 in-play matches means 8x the home GETs — exactly
  the pattern that 403s an origin and triggers a global cooldown. It also churns the keep-alive tab,
  which the runbook flags as an invariant ("never restart Peach to fix Peach"). Rotation on Sky/Tom
  alone is defensible; rotation that touches Peach is not. Do not rotate the live active match in this
  task (hard safety constraint).

### Option (c) — additional read-only scraper instances
Spin up a second producer process for extra matches.
- The lock model (`_heartbeat_owner`, L101) is built to guarantee **one** export writer; two writers
  fighting over `live_odds.json` is called out in-code as "a fabricated-arb machine" (L2828–2831). So
  a second instance must write a **different file** and stay strictly read-only.
- Cleanest shape: a **Sky/Tom-only, eid-driven, session-only sidecar** (option (a) mechanism) writing
  e.g. `data/live/live_odds_multi.json` keyed by match. It never touches Peach, never writes the main
  feed, and the edge side reads it purely to RANK matches. Needs user help to stand up (endpoints,
  run target) but carries no Peach/WAF risk because Peach is excluded.

**Recommended combination:** (c) built on (a) for Sky/Tom breadth to *rank* matches, plus keep Peach
on the single active tab for the *actual* co-quote + placement. Never (b)-through-Peach.

---

## 3. The PLACEMENT reality — can multi-match detection even be acted on?

Placement is per-book and, for Peach, **pinned to the one keep-alive tab = one match**
(`cross-book-placement-method.md`: Peach = UI automation on the live tab; Sky = API replay; Tom = HTTP
API). A cross-book *session* arb needs BOTH books co-quoting the SAME match at the SAME moment. Since
the capturable leg pair is Sky-fancy x Peach-session, and Peach can only be on one match at a time,
**you can only PLACE on whichever match Peach's active tab is currently on.**

Therefore multi-match **detection** is valuable only as a **pointer**, not as a fan-out placer:

> Detect + rank across many matches (cheap, read-only) -> surface "match X has the strongest live
> cross-book session edges" -> a human (or a future guarded switch) aligns the **active tab** to match
> X so Sky **and** Peach co-quote it -> place **only** on that one aligned match, through the existing
> single-match `scan()` -> `engine` path.

Minimal safe path, concretely:
1. A read-only breadth feed (Sky/Tom eid endpoints) ranks in-play matches by arb potential.
2. Show the human the ranking ("switch to Ireland W v West Indies W: 3 live edges, best +4.1%").
3. Human switches the active match (via the existing dropdown / `request_match`). Peach re-homes ONCE,
   deliberately, for a real match — not on a rotation.
4. Once both books are on that match, the **unchanged** `scan()` + shadow + engine act on it exactly
   as today. Nothing in the placement path changes; it still only ever sees one match.

This keeps the WAF exposure identical to today (one deliberate Peach navigation per human-chosen
switch) while letting the operator spend those switches on the match most likely to pay.

---

## 4. What landed in code (offline-safe, wired to nothing live)

In `execbot/xbook_scan.py` — **`scan()` is unchanged** (the executor/shadow depend on it):

- `scan_multi(matches: dict[str, list[SessionQuote]], min_edge_pct=0.5) -> list[MatchCandidates]`
  Runs the **existing `scan()`** over each match's session quotes and returns per-match, labelled
  candidate lists (arb-less matches dropped), ordered by the match's rank. Adds **no** new pairing
  logic, so the collision guard and the upstream cell-freshness filter are untouched, and — because
  each match is scanned in isolation — one match's quotes can never pair against another's (tested).

- `rank_matches(matches, min_edge_pct=0.5) -> list[MatchRank]`
  Pure function. Ranks in-play matches by cross-book-arb potential so the human knows which match to
  align to. `score = sum(edge% across candidates)`, tie-broken by the single best edge — rewards both
  **count** and **size** (three 2% edges beat one 5%; but one 15% still beats three 1%). Exposes
  `n_candidates`, `max_edge_pct`, `total_edge_pct`, and the top `best` candidate per match.

- Dataclasses `MatchCandidates{match, candidates}` and
  `MatchRank{match, n_candidates, max_edge_pct, total_edge_pct, score, best}`.

Tests: `apps/edge_dashboard/test_xbook_multi.py` (22 checks, all pass; same script style + `Q`
stand-in as `test_xbook_scan.py`). Covers labelling, per-match equivalence to `scan()`, count-vs-size
ranking, a dominant-edge-wins case, **cross-match isolation** (same market name in two matches must
NOT fabricate an arb), empty/degenerate inputs, and per-match `min_edge_pct` thresholding.

**Not done / deliberately out of scope (needs the human + live plumbing):** the breadth feed itself
(a Sky/Tom eid-driven read-only sidecar producer) — it touches the network and a new export file, and
standing it up safely (endpoints, auth cookies, its own lock/file) needs the user. `scan_multi` /
`rank_matches` are ready to consume such a feed the moment it exists; until then they are unit-tested
with fake data and used by nothing live.

---

## 5. Concrete recommendation for the human

- **Do not** rotate the active match to widen coverage while Peach is in the loop — it is the WAF
  trap the runbook exists to prevent. One deliberate switch per decision, not a timer.
- **To watch multiple matches safely:** stand up a read-only **Sky/Tom eid sidecar** (option a+c) that
  pulls session markets for the in-play `matches_meta[].eid`s into a *separate* file (never the main
  `live_odds.json`, never a second writer of it, never Peach). Feed those quotes to `rank_matches` to
  get a live leaderboard of which in-play match has the most/biggest cross-book session edges.
- **Then act single-match:** switch the ACTIVE match to the top-ranked one so Sky + Peach co-quote it,
  and let the existing `scan()` -> shadow -> engine path do the placement — unchanged. Peach re-homes
  once, on purpose, for a match worth it.
- Net effect: broad, cheap, read-only *detection*; narrow, deliberate, single-match *placement*. The
  operator stops guessing which of 8 in-play matches to sit on.
