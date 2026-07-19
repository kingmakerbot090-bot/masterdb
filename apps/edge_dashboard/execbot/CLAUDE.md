# Cross-Book Cricket Arbitrage Bot — Architecture & Handoff

> **Purpose:** auto-detect and place **cross-book SESSION-vs-SESSION arbitrage** on live cricket.
> Two books (**SkyExch** fancy markets vs **Peach**/allpanelexch bookmaker markets) sometimes quote the
> same session line (e.g. "6 Over runs", "2nd Wkt boundaries") at disagreeing rates for a few seconds.
> Back NO on one book + YES on the other at that moment = a locked profit — **if** both legs fill before
> the edge moves.

## ⚠️ HONEST STATUS (read first)

**The strategy is UNPROVEN. As of 2026-07-13: 0 confirmed arbs, ₹0 booked profit.**
- Detection works; both legs *can* place for real (verified).
- But **every** real-money attempt so far has **legged** (3 leggings: Sky matched, edge collapsed before
  the Peach leg, leaving a naked directional bet). Plus 1 "lock" whose Sky fill was never confirmed.
- The recurring **+3.61%** edge is frequent and looks *structural* (one book at even-money, the other at
  ~115), but we do not yet know if it is a **firm/hittable** price or a **display artifact** — because we
  have never captured one cleanly on a stable, deep, mid-innings market.
- **The single most valuable next result is ONE clean confirmed capture.** Everything is built to get it.

---

## Architecture (always-on cross-book capture)

```mermaid
flowchart TD
    subgraph DISCOVERY["Discovery and Tabs (auto_tabs.py)"]
        CAND["candidates(): game_links AND matches_meta<br/>both-book universe, name-matched"]
        SCOUT["scout(): rank matches by<br/>fresh Sky session-quote depth<br/>python -m execbot.auto_tabs --scout"]
        TABS["keep one Peach game-details tab open<br/>per live-on-both match<br/>WAF-safe, CAP=2, closes only its own tabs"]
        CAND --> SCOUT --> TABS
    end

    subgraph BROWSER["Peach keep-alive Chrome 9222 / Sky CDP 9223"]
        PTAB["Peach match tabs (DOM)"]
        SKYAPI["Sky queryFancyBetMarkets (JSON API)"]
    end
    TABS -->|opens| PTAB

    subgraph READ["Read/execute DECOUPLING (quote_cache.py)"]
        READER["QuoteReader background thread<br/>reads BOTH books every ~1.5s"]
        CACHE[("QuoteCache<br/>latest quotes per match<br/>+ staleness guard")]
        READER --> CACHE
    end
    PTAB -->|peach_session_quotes DOM scrape| READER
    SKYAPI -->|sky_session_quotes| READER

    subgraph LOOP["Always-on loop (multi_run.py, indefinite)"]
        DISC["rediscover open tabs each cycle<br/>_tab_urls via CDP HTTP<br/>sees tabs opened by other processes"]
        FRESH["BookFreshness: drop a FROZEN book<br/>static while peer moves = fake arb"]
        SCAN["scan() + market_signature()<br/>produces XCandidate list"]
        STAB["LineStability.observe(line)"]
        GATE{"PLACE REAL? all of:<br/>structured signature, not raw<br/>same-line gap under 0.5<br/>edge at least 3 pct (conf-edge)<br/>line settled 4s+ (LineStability)<br/>player-props OFF by default"}
    end
    CACHE -->|get, instant| DISC --> FRESH --> SCAN --> STAB --> GATE
    GATE -->|no| SHADOW["shadow-log only<br/>SHADOW / UNSTABLE-HOLD"]

    subgraph EXEC["Executor (multi_exec.py to xbook_exec.py)"]
        RECHK1["_fresh_edge re-check 1<br/>reads CACHE, instant, live fallback"]
        SKYLEG["place SKY leg FIRST (fancy, ~5-8s)<br/>sky_cdp.py accept-any-odds"]
        RECHK2["_fresh_edge re-check 2<br/>after Sky matched"]
        PEACHLEG["place PEACH leg (instant UI)<br/>peach_session.py + ui_placer.py"]
        LOCK["XARB_LOCKED<br/>both legs accepted"]
        NAKED["LEGGED_NAKED then engage KILL, halt<br/>NO auto-flatten yet — the key gap"]
    end
    GATE -->|yes| RECHK1 -->|edge holds| SKYLEG --> RECHK2
    RECHK2 -->|edge holds| PEACHLEG -->|ok| LOCK
    RECHK2 -->|edge gone| NAKED
    PEACHLEG -->|fail| NAKED
    RECHK1 -->|edge gone| PREGONE["edge_gone_pre (safe skip)"]

    subgraph SAFETY["Rails (rails.py) — checked throughout"]
        ARM["arm gate: state/execbot_ARMED + EXECBOT_LIVE=1"]
        KILL["kill switch: state/execbot_KILL halts everything"]
        CAPS["edge floor, persistence, reopen-gap,<br/>session/exposure caps, per-book min, liquidity max"]
    end
    EXEC -.gated by.-> SAFETY

    LOCK --> LOG[("state/xbook_orders.jsonl")]
    NAKED --> LOG
    LOG --> PNL["pnl.py: HONEST ledger<br/>confirmed vs unconfirmed vs naked<br/>python -m execbot.pnl"]
```

