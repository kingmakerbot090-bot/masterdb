"""execbot — real-money arb execution.

Structure:
  rails.py    safety gate (pure logic; nothing here touches the network) + tests cover it
  placer.py   per-exchange bet-placement interface + a SkyExch stub (request shape TBD)
  engine.py   the auto-fire loop: detect -> rail-check -> place premium -> place session
              -> hedge-exit if the second leg fails. DRY-RUN by default; LIVE only when armed.
  capture.py  read-only network capture harness (run tomorrow while ONE manual bet is placed,
              to record the real placement request that fills the SkyExch placer stub)

Safety model (why it is built this way): the only way a ₹100 test loses more than ₹100 is a
PLACEMENT BUG (wrong side / wrong market / wrong stake). So the engine ships DRY-RUN, every rail is
enforced before a single request goes out, and LIVE requires an explicit armed file that a restart
does not create. See rails.RailConfig for the numbers the user chose (₹100/arb, auto-fire).
"""
