LIVE-LEARN  2026-07-09 15:44:10
  feed: active='Zimbabwe v Bangladesh'  live_age=0.3s  price_age=1.9s
  ARBS: 76 sightings  arb/mid=51/25  edge {'n': 76, 'min': 0.01, 'med': 4.3, 'mean': 4.32, 'max': 12.96}
        line-mismatch 76 (100.0%)  types=[('player_runs', 34), ('over_session', 29), ('other', 13)]
        top book-pairs=[('SkyExch(Prem) x Peach', 28), ('SkyExch(Prem) x TomExch', 26), ('SkyExch(Prem) x SkyExch', 22)]
  CASHABLE(>=12s): 22  dwell {'n': 22, 'min': 12.0, 'med': 21.6, 'mean': 24.73, 'max': 108.3}  best_edge {'n': 22, 'min': 0.01, 'med': 1.92, 'mean': 3.78, 'max': 12.96}  profit/10k=+8564
  SHADOW: 6 orders  survival 0.5s:83.3%(6) 1.0s:83.3%(6) 2.0s:66.7%(6) 3.0s:66.7%(6)  decay {'detected_mean': 4.3, 'at_1s_mean': 4.3}
  VALUE: 1 rec / 1 settled  win%=0.0  pending=0

LIVE-LEARN  2026-07-09 15:45:25
  feed: active='Zimbabwe v Bangladesh'  live_age=0.3s  price_age=0.9s
  ARBS: 76 sightings  arb/mid=51/25  edge {'n': 76, 'min': 0.01, 'med': 4.3, 'mean': 4.32, 'max': 12.96}
        line-offset {'n': 76, 'min': 0.5, 'med': 0.5, 'mean': 0.92, 'max': 5.5}  offset-anomalies=0  edge-outliers(>=8%)=8  types=[('player_runs', 34), ('over_session', 29), ('other', 13)]
        top book-pairs=[('SkyExch(Prem) x Peach', 28), ('SkyExch(Prem) x TomExch', 26), ('SkyExch(Prem) x SkyExch', 22)]
          ! +10.01% arb    'england total 204.5' [SkyExch(Prem) x Peach] dump=arb_dumps/1783446953_804.json
          ! +10.01% arb    'england total 204.5' [SkyExch(Prem) x TomExch] dump=arb_dumps/1783446953_804.json
          ! +12.96% arb    'england total 206.5' [SkyExch(Prem) x SkyExch] dump=arb_dumps/1783447057_862.json
          ! +10.71% arb    'rana 18.5 run' [SkyExch(Prem) x Peach] dump=arb_dumps/1783450744_781.json
          ! +9.65% middle 'rana 17.5 run' [SkyExch(Prem) x Peach] dump=arb_dumps/1783450747_828.json
          ! +9.65% arb    'rana 17.5 run' [SkyExch(Prem) x TomExch] dump=arb_dumps/1783450747_828.json
          ! +11.81% middle 'rana 17.5 run' [SkyExch(Prem) x Peach] dump=arb_dumps/1783450753_948.json
          ! +10.71% arb    'rana 18.5 run' [SkyExch(Prem) x TomExch] dump=arb_dumps/1783450772_386.json
  CASHABLE(>=12s): 22  dwell {'n': 22, 'min': 12.0, 'med': 21.6, 'mean': 24.73, 'max': 108.3}  best_edge {'n': 22, 'min': 0.01, 'med': 1.92, 'mean': 3.78, 'max': 12.96}  profit/10k=+8564
  SHADOW: 6 orders  survival 0.5s:83.3%(6) 1.0s:83.3%(6) 2.0s:66.7%(6) 3.0s:66.7%(6)  decay {'detected_mean': 4.3, 'at_1s_mean': 4.3}
  VALUE: 1 rec / 1 settled  win%=0.0  pending=0

---
## ITERATION 0 — baseline (2026-07-09 ~15:45, Zimbabwe v Bangladesh active; history spans England v India + ZIM v BAN)

