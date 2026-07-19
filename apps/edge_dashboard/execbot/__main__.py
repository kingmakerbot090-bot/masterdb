"""Run the execution loop.  `python -m execbot`  (from apps/edge_dashboard).

DRY-RUN unless BOTH state/execbot_ARMED exists AND EXECBOT_LIVE=1 — see rails.resolved_mode().
It prints its mode LOUDLY on start and every heartbeat, because "which mode am I in" is the one
question you must never have to guess about a real-money bot.
"""
from __future__ import annotations

import time

from . import rails
from .engine import ExecBot, POLL_S


def main():
    bot = ExecBot()
    mode = rails.resolved_mode()
    banner = "!!! LIVE — REAL MONEY !!!" if mode == rails.LIVE else "DRY-RUN — places nothing"
    print(f"[execbot] starting | mode = {banner}")
    print(f"[execbot] rails: ₹{bot.cfg.stake_per_arb:.0f}/arb, in-flight cap ₹{bot.cfg.max_in_flight:.0f}, "
          f"{bot.cfg.max_bets_per_session} bets/session, min edge {bot.cfg.min_edge_pct}%, "
          f"persist {bot.cfg.min_present_s}s")
    print(f"[execbot] kill switch: touch state/execbot_KILL to halt")
    last_beat = 0.0
    while True:
        if rails.kill_engaged():
            print("[execbot] KILL switch engaged — idling (remove state/execbot_KILL to resume)")
            time.sleep(2.0)
            continue
        try:
            bot.poll()
        except Exception as exc:                        # never let one bad tick kill the loop
            print(f"[execbot] poll error: {exc!r}")
        now = time.time()
        if now - last_beat >= 10:
            s = bot.stats()
            print(f"[execbot {time.strftime('%H:%M:%S')}] mode={s['mode']} "
                  f"bets={s['bets']} in-flight=₹{s['in_flight']}")
            last_beat = now
        time.sleep(POLL_S)


if __name__ == "__main__":
    main()
