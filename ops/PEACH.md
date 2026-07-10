# Peach: a stable connection

Peach cost ~40 minutes of downtime on 2026-07-09/10. Almost none of it was Peach's fault. Two of
the three faults were caused by *restarting to fix it*, and the fourth was invisible because we
were reading the wrong log. This is the process that prevents a repeat.

## The one rule

**Do not restart Peach to fix Peach.** Look first. `ops\peach_restart.ps1 -Status` answers, in
three lines, which of the four failure modes you have. Only one of them wants a restart.

```powershell
powershell -ExecutionPolicy Bypass -File ops\peach_restart.ps1 -Status
```

## Where the logs actually are

**Not** in `ops\logs\`. `live_dashboard.py:30` calls `logger.remove()` (loguru), which strips the
console sink, so `odds_err.log` holds only Streamlit's own noise. Everything Peach says goes to:

```
apps\odds_dashboard\live_dashboard.log
```

Reading it first would have saved most of that 40 minutes. To watch live:

```powershell
Get-Content 'apps\odds_dashboard\live_dashboard.log' -Wait -Tail 5 | Select-String '\[Peach\]'
```

## The four failure modes

| Symptom | What it is | What to do |
|---|---|---|
| `Home WAF-flagged (403)` / `WAF cooldown Ns` | Cloudflare rate rule on **that origin**. | Check the other origin (below). If both are blocked: **nothing** — it self-recovers, and every request extends it. |
| `opening tab...` forever, no other log lines | Wedged CDP. A hang, not a failure. | `peach_restart.ps1` (bounded by timeouts since `93230ef`, but a clean restart is faster) |
| `Page drifted to /home` | SPA re-routed. | Nothing; `_setup_page` re-navigates on the next tick. |
| `book_age` absent, no `[Peach]` lines at all | Scraper task never started (no keep-alive session). | `ops\stack.ps1` — it opens the tab. |

### 1. WAF cooldown — the one that bit hardest

Peach's WAF returns `403` on `/game-details/*` (and eventually on `/home`) once its rate rule trips.

**The block is PER-ORIGIN, not per-IP.** Measured 2026-07-10 15:56 through the *same* real Chrome,
seconds apart:

```
https://allpanelexch9.co  ->  HTTP 403, title "403 | WAF Block"
https://peachexch.com     ->  HTTP 200, login form present
```

So **when one origin is blocked, switch to the other** — point `config.PEACH_BASE_URL` at it and
restart. Each origin needs its own account (`PEACH_CREDS`). Only wait a cooldown out when *both*
are blocked. The persisted cooldown is origin-scoped: a block on one never throttles the other.

(Around 01:00 that same night both origins 403'd at once, which made the block *look* IP-wide. It
was a coincidence, and the earlier version of this file generalised from those two data points.)

**Never let a fingerprinted browser touch Peach.** `_run_site`'s old "last resort" fell back to
`launch_persistent_context` when `spawn_cdp_chrome()` timed out. That context carries the
automation markers Cloudflare scores on, so its first request to `/home` returned 403 and *set* a
cooldown. It traded "no data for 30s" for "no data for 10+ minutes, plus a flagged origin". Peach
now retries the CDP spawn instead, and the spawn opens `about:blank` (not `BASE_URL`) while a
cooldown is live, so it cannot refresh the rate rule behind the tab-open gate's back.

The cooldown is now **persisted** to `state\peach_waf_cooldown.json` and honoured by every
process. Before this, the 600s backoff lived in a local variable inside `_run_site`, so it died
with the process — and each restart re-navigated immediately, refreshing the rate rule. *That* is
how a 10-minute block becomes an hour: not the scraper hammering, but a human restarting.

`peach_restart.ps1` **refuses to run** while a cooldown is active. Let it expire. The scraper
retries by itself and clears the file on its first successful extract.

### 2. Wedged CDP — a hang is not a failure

Killing Streamlit while it holds the CDP connection to Peach's Chrome leaves that connection
half-open. The next process reconnects to the same wedged Chrome and its first `ctx.new_page()`
never returns. No exception is raised, so the retry, the WAF backoff and the 3-strike browser
restart are all unreachable; `ss.status` sits at `"opening tab..."` indefinitely while every other
book scrapes once a second.

Bounded now (30s / 180s / 180s), so it degrades into an ordinary tab-open failure. **Order still
matters** — kill Chrome *before* Streamlit, which is what the script does.

## Restarting, when you actually must

```powershell
powershell -ExecutionPolicy Bypass -File ops\peach_restart.ps1
```

It does, in this order, and nothing else is safe:

1. Kill **Peach's Chrome first** — so no half-dead CDP connection is left behind.
2. Kill Streamlit.
3. Kill the keep-alive Chrome — a tab pointed at a dead server holds no Streamlit session, and
   **Streamlit runs the scraper only for a live websocket session**.
4. Hand over to `stack.ps1`, which starts only what is down.

Then **watch, do not restart again**. Peach needs ~60–90s for Cloudflare clearance, login and SPA
navigation. Two restarts in a row is how the cooldown starts.

`-Force` overrides the cooldown refusal. You almost never want it. It is safe only because the
in-process gate now issues zero Peach requests while a cooldown is live.

## Facts worth not rediscovering

- **The green dot lies.** The dashboard renders Peach with a live dot and a `✓` off *snapshot
  presence*, not freshness. A book dead for 20 minutes looks healthy. Trust `book_age`.
- **`book_age` is stamped when the file is written.** If the export writer dies the file freezes
  and `book_age` freezes with it, so a book that last extracted an hour ago still reports `0.8s`.
  Always add the feed file's own age. (`Scrapers-Alive` in `stack.ps1` does; so does `-Status`.)
- **Never filter processes on a command-line string alone** — it matches the shell running the
  query. Match on `Name -eq 'chrome.exe'` / `'python.exe'` too. This defect has now appeared in
  `stack.ps1`, `shadow_session.ps1`, and twice in my own ad-hoc commands, each time killing the
  wrong thing.
- **Origin and credentials live in `config.py`** (`PEACH_BASE_URL`, `PEACH_CREDS`), deliberately
  uncommitted. `scrapers/peach.py` falls back to `peachexch.com` when the setting is absent.
  peachexch and its white labels serve the same SPA, DOM and backend event IDs, so switching is a
  config change, not a fork.
- **Demo login.** `PEACH_ALLOW_DEMO` is off by default. A demo account silently produces
  plausible-looking odds from the wrong book and clobbers the real session in the shared Chrome
  profile. If a login "succeeds" but the numbers look odd, check the account name first.