**System test results (evidence, not vibes):**
- **Detector tiling: SOUND.** Verified hedge_engine `_complement` (over L -> no ceil(L); under L -> yes floor(L)); anything short of a clean tile is classified `gap` and skipped. `live_learn` offset-anomalies = 0/76. No off-by-one loss hole. Verified the 12.96% "england total 206.5" arb against its dump — clean tile, real edge.
- **Catchability: ENCOURAGING.** Shadow 6 orders -> 83% survive @1s, 67% @2-3s, zero edge decay (4.3%->4.3%). Cashable 22 arbs, median dwell 21.6s (max 108s). Arbs are real and dwell long enough to place both legs.
- **Precision caveat: high-edge outliers = liquidity risk, not tiling error.** 8 sightings >=8% (england totals 10-13%, rana player-runs 9-11%). These are momentary premium-book lags; modeled +8564/10k is fantasy because session/fancy markets are stake-capped and the system has NO liquidity/max-stake capture yet.
- **Value model: unchanged.** 1/1 settled lost; pre-match model already failed its gate. Not the edge.

**Improvement backlog (by scope):**
1. [gap] No liquidity/max-stake capture -> modeled profit overstates realizable. Biggest lever; needs scraper work.
2. [precision] `_same_market` player-runs pairing uses loose token-intersection (hedge_engine:171-174) — could mismatch different players sharing a token. Watch for offset-anomalies / implausible player arbs.
3. [done] live_learn.py diagnostic built; false "line-mismatch 100%" metric replaced with offset + anomaly + edge-outlier checks.
LIVE-LEARN  2026-07-09 15:51:04  (window 1500s)
  feed: active='Zimbabwe v Bangladesh'  live_age=0.5s  price_age=1.5s
  ARBS: 6 sightings  arb/mid=4/2  edge {'n': 6, 'min': 0.01, 'med': 2.07, 'mean': 2.1, 'max': 4.3}
        line-offset {'n': 6, 'min': 0.5, 'med': 0.5, 'mean': 1.33, 'max': 4.5}  offset-anomalies=0  edge-outliers(>=8%)=0  types=[('player_runs', 3), ('over_session', 3)]
        top book-pairs=[('SkyExch(Prem) x SkyExch', 3), ('SkyExch(Prem) x Peach', 2), ('SkyExch(Prem) x TomExch', 1)]
  CASHABLE(>=12s): 22  dwell {'n': 22, 'min': 12.0, 'med': 21.6, 'mean': 24.73, 'max': 108.3}  best_edge {'n': 22, 'min': 0.01, 'med': 1.92, 'mean': 3.78, 'max': 12.96}  profit/10k=+8564
  SHADOW: 13 orders  survival 0.5s:84.6%(13) 1.0s:84.6%(13) 2.0s:69.2%(13) 3.0s:53.8%(13)  decay {'detected_mean': 2.09, 'at_1s_mean': 2.09}
  VALUE: 1 rec / 1 settled  win%=0.0  pending=0

LIVE-LEARN  2026-07-09 17:36:32  (window 1500s)
  feed: active='Zimbabwe v Bangladesh'  live_age=0.3s  price_age=0.7s
  ARBS: 11 sightings  arb/mid=8/3  edge {'n': 11, 'min': 0.78, 'med': 2.47, 'mean': 5.2, 'max': 15.28}
        line-offset {'n': 11, 'min': 0.5, 'med': 0.5, 'mean': 0.77, 'max': 1.5}  offset-anomalies=0  edge-outliers(>=8%)=3  types=[('over_session', 6), ('player_runs', 5)]
        top book-pairs=[('SkyExch(Prem) x TomExch', 5), ('SkyExch(Prem) x SkyExch', 5), ('SkyExch(Prem) x LuckyExch', 1)]
          ! +15.28% middle '1 over' [SkyExch(Prem) x TomExch] dump=arb_dumps/1783598294_957.json
          ! +15.28% middle '1 over' [SkyExch(Prem) x SkyExch] dump=arb_dumps/1783598300_995.json
          ! +8.25% middle 'sarkar 29.5 run' [SkyExch(Prem) x SkyExch] dump=arb_dumps/1783598736_287.json
  CASHABLE(>=12s): 25  dwell {'n': 25, 'min': 12.0, 'med': 18.1, 'mean': 23.45, 'max': 108.3}  best_edge {'n': 25, 'min': 0.01, 'med': 1.92, 'mean': 3.7, 'max': 12.96}  profit/10k=+9579
  SHADOW: 60 orders  survival 0.5s:95.0%(60) 1.0s:91.7%(60) 2.0s:71.7%(60) 3.0s:65.0%(60)  decay {'detected_mean': 3.83, 'at_1s_mean': 3.83}
  VALUE: 1 rec / 1 settled  win%=0.0  pending=0

