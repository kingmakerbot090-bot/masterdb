# execbot — Operator Runbook

Real-money cricket arbitrage execution bot. Detects premium-vs-session price
disagreements on a live match and auto-places BOTH legs across the books it
supports. This document is the operator's ground truth: what it does, how money
is sized, every safety gate, how to run each mode, and what never to touch.

> Default state is DRY-RUN. It takes two deliberate, independent actions to make
> this bot spend money (see [Safety gates](#4-safety-gates)). Read that section
> before you arm anything.

---

## 1. What the bot does

Each poll (every 0.5s) it:

1. Pulls the live snapshot (`live_bridge.get_snapshot`) and finds arbs with
   `hedge_engine.find_arbs_aligned` — a premium leg (a `(Prem)` sportsbook
   quote) against a session leg (a fancy/session quote on any book) where the
   two disagree enough to lock a profit.
2. Runs the arb through the safety **rails** (`rails.check`). Only an ALLOW
   verdict — carrying the exact, liquidity-capped stake — proceeds.
3. Places the **premium leg first**, blocks on its result, and only fires the
   **session leg** if the premium actually matched (see
   [Execution order](#6-queue-aware-execution-order)).
4. If the session leg fails after the premium matched, it **hedge-exits** the
   premium at the opposite side to cap the loss to the spread instead of the
   full stake.

Everything — intents, builds, placements, skips, failures — is appended to
`state/execbot_orders.jsonl` as an audit trail.

Detection is book-agnostic. A "Sky-premium vs Peach-session" arb is simply the
case where the matched session book is Peach. A leg on a book with no ready
placer is logged as a `skip`, never attempted.

---

## 2. The three books and their real mechanics

Verified live 2026-07-12.

| Book        | Leg it fills        | Placement path                                   | Fill mechanics                                                              | READY today |
|-------------|---------------------|--------------------------------------------------|-----------------------------------------------------------------------------|-------------|
| **SkyExch** | premium + session   | HTTP API replay (authenticated browser session)  | see below — two different endpoints                                          | **ready**   |
| **Peach**   | session             | page-driven UI automation on the CDP Chrome tab  | **matches INSTANTLY** (bookmaker book, no queue)                            | **ready**   |
| **TomExch** | session (+ line)    | Cloudflare-gated HTTP API via a real browser     | LINE = Betfair-clone exchange order book (can sit UNMATCHED); fancy = baked | **GATED**   |

### SkyExch — the two-leg book (`SkyExchPlacer`, `ready=True`)
- **Session leg = fancy** (`POST …/fancyBet`). **Asynchronous**: the POST
  returns a `tempId` in ~0.2s, the bet then sits ~5s at `WAITING` in the
  matching queue, then flips to `SUCCESS` (or a reject). We poll
  `queryFancyBetTempTxn` up to ~12s to know the real outcome. A fancy that
  returned a tempId is treated as filled unless it is explicitly rejected — a
  confirm TIMEOUT means submitted-but-unconfirmed, NOT failed.
- **Premium leg = sportsbook** (`POST …/sportsBookBet`). **Synchronous**: the
  POST itself BLOCKS ~9s and returns the final status plus match/unmatch
  tickets. This leg is an ORDER-BOOK bet — it can be accepted-but-**UNMATCHED**
  if there is no counterparty at the price.
- The cookie session (`state/sessions/skyexch.json`) authenticates both POSTs.
  A browser is needed only to read the premium `selectionId` off the DOM;
  everything else resolves from SkyExch's own query endpoints.

### Peach — the safe session leg (`PeachUiPlacer`, `ready=True`)
- Placed by driving the REAL bet in the authenticated CDP Chrome
  (`:9222`) game-details tab: click the session row's back(Yes)/lay(No) cell,
  type the stake (points) into the slip, click Submit; confirmation is a new row
  in the My-Bet list. The site's own JS builds/encrypts the request (Peach's API
  is AES-encrypted and is deliberately NOT reverse-engineered).
- Matches instantly — in a Sky-premium vs Peach-session arb, the legging risk
  lives entirely on the slow Sky premium leg.

### TomExch — GATED (`TomExchPlacer`, `ready=False`)
- Clean Betfair-style HTTP API (`POST …/place-orders` with a JWT bearer),
  but `betapi.tomexch.me` is Cloudflare-protected so the POST must go through a
  real browser request context (`TomLiveSession`).
- **Line markets are a Betfair clone**: exchange order book, **2% commission on
  winnings** (effective back return is `1 + (X-1)*0.98`), and the leg can sit
  UNMATCHED. Fancy markets (popular matches only) have commission baked into the
  rate like any session book.
- `ready=False` — Tom routes and DESCRIBES in dry-run but **refuses live sends**
  pending: an arb-leg marketId/selectionId resolver, poll_order eventId
  threading, and a validated live test. An arb with a Tom leg is surfaced as a
  skip until then.

---

## 3. Money units — POINTS, not rupees

Every book denominates in its own **points** (chips), and each point is worth a
different number of rupees. The `stake` field posted AND the max-stake/size a
book publishes are BOTH in that book's points.

| Book    | INR per point |
|---------|---------------|
| SkyExch | ₹10           |
| TomExch | ₹100          |
| Peach   | ₹0.25         |

The bot works internally in **INR only** (rails, stake split, exposure, size
caps) and converts at the edges (`points.py`):
- reading a published size → points × multiplier → INR;
- placing a stake → INR ÷ multiplier → points, done inside the placer just
  before the payload is built.

A book with an **unknown** points scale is refused, never guessed — sizing it
wrong is a silent multiplier-sized over-bet (e.g. `stake=100` to Sky would be
100 points = ₹1000, a 10× over-bet).

---

## 4. Safety gates

### Run-mode gates (the money switch)
| Mode        | Requires                                             | Behaviour                                             |
|-------------|------------------------------------------------------|-------------------------------------------------------|
| **DRY-RUN** | nothing (the default a fresh process starts in)      | detect + rail-check + describe. No browser, no send.  |
| **RESOLVE** | `EXECBOT_RESOLVE=1`                                   | opens the authed page, resolves real ids, BUILDS the exact requests, logs `ARB_BUILT`. **Sends nothing.** |
| **LIVE**    | `state/execbot_ARMED` exists **AND** `EXECBOT_LIVE=1` | places for real.                                      |

LIVE needs BOTH conditions, on purpose — neither a stray restart (which never
creates the armed file) nor a leftover env var alone can start spending. The
mode is printed loudly on start and on every heartbeat.

### Kill switch
Create **`state/execbot_KILL`** — checked every tick (and inside `rails.check`).
Its presence halts placement instantly. `run.py` exits; `__main__.py` idles
until the file is removed.

### The rails (`rails.py` — `check()` is the single gate)
Pure logic, no network. It computes the approved stake itself, so what gets bet
is exactly what the rails vetted. An arb must clear ALL of:

| Rail                        | Rule                                                                                         |
|-----------------------------|----------------------------------------------------------------------------------------------|
| kill switch                 | `state/execbot_KILL` absent                                                                   |
| edge floor                  | `edge_pct >= min_edge_pct`                                                                    |
| persistence                 | arb has been present `>= min_present_s` (kills 1-tick misscrapes)                             |
| reopen dedup                | a continuously-standing arb is ONE opportunity; re-place only after it's been absent `> reopen_gap_s` |
| session cap                 | `bets_this_session < max_bets_per_session` (counts only real attempts)                        |
| both legs publish a size    | if `require_both_sizes`, each leg must publish a fillable cap — UNLESS it is a UI-validated book (Peach), which validates limits on its own slip |
| stake fits both caps        | stake is scaled DOWN so it sits inside BOTH legs' published caps (never partial-fill one leg) |
| dynamic per-book min/max    | the scaled stake must clear each book's CURRENT published minimum (differs prematch vs in-play) and stay ≥ ₹1 |
| exposure cap                | `in_flight + premium_stake <= max_in_flight`                                                  |

### RailConfig defaults (current — the user's first-live-test values)
| Field                   | Default    | Meaning                                                              |
|-------------------------|------------|---------------------------------------------------------------------|
| `stake_per_arb`         | ₹100.0     | rupees risked per arb                                                |
| `min_edge_pct`          | 1.0 %      | skip sub-1% arbs (commission/noise floor)                           |
| `max_in_flight`         | ₹300.0     | premium stake allowed with leg-2 still pending                       |
| `max_bets_per_session`  | 40         | hard stop after N placement attempts this run                       |
| `require_both_sizes`    | True       | never bet blind on liquidity                                        |
| `min_present_s`         | 2.0 s      | arb must have persisted this long                                   |
| `reopen_gap_s`          | 5.0 s      | dedup / reopen gap for a standing arb                              |

Poll interval `POLL_S` = 0.5s. Everything above is a hard ceiling, not a
suggestion.

---

## 5. How to run

Run from `apps/edge_dashboard`.

```
# 1. DRY-RUN (default) — describe only, no browser, no send
python -m execbot.run

# 2. RESOLVE — opens the authed page, builds BOTH real requests, logs ARB_BUILT, sends nothing
EXECBOT_RESOLVE=1 python -m execbot.run

# 3. LIVE — real money. Needs the armed file AND the env var:
New-Item -ItemType File state/execbot_ARMED -Force      # (from repo root; deliberate arm step)
EXECBOT_LIVE=1 python -m execbot.run
```

**One-shot first live test:** `--stop-after N` exits after N *real* arbs are
placed. Use `--stop-after 1` to fire exactly one ₹100 arb, then stop.

**Guided launcher (RESOLVE):** `ops/execbot_session.ps1` brings the whole stack
up (odds `:8501` + session tab + edge `:8530`) and starts the bot in RESOLVE
mode in its own window. It never sets `EXECBOT_LIVE`, clears any stale KILL, and
warns (but does not delete) if an `execbot_ARMED` file is already present. It
also prints the exact steps to go LIVE afterwards.

**Recommended path to live:** run RESOLVE → eyeball the `ARB_BUILT` payloads in
`state/execbot_orders.jsonl` (confirm side / market / stake / points are right)
→ only then arm and go live, ideally with `--stop-after 1`.

**Watching:** `Get-Content state/execbot_orders.jsonl -Wait -Tail 20` (or
`tail -f`). Key events: `ARB_BUILT` (RESOLVE/dry build), `ARB_PLACED` (live
lock), `premium_unmatched`, `premium_UNCERTAIN`, `LEGGED`, `skip`.

**Stopping:** create `state/execbot_KILL`, or Ctrl-C.

---

## 6. Queue-aware execution order

Dictated by the live measurements (2026-07-12): the premium leg is the **slow**
one (~9s synchronous POST) AND the only one that can be accepted-but-UNMATCHED
(order book); the session leg is fast and, on a bookmaker book like Peach/Sky
fancy, always fills.

So `_execute` does, in order:

1. Commit the premium exposure to `in_flight` (it's the leg that can be left
   naked).
2. **Place the premium leg first** and BLOCK on its ~9s response.
   - `premium_failed` → release exposure, stop. No session leg.
   - `premium_UNCERTAIN` (send timed out/errored after the POST left — may be
     live server-side) → **hold** exposure, do NOT place the session leg, flag
     for manual verification.
   - `premium_unmatched` (accepted but sitting on the book) → release exposure,
     do NOT place the session leg (that would hedge a position we don't hold);
     TODO: cancel the unmatched order.
3. Only once the premium is confirmed **matched**, place the fast session leg.
   - session ok → both legs secured, `ARB_PLACED`, `placed_count++`.
   - session fails → position is **LEGGED**: immediately hedge-exit the premium
     at the opposite side (or a NAKED HOLD if no opposite quote exists).

The point: never fire the fast leg into a premium that hasn't actually taken.

---

## 7. Known risks / do-not

- **Peach keep-alive tab is an invariant.** NEVER navigate it and NEVER close
  the CDP browser. Navigation trips Peach's Cloudflare WAF; closing the browser
  kills the keep-alive Chrome. Placement is in-page clicks only, on whatever
  match that tab currently shows. Do not restart Peach to fix Peach — see
  `ops/PEACH.md` / the Peach runbook, and run `ops/peach_restart.ps1 -Status`
  first.
- **TomExch is gated (`ready=False`).** Do not expect Tom legs to place — they
  route and describe but refuse live. An arb with a Tom leg is a skip.
- **Deferred money-path limitation #1 — price drift.** The premium POST uses
  `isAcceptAnyOdds=1` with detection-time odds, so the ~9s fill can land at a
  worse price and erode the computed edge. A fresh-odds/price-guard is not yet
  built. Fix before scaling.
- **Deferred money-path limitation #2 — premium partial fills.** If a premium
  comes back with BOTH match and unmatch tickets (`matched=None`), the engine
  proceeds and places the FULL session leg, over-hedging the unmatched portion.
  Reliable partial-match sizing needs a real partial sample. Fix before scaling.
- **The only way a ₹100 test loses more than ₹100 is a placement bug** (wrong
  side / market / stake). That is why DRY-RUN is the default, every rail is
  enforced before any request, and LIVE requires the two-part arm. Keep it that
  way.