---

## Component map

**Cross-book stack (the active system):**
| Module | Role |
|---|---|
| `xbook_scan.py` | Detection: `market_signature()` (aligns differently-named markets across books, incl. player props), `scan()` → `XCandidate`, collision guard. |
| `multi_odds.py` | Reads: `sky_session_quotes` (API), `peach_session_quotes` (DOM). Guards: `BookFreshness` (frozen-book drop), **`LineStability`** (volatility gate). |
| `quote_cache.py` | **Read/execute decoupling**: `QuoteCache` + background `QuoteReader`. The latency fix. |
| `multi_run.py` | The always-on armed runner: rediscovery, reader wiring, detection, placement gates, CLI. |
| `multi_exec.py` | `MultiMatchExecutor`: per-match wiring (right Peach tab + Sky eid), cache-fed re-check, pause-during-placement. |
| `xbook_exec.py` | `XBookExecutor`: the two-leg placement orchestration, `_fresh_edge`, legged→halt. |
| `auto_tabs.py` | Tab-manager + `scout()` + session-quote liveness. |
| `sky_cdp.py` | `SkyCdpSession`: Sky fancy placement via a live CDP browser (:9223). |
| `peach_session.py` / `ui_placer.py` | Peach tab read + UI-automation placement. |
| `placer.py` | `SkyExchPlacer`, `PeachUiPlacer`, `PlaceIntent`, `PlaceResult`. |
| `points.py` | INR ↔ book-points conversion (Sky pt=₹10, Peach pt=₹0.25). |
| `rails.py` | Safety: kill switch, arm gate, caps. |
| `pnl.py` | Honest P&L ledger over the order log. |

**Older premium-vs-session stack (superseded for x-book, still present):** `engine.py` (`ExecBot`),
`run.py`, `resolve.py`, `session.py`, `monitor.py`, `tom_*.py` (TomExch — **gated**, LINE markets are
unsafe amplified spread bets; only Tom *fancy* would be safe).

---

## How to run

```bash
# See the live-match landscape on demand (read-only, no browser):
python -m execbot.auto_tabs --scout

# Always-on system (two processes):
python -m execbot.auto_tabs                      # tab-manager: keeps live-on-both Peach tabs open
python -m execbot.multi_run --arm --minutes 0 \  # armed capture, indefinite, rediscovers each cycle
    --conf-edge 3.0 --conf-gap 0.5 \             # edge floor + same-line
    --stable-window 4.0 --stable-tol 1.0 \       # volatility gate
    --read-interval 1.0 --max-cache-age 2.5 \    # decoupled reader
    --stake 200                                  # ~₹100/leg

# Honest P&L:
python -m execbot.pnl

# HALT everything instantly:  touch state/execbot_KILL
# DRY (no money): drop --arm.  Windows: set PYTHONUTF8=1 or ₹ crashes cp1252 on redirected stdout.
```

**Arming is a hard gate:** real placement needs BOTH `--arm` (→ writes `state/execbot_ARMED` +
`EXECBOT_LIVE=1`) AND no `state/execbot_KILL`. Tests are isolated from these real files.

---

## Key learnings (hard-won — do not relearn)

1. **Latency is the core enemy.** The commit-time re-check used to re-scrape both books (~seconds), so
   edges moved before we committed. Fixed by **decoupling reads** (background reader → cache; re-check
   reads memory). But fast re-check only prevents a *bad second leg* — once Sky matches, nothing un-places it.
2. **Leg risk is the dominant failure.** Sky places first (~8s). If the edge collapses in that window →
   naked Sky leg. All 3 leggings were this. Mitigations shipped: **3% edge floor** (2.4% legged, 3.6%
   locked) + **LineStability** (only place on a settled line). Still needed: **auto-flatten**.
3. **Liveness = fresh session-quote depth, NOT raw status-2 count.** Pre-match events open 77-81 unpriced
   player-prop "Open Valid" status-2 markets that yield 0 session quotes (fooled discovery once).
4. **status-2 = bettable; status-18 = quote-only.** Placing on status-18 markets is rejected (opaque
   "Bets rejected!!!"); status-2 returns structured responses. (Should gate placement on status-2.)
5. **Discover tabs via CDP HTTP (`/json`), not a held Playwright connection** — a held `connect_over_cdp`
   view does NOT see tabs opened by another process (auto_tabs).