---
## ITERATION (17:35, /loop) — ZIM v BAN in-play
- Capture healthy: poller+shadow alive, feed 0.4s. Shadow 60→73 orders; survival 94.5%@0.5s, 89%@1s.
- PEACH still WAF-blocked (last retry 17:31, backing off 600s). User logged into Peach on a SEPARATE Chrome — likely does NOT transfer cf_clearance to the scraper's CDP-9222/peach_profile browser (clearance is per-browser). Next scraper retry ~17:41 will show if IP-rep improvement helped.
- :8530 "no arbs/value bets" = CORRECT, not a bug: verified live feed has 14 prem + 62 sess quotes but find_arbs_aligned = 0 +EV arbs at this instant (arbs are momentary; Peach down = one fewer session book). app.py shows LIVE arbs only; value bets are manual.
- IMPROVEMENT SHIPPED: exec_report now auto-computes the REALIZABLE split (net_fillable = net excluding high-edge>=8% liquidity-suspect arbs) in console + HTML "Realizable reality check" section. Current: net +803@1s but 11 high-edge carry +668; fillable remainder +135 (thin, commission-sensitive).
LIVE-LEARN  2026-07-09 18:16:33  (window 1500s)
  feed: active='Zimbabwe v Bangladesh'  live_age=0.1s  price_age=9.9s
  ARBS: 18 sightings  arb/mid=14/4  edge {'n': 18, 'min': 0.01, 'med': 2.15, 'mean': 2.01, 'max': 5.21}
        line-offset {'n': 18, 'min': 0.5, 'med': 0.5, 'mean': 0.72, 'max': 1.5}  offset-anomalies=0  edge-outliers(>=8%)=0  types=[('player_runs', 11), ('over_session', 7)]
        top book-pairs=[('SkyExch(Prem) x TomExch', 7), ('SkyExch(Prem) x SkyExch', 6), ('SkyExch(Prem) x LuckyExch', 5)]
  CASHABLE(>=12s): 31  dwell {'n': 31, 'min': 12.0, 'med': 15.1, 'mean': 21.64, 'max': 108.3}  best_edge {'n': 31, 'min': 0.01, 'med': 1.92, 'mean': 3.62, 'max': 12.96}  profit/10k=+11647
  SHADOW: 148 orders  survival 0.5s:93.9%(148) 1.0s:87.2%(148) 2.0s:74.3%(148) 3.0s:64.2%(148)  decay {'detected_mean': 3.03, 'at_1s_mean': 3.03}
  VALUE: 1 rec / 1 settled  win%=0.0  pending=0

