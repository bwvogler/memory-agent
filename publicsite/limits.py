"""A small in-memory rate limit: so many events per key in a window.

One process, one machine, so a dict is the whole of it. It is not the
control on what a visitor may write - the database counts writes per visitor
and per site (site_api.statement_for). This only keeps one browser, or one
address guessing slugs, from holding the few database connections there are.
"""

from __future__ import annotations

import time
from collections import deque

MAX_KEYS = 20_000
_events: dict[str, deque[float]] = {}


def allow(key: str, limit: int, window_seconds: float) -> bool:
    """Count one event for `key`; False when it is over `limit` in the window."""
    now = time.monotonic()
    if len(_events) > MAX_KEYS:
        _events.clear()  # crude, and only ever reached under a flood
    events = _events.setdefault(key, deque())
    while events and now - events[0] > window_seconds:
        events.popleft()
    if len(events) >= limit:
        return False
    events.append(now)
    return True


def reset() -> None:
    _events.clear()
