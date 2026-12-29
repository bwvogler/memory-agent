"""What one turn cost, out of what the CLI says its session has cost so far.

The CLI reports `total_cost_usd` and `model_usage` as running totals for the
SESSION, and a session outlives a turn: every later turn of a conversation
resumes it, and the totals come back with it. Measured, three turns with
`resume=` on one session (CLI 0.2.x): 0.0378, 0.0400, 0.0422 dollars, and a
per-model cache-write count of 18,696, 18,788, 18,865 - while `usage` on the
same three results was that turn's alone (18,696, 92, 77).

So a turn's own cost is the session's total now, less the total the turn
before it left behind. Recording the total as if it were the turn's, as this
app did at first, charges a conversation's first turn again on every later
one: production's ledger summed to $41 where the tokens came to about $17.

Pure, and its own module so the ledger (session_store) and the code that
observes a turn (signals) can both use it without importing each other.
"""

from __future__ import annotations

from typing import Any

# model_usage's counters, as this ledger names them. `cost_usd` rides along.
COUNTERS = (
    "input_tokens",
    "output_tokens",
    "cache_read_tokens",
    "cache_write_tokens",
)
# Float noise from the CLI's own arithmetic, not a session that started over.
_EPSILON = 1e-9
_PLACES = 10

Models = dict[str, dict[str, Any]]


def _number(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    return value


def _started_over(cost: float | None, base_cost: float | None) -> bool:
    """A total below the one before it is a new session, not a refund."""
    return cost is not None and base_cost is not None and cost < base_cost - _EPSILON


def _less(now: object, before: object) -> float | None:
    """One figure less its baseline. Unknown stays unknown, never zero."""
    current = _number(now)
    if current is None:
        return None
    base = _number(before)
    if base is None or current < base - _EPSILON:
        return current
    diff = current - base
    return int(diff) if isinstance(current, int) and isinstance(base, int) else diff


def _model_share(models: Models, base: Models) -> Models | None:
    share: Models = {}
    for name, entry in models.items():
        if not isinstance(entry, dict):
            continue
        before = base.get(name)
        before = before if isinstance(before, dict) else {}
        mine: dict[str, Any] = {
            key: _less(entry.get(key), before.get(key)) for key in COUNTERS
        }
        cost = _less(entry.get("cost_usd"), before.get("cost_usd"))
        mine["cost_usd"] = None if cost is None else round(cost, _PLACES)
        # A model the session used earlier and this turn did not is still in
        # the session's totals, unchanged. It is not part of this turn.
        if any(mine[key] for key in (*COUNTERS, "cost_usd")):
            share[name] = mine
    return share or None


def turn_share(
    cost: float | None,
    models: Models | None,
    base_cost: float | None,
    base_models: Models | None,
) -> tuple[float | None, Models | None]:
    """This turn's cost and per-model split, given the session's totals now
    (`cost`, `models`) and as the turn before left them (`base_*`).

    No baseline - a session's first turn, or one whose predecessor recorded
    nothing - means the totals are the turn's own. So does a total lower than
    its baseline: the session started over, and the old one is not owed.
    """
    fresh = base_cost is None and not base_models
    if fresh or _started_over(cost, base_cost):
        base_cost, base_models = None, None
    mine = _less(cost, base_cost)
    return (
        None if mine is None else round(mine, _PLACES),
        _model_share(models, base_models or {}) if models else None,
    )