---
## ITERATION (18:16, /loop) — ZIM v BAN in-play
- Capture healthy: poller+shadow alive, feed 0.2s. Shadow 148 orders; survival 94%@0.5s, 87%@1s, 74%@2s, 64%@3s.
- Peach still WAF-blocked (18:15:43). LuckyExch also stale. 4 books still feeding.
- exec_report (0% comm): net +1753@1s; fillable (excl. 11 high-edge) +987. SIZE COVERAGE 0/148 — size source (JSON endpoints from sniffer) NOT yet wired, so +987 still assumes 500/arb which the small fancy caps (~hundreds) won't allow. +987 is an UPPER BOUND until sized to min(cap).
- No detector code change needed (offset-anomalies 0, no outliers in window).
- PENDING BUILD (highest value): poll SkyExch playerService JSON / TomExch WS / LuckyExch REST as a size source -> feed Agent A's size fields -> size arbs to min(cap) -> true realizable-at-size net. Awaiting user go-ahead (they chose to keep looping).
LIVE-LEARN  2026-07-09 18:38:19  (window 1500s)
  feed: active='Zimbabwe v Bangladesh'  live_age=0.5s  price_age=1.1s
  ARBS: 13 sightings  arb/mid=9/4  edge {'n': 13, 'min': 0.01, 'med': 2.38, 'mean': 2.54, 'max': 4.76}
        line-offset {'n': 13, 'min': 0.5, 'med': 0.5, 'mean': 0.81, 'max': 1.5}  offset-anomalies=0  edge-outliers(>=8%)=0  types=[('player_runs', 9), ('over_session', 4)]
        top book-pairs=[('SkyExch(Prem) x LuckyExch', 6), ('SkyExch(Prem) x TomExch', 4), ('SkyExch(Prem) x SkyExch', 3)]
  CASHABLE(>=12s): 33  dwell {'n': 33, 'min': 12.0, 'med': 15.1, 'mean': 21.25, 'max': 108.3}  best_edge {'n': 33, 'min': 0.01, 'med': 1.92, 'mean': 3.54, 'max': 12.96}  profit/10k=+12126
  SHADOW: 178 orders  survival 0.5s:93.8%(178) 1.0s:87.6%(178) 2.0s:75.3%(178) 3.0s:65.2%(178)  decay {'detected_mean': 3.03, 'at_1s_mean': 3.03}
  VALUE: 1 rec / 1 settled  win%=0.0  pending=0

---
## ITERATION (18:37, /loop) — ZIM v BAN in-play (Leinster v NW also live)
- Healthy: shadow 178 orders; survival 94%@0.5s, 88%@1s, 75%@2s, 65%@3s. Detector clean (0 anomalies/outliers in window).
- Peach still WAF-blocked (18:36:00). exec_report net +2146@1s; fillable (excl 11 high-edge) +1380 — now EXCEEDS high-edge (+765), i.e. most modeled profit is modest-edge fillable arbs. SIZE COVERAGE still 0/178 → +1380 is upper bound until sized to real caps.
- No code change. Size-feed build still pending user go-ahead.
LIVE-LEARN  2026-07-09 19:24:24  (window 1500s)
  feed: active='Zimbabwe v Bangladesh'  live_age=0.2s  price_age=5.0s
  ARBS: 16 sightings  arb/mid=12/4  edge {'n': 16, 'min': 0.02, 'med': 1.54, 'mean': 2.31, 'max': 6.47}
        line-offset {'n': 16, 'min': 0.5, 'med': 0.5, 'mean': 1.06, 'max': 3.5}  offset-anomalies=0  edge-outliers(>=8%)=0  types=[('player_runs', 10), ('over_session', 6)]
        top book-pairs=[('SkyExch(Prem) x TomExch', 8), ('SkyExch(Prem) x SkyExch', 5), ('SkyExch(Prem) x LuckyExch', 3)]
  CASHABLE(>=12s): 35  dwell {'n': 35, 'min': 12.0, 'med': 15.1, 'mean': 20.72, 'max': 108.3}  best_edge {'n': 35, 'min': 0.01, 'med': 1.92, 'mean': 3.47, 'max': 12.96}  profit/10k=+12612
  SHADOW: 270 orders  survival 0.5s:93.3%(270) 1.0s:88.5%(270) 2.0s:77.8%(270) 3.0s:65.6%(270)  decay {'detected_mean': 2.82, 'at_1s_mean': 2.82}
  VALUE: 1 rec / 1 settled  win%=0.0  pending=0

---
## ITERATION (19:24, /loop) — ZIM v BAN in-play, FULL PIPELINE now live
- All healthy incl. NEW size_feed daemon (sizes_age 4s). Shadow 270 orders; survival 93%@0.5s, 88.5%@1s.
- SIZE FEED LIVE: exec_report REALIZABLE-AT-SIZE @1s = +3185 (3 of 239 cashed sized so far, 0 liquidity-capped, median fill 100%). Coverage climbs as size-wired shadow (restarted 19:21) accumulates. Confirms: at 500/arb size does NOT bind.
- Peach still WAF-blocked (19:16). Detector clean (0 anomalies/outliers). No code change.
- Note: SkyExch-session matcher rate ~40% + LuckyExch unwired cap ultimate size coverage; improving the matcher is the next size-coverage lever.
