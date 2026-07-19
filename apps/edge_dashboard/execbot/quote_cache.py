"""Decouple READING from EXECUTION — the highest-leverage latency fix.

The problem it solves: the executor's fresh-price re-check used to RE-READ both books (a slow Peach DOM
scrape + Sky API) at commit time — several seconds — AND again after the Sky leg's ~5-8s match window.
By the time we re-validated, the edge had moved: `edge_gone_pre` or a legged naked position. That
re-read-at-commit latency is self-inflicted and is the #1 reason we have 0 confirmed captures.

The fix: a background QuoteReader continuously refreshes a QuoteCache in shared memory; the detector and
the executor's re-check READ the cache instantly instead of re-scraping. Crucially, the reader keeps the
cache fresh EVEN WHILE the executor is blocked on Sky's 8s match — so the post-Sky re-check is instant
and current, not a fresh multi-second scrape stacked on top of Sky's latency.

Safety kept intact:
  * STALENESS GUARD — a consumer asks for quotes only if `age <= max_age`; a stale/empty cache returns
    nothing so the caller FALLS BACK to a live read. We never commit on stale cached quotes (that would
    reintroduce the fake-arb-from-frozen-odds risk). Fresh cache = fast path; stale = correct slow path.
  * PLACEMENT PAUSE — a match being PLACED is paused in the reader, so the background thread never drives
    the Peach page while the UI placer is mid-bet-slip on it. Resumed on every exit path.

Pure + testable: QuoteReader takes read-fn callbacks, so nothing here imports Playwright.
"""
from __future__ import annotations

import threading
import time


class QuoteCache:
    """Thread-safe latest-quotes-per-match store. Reader PUTs; detector/executor GET instantly."""

    def __init__(self):
        self._lock = threading.Lock()
        self._data: dict = {}                       # match -> (ts, [quotes])

    def put(self, match: str, quotes, ts: float | None = None):
        ts = time.time() if ts is None else ts
        with self._lock:
            self._data[match] = (ts, list(quotes))

    def get(self, match: str):
        """(ts, quotes) or None."""
        with self._lock:
            return self._data.get(match)

    def age(self, match: str, now: float | None = None) -> float | None:
        e = self.get(match)
        if e is None:
            return None
        return (time.time() if now is None else now) - e[0]

    def fresh(self, match: str, max_age: float, now: float | None = None):
        """Cached quotes IF they are younger than max_age, else None (=> caller does a live read).
        This is the staleness guard: it makes the fast path safe."""
        e = self.get(match)
        if e is None:
            return None
        age = (time.time() if now is None else now) - e[0]
        if age > max_age:
            return None
        return list(e[1])

    def drop(self, match: str):
        with self._lock:
            self._data.pop(match, None)

    def matches(self) -> list:
        with self._lock:
            return list(self._data)


class QuoteReader(threading.Thread):
    """Background thread that continuously refreshes a QuoteCache. Each match maps to a read_fn()
    returning that match's current quotes (both books, already combined). A match can be PAUSED (skipped)
    while it's being placed on, so the reader never contends with the UI placer for the Peach page."""

    def __init__(self, cache: QuoteCache, read_fns: dict | None = None, interval: float = 1.5):
        super().__init__(daemon=True)
        self.cache = cache
        self.interval = interval
        self._lock = threading.Lock()
        self._read_fns: dict = dict(read_fns or {})     # match -> callable() -> quotes
        self._paused: set = set()
        self._stop = threading.Event()
        self.reads = 0
        self.errors = 0

    def set_matches(self, read_fns: dict):
        """Replace the watched set (call when matches roll in/out). Drops cache for gone matches."""
        with self._lock:
            gone = set(self._read_fns) - set(read_fns)
            self._read_fns = dict(read_fns)
        for m in gone:
            self.cache.drop(m)

    def pause(self, match: str):
        with self._lock:
            self._paused.add(match)

    def resume(self, match: str):
        with self._lock:
            self._paused.discard(match)

    def tick(self):
        """One refresh pass (public so tests can drive it deterministically without the thread)."""
        with self._lock:
            items = [(m, fn) for m, fn in self._read_fns.items() if m not in self._paused]
        for m, fn in items:
            try:
                self.cache.put(m, fn())
                self.reads += 1
            except Exception:
                self.errors += 1

    def run(self):
        while not self._stop.is_set():
            self.tick()
            self._stop.wait(self.interval)

    def stop(self):
        self._stop.set()
