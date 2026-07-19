"""Run the execution bot against the live feed.

Three modes, escalating, each a deliberate gate — you cannot fall UP into a hotter one by accident:

  1. DRY-RUN (default)     : detect + rail-check only. Describes intents; opens no browser, sends
                             nothing. `python -m execbot.run`
  2. RESOLVE (guarded)     : EXECBOT_RESOLVE=1. Opens the authenticated page, resolves BOTH legs'
                             real ids off live data, and BUILDS the exact requests — logging them as
                             ARB_BUILT so you can eyeball the bytes. Still sends nothing.
                             `EXECBOT_RESOLVE=1 python -m execbot.run`
  3. LIVE (real money)     : needs BOTH the armed file (state/execbot_ARMED) AND EXECBOT_LIVE=1.
                             Places for real, ₹ per the rail config. Drop state/execbot_KILL to stop.

Watch it: `tail -f state/execbot_orders.jsonl`. Kill it: create state/execbot_KILL, or Ctrl-C.
"""
from __future__ import annotations

import argparse
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))   # apps/edge_dashboard
sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "..", "odds_dashboard"))

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")     # ₹ on Windows cp1252
except Exception:
    pass

from execbot import rails
from execbot.engine import ExecBot, POLL_S


def _mode_banner(cfg: rails.RailConfig) -> str:
    mode = rails.resolved_mode()
    resolving = os.environ.get("EXECBOT_RESOLVE") == "1"
    if mode == rails.LIVE:
        tag = "LIVE — REAL MONEY"
    elif resolving:
        tag = "RESOLVE (guarded dry-run: builds real requests, sends nothing)"
    else:
        tag = "DRY-RUN (describe only, no browser, no send)"
    return (f"execbot :: {tag}\n"
            f"  stake/arb=₹{cfg.stake_per_arb:g}  min_edge={cfg.min_edge_pct:g}%  "
            f"max_in_flight=₹{cfg.max_in_flight:g}  session_cap={cfg.max_bets_per_session} bets\n"
            f"  armed_file={'YES' if rails._ARMED_FILE.exists() else 'no'}  "
            f"EXECBOT_LIVE={os.environ.get('EXECBOT_LIVE', '')!r}  "
            f"kill_file={'ENGAGED' if rails.kill_engaged() else 'clear'}")


def main():
    ap = argparse.ArgumentParser(description="Run the execution bot against the live feed.")
    ap.add_argument("--stop-after", type=int, default=0,
                    help="exit after this many REAL arbs are placed (0 = unlimited). Use 1 for the "
                         "first live test: fire exactly one ₹100 arb, then stop.")
    args = ap.parse_args()

    cfg = rails.RailConfig()
    bot = ExecBot(cfg)
    print(_mode_banner(cfg), flush=True)
    if rails.resolved_mode() == rails.LIVE:
        lim = f"will STOP after {args.stop_after} placement(s)" if args.stop_after else "UNLIMITED (rail caps apply)"
        print(f"  >>> LIVE mode is armed. Real bets will be placed — {lim}. Ctrl-C or touch "
              "state/execbot_KILL to stop. <<<", flush=True)
    last_beat = 0.0
    try:
        while True:
            if rails.kill_engaged():
                print("kill switch engaged — stopping.", flush=True)
                break
            try:
                bot.poll()
            except Exception as exc:                 # a bad tick must not kill the loop
                print(f"[poll error] {exc!r}", flush=True)
            if args.stop_after and bot.placed_count >= args.stop_after:
                print(f"placed {bot.placed_count} arb(s) — --stop-after reached, stopping.", flush=True)
                break
            now = time.time()
            if now - last_beat >= 15:                # heartbeat so a quiet loop still shows life
                s = bot.stats()
                print(f"[{time.strftime('%H:%M:%S')}] mode={s['mode']} bets={s['bets']} "
                      f"placed={bot.placed_count} in_flight=₹{s['in_flight']:g}", flush=True)
                last_beat = now
            time.sleep(POLL_S)
    except KeyboardInterrupt:
        print("\ninterrupted — shutting down.", flush=True)
    finally:
        for sess in (bot.live, bot.peach, bot.tom):
            if sess is not None:
                try: sess.close()
                except Exception: pass


if __name__ == "__main__":
    main()