6. **"Peach down" is usually CDP contention, not a fault.** Run `ops/peach_restart.ps1 -Status`: if
   `book_age` is fresh, DON'T restart (WAF cooldown risk). Fewer CDP clients = fewer `page.goto` timeouts.
7. **Player props** (runs/boundaries) are structured now (`player_<prop>|<surname>|`) but placement is
   **opt-in** (`--place-player-props`) with a fatter edge — they can be VOIDED (DNB/retired-hurt).
8. Windows `₹`/cp1252 crashes on redirected stdout → always `PYTHONUTF8=1`.

---

## Known issues & prioritized next work (for whoever improves this)

1. **Auto-flatten a naked leg** (highest value): today `LEGGED_NAKED → engage kill → halt`. For a standing
   system this must instead hedge the naked Sky leg (or continue under a total-naked-exposure cap).
   Without it, one small leg stops everything until a human clears the kill.
2. **Prove the edge is firm.** Get ONE clean confirmed capture on a stable, deep, **mid-innings** market
   (the internationals WI v NZ / Eng v India). If +3.6% collapses even there, the edge is a display artifact.
3. **Sky fill-confirmation** (`sky_matched=None`): the fancy confirm poll (`queryFancyBetTempTxn`) returns
   no SUCCESS status; the raw place+confirm JSON + `bet_id` are now logged — parse them to verify the
   matched price. Sky bet-LEDGER endpoint not found (bkqawscf host blocks cross-origin fetch; bxawscf
   playerService rejects guessed method names).
4. **Settlement reconciliation**: `pnl.py` shows naked positions as "at risk" but can't read match results
   to realize win/loss. Wire in Sky's bet ledger or the match result.
5. **status-2 placement gate**: detection uses {2,18}; placement should require status-2 (avoid guaranteed
   rejects on status-18 standing markets).
6. **CDP-load resilience**: consolidate readers (the decoupling helps), coordinate `auto_tabs`↔reader so
   tab-opens don't contend with reads; a health watchdog per `ops/PEACH.md`.
7. **Broader discovery**: match universe is cache-bound (`game_links ∩ matches_meta`). Sky has no clean
   event-list JSON (the scraper DOM-scrapes the lobby), so this is a rabbit hole — liveness, not universe
   size, is the current limit.

---

## Testing

11 test files, **186 checks**, all green. Pure/offline (no browser, no network) except where noted.
Run all: `for t in test_*.py; do python $t; done`. Key ones: `test_xbook_signature` (matcher precision),
`test_xbook_exec` (placement orchestration + rails), `test_quote_cache` (decoupling), `test_freshness`
(BookFreshness + LineStability), `test_pnl` (honest ledger). **Tests redirect the kill/arm files to a
tempdir** — a test run can never clobber a live safety switch (this happened once). Add a test when you
change detection, placement, or a gate; keep them offline (fakes, explicit timestamps — no wall-clock).

---

## Glossary (domain terms)

- **Session / fancy market** — an in-play prop on runs/wickets in a phase, e.g. "runs at 6 overs",
  "2nd-wicket partnership boundaries". Quoted as a **line** (a runs number) + a **rate** (odds where
  100 = even ≈ decimal 2.0). You back **YES** (over the line) or **NO** (under).
- **Cross-book arb** — two books quote the same session line at disagreeing rates; back NO on the
  higher-implied book + YES on the other → combined implied probability < 100% = locked profit.
- **Leg / legged** — only ONE side got placed (the other failed or the edge moved), leaving a naked
  directional bet instead of a hedged arb. The main failure mode here.
- **Books** — **SkyExch** (exchange; fancy leg placed via a live CDP browser, accept-any-odds, ~5-8s to
  match) and **Peach** / allpanelexch9.co (bookmaker; instant UI-automation fill, DOM-scraped, WAF-protected).
- **status-2 vs status-18** (Sky) — 2 = actively priced & **bettable**; 18 = standing/"Open Valid",
  **quote-only** (bets rejected). Pre-match events open many unpriced status-2 player props (false liveness).
- **edge_gone_pre** — the pre-place re-check found the edge already gone → safe skip (no money out).
- **Points** — books stake in points, not rupees (Sky pt=₹10, Peach pt=₹0.25). `points.py` converts.

---

## For the next maintainer (Antigravity)

This CLAUDE.md is the **self-contained** entry point — start here. The code is heavily commented with
*why* (not just what); read `xbook_scan.py`, `xbook_exec.py`, `multi_run.py`, `quote_cache.py` top-of-file
docstrings. **Do not** relearn the items in "Key learnings" — they cost real money/time to discover.
**Highest-impact next task is #1 (auto-flatten)**, because without it the always-on premise is broken by
the first leg. **Before scaling any stake, get the one clean confirmed capture (#2)** — the strategy is
not yet proven to make money. Respect the safety model: never bypass the arm/kill gates, never restart
the Peach browser on a new-tab timeout if its feed is fresh (see `ops/PEACH.md`).
