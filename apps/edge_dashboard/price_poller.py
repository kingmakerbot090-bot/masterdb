"""
price_poller.py — headless capture of live exchange prices into price_history.jsonl.

Reads the live-odds feed (data/live/live_odds.json, via live_bridge.get_snapshot) every
few seconds and appends CHANGED prices via price_logger. No Streamlit/browser session
required, so capture continues as long as odds_dashboard is feeding the export — which
is the actual data source. This is the durable way to accumulate the priced dataset the
edge model needs (real EV vs an unknown vig).

Run detached:
    python price_poller.py            # logs a line each time it writes

Stop it by killing the process. Idempotent with price_logger's in-process dedup, so it
only writes when a line or its yes/no rate actually moves.
"""
from __future__ import annotations

import time

import live_bridge
import price_logger
import arb_logger

INTERVAL_S = 3          # poll cadence; export refreshes ~2x/sec so this loses nothing
_IDLE_LOG_EVERY = 100   # heartbeat line every N idle polls so the log shows it's alive


def main() -> None:
    total = 0
    idle = 0
    print(f"price_poller: watching {price_logger._OUT}", flush=True)
    while True:
        try:
            snap = live_bridge.get_snapshot()          # None if feed stale/absent
            if snap is not None and snap.rows:
                n = price_logger.log_snapshot(snap)
                a = arb_logger.log_arbs(snap)          # also record +EV arb opportunities
                if a:
                    print(f"[{time.strftime('%H:%M:%S')}] ARB x{a} logged -> arb_history.jsonl "
                          f"(match={snap.match})", flush=True)
                if n:
                    total += n
                    idle = 0
                    print(f"[{time.strftime('%H:%M:%S')}] +{n} rows "
                          f"(total {total}) match={snap.match}", flush=True)
                else:
                    idle += 1
            else:
                idle += 1
            if idle and idle % _IDLE_LOG_EVERY == 0:
                print(f"[{time.strftime('%H:%M:%S')}] idle (feed stale or no changes), "
                      f"total {total}", flush=True)
        except Exception as e:                          # never die on a transient error
            print(f"[{time.strftime('%H:%M:%S')}] err: {e}", flush=True)
        time.sleep(INTERVAL_S)


if __name__ == "__main__":
    main()
