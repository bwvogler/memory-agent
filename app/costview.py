"""The Costs view: what turns cost, cut the ways that show where it went.

Pure, like `app/kbview.py` and `app/taskview.py`: ledger rows in, a dict out,
no database and no clock of its own. All three pytest tiers are Python and
none executes the served JavaScript, so the arithmetic lives here, where it is
tested by default, and `static/costs.js` only paints.

Three rules shape it.

**Unknown is not zero.** A turn recorded before the cost columns existed, or
one that died before the CLI reported a result, has no figure. It is counted
(`turns`) and never priced: every sum is beside a `costed`, and a median is
over the costed turns only.

**A filter hides turns, and says how many.** The same rule `taskview` keeps:
`total` is every turn in the range, `shown` is what the filters left.

**No price table.** Dollars are the CLI's own (`turn_outcomes.cost_usd`,
already the turn's share - see `app/costing.py`). The one place a number about
pricing appears is `WEIGHTS`, and those are ratios between kinds of token,
which have held across every model this app has run, not prices. They exist
for a single check: a turn whose cost is far out of line with its own tokens
means the accounting is wrong, which is how a ledger that charged each turn
its whole session's total went unnoticed for a fortnight.
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from statistics import median
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Mapping, Sequence

Row = dict[str, Any]

RANGES = {"7d": 7, "30d": 30, "90d": 90, "all": None}
DEFAULT_RANGE = "30d"
BUCKETS = ("day", "week")
GROUPS = ("kind", "model", "effort", "person", "conversation", "skill", "outcome")
# A turn can read several skills, and its cost is shown against each: those
# rows are not shares of one total and must not be added up.
OVERLAPPING = frozenset({"skill"})
# What two dates may span. The ledger began in 2026; five years is more bars
# than a chart can show, and still a bounded number of them.
EARLIEST_DAY = date(2025, 1, 1)
MAX_CUSTOM_DAYS = 1830
FILTERS = ("kind", "model", "person", "outcome")
# More series than this in one chart cannot be told apart; the rest are summed.
MAX_SERIES = 8
OTHER = "other"
TOP_TURNS = 25
MAX_FILTER_VALUES = 20
MAX_VALUE_CHARS = 200

TOKENS = ("input_tokens", "cache_read_tokens", "cache_write_tokens", "output_tokens")

# What one token of each kind costs relative to one uncached input token.
# Ratios, not prices: see the module docstring. A cache write is 1.25x on the
# five-minute lifetime and 2x on the hour; the CLI writes to the hour's.
WEIGHTS = {
    "input_tokens": 1.0,
    "cache_read_tokens": 0.1,
    "cache_write_tokens": 2.0,
    "output_tokens": 5.0,
}

SHORT_WRITE = 1.25

# The prompt cache the CLI writes lasts an hour. A turn that starts later than
# that after the last one in its conversation pays to write the history again.
COLD_AFTER = timedelta(hours=1)
# Below this share of a resumed turn's prompt read from cache, something is
# invalidating the prefix.
LOW_CACHE_HIT = 0.5
# Fewer comparable turns than this and "unusual" means nothing.
MIN_FOR_OUTLIERS = 5
# A turn is out of line at this many times its group's median rate.
RATE_OUTLIER = 2.5
CHECK_ROWS = 10


@dataclass(frozen=True)
class Params:
    """What the reader asked to see, normalised. Unknown values fall back."""

    range: str
    start: datetime | None
    end: datetime
    bucket: str
    group: str
    filters: dict[str, tuple[str, ...]]

    def as_dict(self) -> dict[str, Any]:
        return {
            "range": self.range,
            "from": self.start.date().isoformat() if self.start else None,
            "to": (self.end - timedelta(days=1)).date().isoformat(),
            "bucket": self.bucket,
            "group": self.group,
            "filters": {k: list(v) for k, v in self.filters.items() if v},
        }

    @property
    def previous_start(self) -> datetime | None:
        """Where the equal range before this one begins. None for `all`."""
        return self.start - (self.end - self.start) if self.start else None


def _day(text: object) -> date | None:
    if not isinstance(text, str):
        return None
    try:
        return date.fromisoformat(text.strip())
    except ValueError:
        return None


def _midnight(day: date) -> datetime:
    return datetime(day.year, day.month, day.day, tzinfo=UTC)


def _values(raw: object) -> tuple[str, ...]:
    if isinstance(raw, str):
        raw = [raw]
    if not isinstance(raw, list | tuple):
        return ()
    seen: dict[str, None] = {}
    for item in raw:
        if isinstance(item, str) and item.strip():
            seen[item.strip()[:MAX_VALUE_CHARS]] = None
    return tuple(seen)[:MAX_FILTER_VALUES]


def _choice(raw: Mapping[str, Any], name: str, allowed: Iterable[str]) -> str | None:
    value = raw.get(name)
    return value if isinstance(value, str) and value in allowed else None


def normalise(raw: Mapping[str, Any], now: datetime) -> Params:
    """`raw` is the query string: nothing in it is trusted, and nothing in it
    is an error. A value this view does not offer becomes the default, so a
    stale link still opens."""
    today = _midnight(now.astimezone(UTC).date())
    end = today + timedelta(days=1)
    start_day, end_day = _day(raw.get("from")), _day(raw.get("to"))
    name = _choice(raw, "range", RANGES) or DEFAULT_RANGE
    # Bounded: a date in the year 1000 overflowed the earlier period's start,
    # and one in 1100 built a third of a million empty bars.
    if (
        start_day
        and end_day
        and EARLIEST_DAY <= start_day <= end_day <= today.date()
        and (end_day - start_day).days < MAX_CUSTOM_DAYS
    ):
        name = "custom"
        start: datetime | None = _midnight(start_day)
        end = _midnight(end_day) + timedelta(days=1)
    else:
        days = RANGES[name]
        start = end - timedelta(days=days) if days else None
    bucket = _choice(raw, "bucket", BUCKETS)
    if bucket is None:
        long = start is None or (end - start) > timedelta(days=45)
        bucket = "week" if long else "day"
    return Params(
        range=name,
        start=start,
        end=end,
        bucket=bucket,
        group=_choice(raw, "group", GROUPS) or "kind",
        filters={name: _values(raw.get(name)) for name in FILTERS},
    )


# --- one row -----------------------------------------------------------------


def _num(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    return value


def _models(row: Row) -> dict[str, dict[str, Any]]:
    models = row.get("models")
    if not isinstance(models, dict):
        return {}
    return {str(k): v for k, v in models.items() if isinstance(v, dict)}


def main_model(row: Row) -> str | None:
    """The model that took most of the turn's money, or most of its output."""
    models = _models(row)
    if not models:
        return None

    def weight(name: str) -> tuple[float, float]:
        entry = models[name]
        return (_num(entry.get("cost_usd")) or 0, _num(entry.get("output_tokens")) or 0)

    return max(sorted(models), key=weight)


def tokens_of(row: Mapping[str, Any]) -> dict[str, int]:
    return {key: int(_num(row.get(key)) or 0) for key in TOKENS}


def cache_hit_share(tokens: Mapping[str, float]) -> float | None:
    """How much of the prompt was read from cache. None with no prompt."""
    prompt = sum(tokens.get(key, 0) for key in TOKENS if key != "output_tokens")
    return tokens.get("cache_read_tokens", 0) / prompt if prompt else None


def weighted_tokens(row: Mapping[str, Any]) -> float:
    """A turn's tokens as so many uncached input tokens' worth."""
    weight = sum(WEIGHTS[key] * (_num(row.get(key)) or 0) for key in TOKENS)
    hour = _num(row.get("cache_write_1h_tokens"))
    if hour is not None:
        # The split is known: what did not go to the hour's cache went to the
        # five-minute one, at 1.25x and not 2x.
        short = max((_num(row.get("cache_write_tokens")) or 0) - hour, 0)
        weight -= (WEIGHTS["cache_write_tokens"] - SHORT_WRITE) * short
    return weight


def seconds_of(row: Row) -> float | None:
    """How long a conversation turn ran. Other turns keep no clock."""
    started, ended = row.get("started_at"), row.get("ended_at")
    if (
        isinstance(started, datetime)
        and isinstance(ended, datetime)
        and ended >= started
    ):
        return (ended - started).total_seconds()
    return None


def gap_of(row: Row) -> timedelta | None:
    """Time since the turn before it in the same conversation ended."""
    started, before = row.get("started_at"), row.get("prev_ended_at")
    if isinstance(started, datetime) and isinstance(before, datetime):
        return started - before
    return None


def failed(row: Row) -> bool:
    """Paid for, and not what anyone wanted: anything that did not end `ok`."""
    return row.get("outcome") != "ok"


def _field(row: Row, name: str) -> str:
    value = row.get(name)
    return value if isinstance(value, str) and value else "unknown"


def _keys(row: Row, group: str) -> list[tuple[str, str]]:
    """The (key, label) pairs a row is counted under for a grouping."""
    if group == "model":
        return [(name, name) for name in sorted(_models(row))] or [
            ("not reported", "not reported")
        ]
    if group == "skill":
        skills = [s for s in row.get("skills") or [] if isinstance(s, str)]
        return [(s, s) for s in sorted(skills)] or [("no skill read", "no skill read")]
    if group == "conversation":
        conversation = row.get("conversation_id")
        if not isinstance(conversation, str):
            return [("none", "not in a conversation")]
        title = row.get("title")
        return [
            (conversation, title if isinstance(title, str) and title else "untitled")
        ]
    if group == "effort":
        effort = row.get("effort")
        return (
            [(effort, effort)]
            if isinstance(effort, str) and effort
            else [("not reported", "not reported")]
        )
    value = _field(row, group)
    return [(value, value)]


def _share(row: Row, group: str, key: str) -> Row:
    """The part of a row that belongs to one group key.

    Only a model takes less than the whole turn: the CLI divides a turn's
    money and tokens by model, and that division is exact.
    """
    if group != "model" or key not in _models(row):
        return row
    return {**row, **dict.fromkeys(TOKENS), "cost_usd": None, **_models(row)[key]}


# --- sums --------------------------------------------------------------------


def _percentile(sorted_values: Sequence[float], q: float) -> float | None:
    if not sorted_values:
        return None
    at = (len(sorted_values) - 1) * q
    low = int(at)
    high = min(low + 1, len(sorted_values) - 1)
    return sorted_values[low] + (sorted_values[high] - sorted_values[low]) * (at - low)


def totals(rows: Iterable[Row]) -> dict[str, Any]:
    """Counts and sums over rows. `cost_usd` is over the `costed` ones."""
    turns = costed = failures = 0
    cost = 0.0
    rounds = 0
    tokens: dict[str, int] = dict.fromkeys(TOKENS, 0)
    costs: list[float] = []
    for row in rows:
        turns += 1
        failures += failed(row)
        rounds += int(_num(row.get("model_rounds")) or 0)
        for key, count in tokens_of(row).items():
            tokens[key] += count
        price = _num(row.get("cost_usd"))
        if price is not None:
            costed += 1
            cost += price
            costs.append(price)
    costs.sort()
    return {
        "turns": turns,
        "costed": costed,
        "failed": failures,
        "cost_usd": round(cost, 6),
        "median_cost_usd": _percentile(costs, 0.5),
        "p90_cost_usd": _percentile(costs, 0.9),
        "model_rounds": rounds,
        "tokens": tokens,
        "cache_hit_share": cache_hit_share(tokens),
    }


def _bucket_start(at: datetime, bucket: str) -> date:
    day = at.astimezone(UTC).date()
    return day - timedelta(days=day.weekday()) if bucket == "week" else day


def _buckets(params: Params, rows: Sequence[Row]) -> list[date]:
    """Every bucket in the range, so an empty day is a gap and not a join."""
    if params.start is not None:
        first = _bucket_start(params.start, params.bucket)
    elif rows:
        first = min(_bucket_start(row["recorded_at"], params.bucket) for row in rows)
    else:
        return []
    last = _bucket_start(params.end - timedelta(days=1), params.bucket)
    step = timedelta(days=7 if params.bucket == "week" else 1)
    out = []
    while first <= last:
        out.append(first)
        first += step
    return out


def _point(rows: Iterable[Row]) -> dict[str, Any]:
    t = totals(rows)
    return {
        "turns": t["turns"],
        "cost_usd": t["cost_usd"],
        "model_rounds": t["model_rounds"],
        "tokens": sum(t["tokens"].values()),
    }


def series(rows: Sequence[Row], params: Params) -> dict[str, Any]:
    """Each group's figures per bucket, biggest spender first, the tail summed."""
    buckets = _buckets(params, rows)
    cells: dict[str, dict[date, list[Row]]] = defaultdict(lambda: defaultdict(list))
    labels: dict[str, str] = {}
    for row in rows:
        at = _bucket_start(row["recorded_at"], params.bucket)
        for key, label in _keys(row, params.group):
            labels[key] = label
            cells[key][at].append(_share(row, params.group, key))
    spend = {
        key: sum(_num(r.get("cost_usd")) or 0 for rs in by.values() for r in rs)
        for key, by in cells.items()
    }
    ranked = sorted(
        cells, key=lambda k: (-spend[k], -sum(map(len, cells[k].values())), k)
    )
    kept, rest = ranked[:MAX_SERIES], ranked[MAX_SERIES:]
    groups = [
        {
            "key": key,
            "label": labels[key],
            "points": [_point(cells[key].get(b, ())) for b in buckets],
        }
        for key in kept
    ]
    if rest:
        groups.append(
            {
                "key": OTHER,
                "label": f"{len(rest)} more",
                "points": [
                    _point(r for key in rest for r in cells[key].get(b, ()))
                    for b in buckets
                ],
            }
        )
    by_bucket: dict[date, list[Row]] = defaultdict(list)
    for row in rows:
        by_bucket[_bucket_start(row["recorded_at"], params.bucket)].append(row)
    return {
        "buckets": [b.isoformat() for b in buckets],
        "groups": groups,
        # Every turn once, whatever the grouping: what an overlapping
        # grouping is drawn as, since its groups cannot be stacked.
        "total": [_point(by_bucket.get(b, ())) for b in buckets],
        "tokens": [totals(by_bucket.get(b, ()))["tokens"] for b in buckets],
        "additive": params.group not in OVERLAPPING,
        # Money and tokens divide exactly between a turn's models; the turn
        # itself and its rounds do not, and stand whole under each. So those
        # two measures cannot be stacked by model either.
        "additive_counts": params.group not in OVERLAPPING | {"model"},
    }


def _by_spend(line: Mapping[str, Any]) -> tuple[float, int, str]:
    return (-float(line["cost_usd"]), -int(line["turns"]), str(line["label"]))


def breakdown(rows: Sequence[Row], group: str) -> list[dict[str, Any]]:
    """One line per group value, biggest spender first. Nothing is folded."""
    members: dict[str, list[Row]] = defaultdict(list)
    labels: dict[str, str] = {}
    for row in rows:
        for key, label in _keys(row, group):
            labels[key] = label
            members[key].append(_share(row, group, key))
    out: list[dict[str, Any]] = []
    for key, mine in members.items():
        t = totals(mine)
        out.append(
            {
                "key": key,
                "label": labels[key],
                **{k: t[k] for k in ("turns", "costed", "failed", "cost_usd")},
                "median_cost_usd": t["median_cost_usd"],
                "p90_cost_usd": t["p90_cost_usd"],
                "rounds_per_turn": t["model_rounds"] / t["turns"]
                if t["turns"]
                else None,
                "cache_hit_share": t["cache_hit_share"],
                "tokens": sum(t["tokens"].values()),
            }
        )
    return sorted(out, key=_by_spend)


def turn_line(row: Row, name_of: Callable[[str], str]) -> dict[str, Any]:
    """One turn as the table shows it. No prompt, no reply: ids and figures."""
    gap = gap_of(row)
    email = row.get("person")
    return {
        "turn_id": row.get("turn_id"),
        "at": row["recorded_at"].isoformat(),
        "kind": _field(row, "kind"),
        "outcome": _field(row, "outcome"),
        "person": name_of(email) if isinstance(email, str) and email else None,
        "conversation_id": row.get("conversation_id"),
        "title": row.get("title"),
        "cost_usd": _num(row.get("cost_usd")),
        "model_rounds": _num(row.get("model_rounds")),
        "seconds": seconds_of(row),
        "minutes_since_last": gap.total_seconds() / 60 if gap is not None else None,
        "tokens": tokens_of(row),
        "cache_write_1h_tokens": _num(row.get("cache_write_1h_tokens")),
        "cache_hit_share": cache_hit_share(tokens_of(row)),
        "effort": row.get("effort"),
        "skills": [s for s in row.get("skills") or [] if isinstance(s, str)],
        "models": {
            name: {"cost_usd": _num(entry.get("cost_usd")), **tokens_of(entry)}
            for name, entry in _models(row).items()
        },
    }


# --- checks ------------------------------------------------------------------


def _check(
    name: str,
    title: str,
    why: str,
    found: Sequence[Row],
    name_of: Callable[[str], str],
    *,
    cost: float | None = None,
    note: str | None = None,
) -> dict[str, Any]:
    spent = sum(_num(r.get("cost_usd")) or 0 for r in found) if cost is None else cost
    worst = sorted(found, key=lambda r: -(_num(r.get("cost_usd")) or 0))[:CHECK_ROWS]
    return {
        "id": name,
        "title": title,
        "why": why,
        "count": len(found),
        "cost_usd": round(spent, 6),
        "note": note,
        "turns": [turn_line(r, name_of) for r in worst],
    }


def _rate_outliers(rows: Sequence[Row]) -> list[Row]:
    """Turns whose cost is far above what their own tokens explain.

    Dollars per weighted token should be one number per model - its input
    price - whatever the mix of cached and fresh. A turn far above its model's
    median was charged for something its tokens do not show.
    """
    rates: dict[str, list[tuple[float, Row]]] = defaultdict(list)
    for row in rows:
        cost, weight = _num(row.get("cost_usd")), weighted_tokens(row)
        if cost and weight:
            rates[main_model(row) or "not reported"].append((cost / weight, row))
    out = []
    for group in rates.values():
        if len(group) < MIN_FOR_OUTLIERS:
            continue
        typical = median(rate for rate, _ in group)
        out += [row for rate, row in group if rate > typical * RATE_OUTLIER]
    return out


def _round_heavy(rows: Sequence[Row]) -> list[Row]:
    by_kind: dict[str, list[Row]] = defaultdict(list)
    for row in rows:
        if _num(row.get("model_rounds")) is not None:
            by_kind[_field(row, "kind")].append(row)
    out = []
    for group in by_kind.values():
        counts = sorted(r["model_rounds"] for r in group)
        limit = _percentile(counts, 0.9) if len(group) >= MIN_FOR_OUTLIERS else None
        out += [
            r
            for r in group
            if r.get("outcome") == "max_turns"
            or (limit is not None and r["model_rounds"] > limit)
        ]
    return out


def checks(rows: Sequence[Row], name_of: Callable[[str], str]) -> list[dict[str, Any]]:
    """The places money goes that nobody chose. Every check is always listed,
    with a count of zero when it found nothing: an absent check and a clean
    one must not look the same."""
    # A scheduled run resumes nothing: it starts a session of its own
    # (ADR 0030), so the gap since the chat's last turn says nothing about it.
    resumed = [
        r for r in rows if gap_of(r) is not None and r.get("kind") != "scheduled"
    ]
    cold = [r for r in resumed if (gap_of(r) or timedelta()) > COLD_AFTER]
    low = [
        r
        for r in resumed
        if (gap_of(r) or COLD_AFTER) <= COLD_AFTER
        # `is not None`, not truthiness: a share of exactly zero is the worst
        # case this check exists for, and an unknown share is not a low one.
        and (share := cache_hit_share(tokens_of(r))) is not None
        and share < LOW_CACHE_HIT
    ]
    wasted = [r for r in rows if failed(r)]
    scheduled = [r for r in rows if r.get("kind") == "scheduled"]
    reflections = [r for r in rows if r.get("kind") == "reflection"]
    uncosted = [r for r in rows if _num(r.get("cost_usd")) is None]
    side = [
        (row, name, entry)
        for row in rows
        for name, entry in _models(row).items()
        if name != main_model(row)
    ]
    side_cost = sum(_num(entry.get("cost_usd")) or 0 for _, _, entry in side)
    side_rows = list({id(row): row for row, _, _ in side}.values())
    rewritten = sum(tokens_of(r)["cache_write_tokens"] for r in cold)
    return [
        _check(
            "cold_resumes",
            "Cold resumes",
            "Started over an hour after the last turn in the same chat, so the "
            "prompt cache had expired and the history was written again.",
            cold,
            name_of,
            note=f"{rewritten:,} tokens written to cache again" if cold else None,
        ),
        _check(
            "low_cache_hit",
            "Low cache hit",
            "Resumed within the hour, yet under half the prompt came from "
            "cache. Something is changing the start of the prompt.",
            low,
            name_of,
        ),
        _check(
            "round_heavy",
            "Round-heavy turns",
            "More model rounds than nine in ten turns of their kind, or cut "
            "off at the round limit.",
            _round_heavy(rows),
            name_of,
        ),
        _check(
            "paid_for_nothing",
            "Paid for nothing",
            "Turns that were reverted, flagged, stopped, or ended in an error.",
            wasted,
            name_of,
        ),
        _check(
            "reflection",
            "Reflection",
            "What the agent spent reviewing its own turns.",
            reflections,
            name_of,
        ),
        _check(
            "scheduled",
            "Scheduled runs",
            "Turns a timer started, with nobody there.",
            scheduled,
            name_of,
        ),
        _check(
            "other_models",
            "Other models",
            "Spend on a model other than the turn's main one: subagents, and "
            "calls the CLI makes for itself.",
            side_rows,
            name_of,
            cost=side_cost,
        ),
        _check(
            "uncosted",
            "No cost recorded",
            "Turns with no figure: recorded before costs were kept, or ended "
            "before the CLI reported. Not free - unknown.",
            uncosted,
            name_of,
        ),
        _check(
            "rate_outliers",
            "Cost out of line with tokens",
            "Charged well over what the turn's own tokens explain, against "
            "other turns on the same model. Usually an accounting fault.",
            _rate_outliers(rows),
            name_of,
        ),
    ]


# --- turns that ran somewhere else --------------------------------------------


def outside(rows: Sequence[Row]) -> list[dict[str, Any]]:
    """Turns logged from other Claude apps, by app and account, most first.

    Beside the ledger and in none of its sums. They were not paid for here,
    nothing reported what they cost, and counting them would put turns with no
    figure into every "N of M costed" above. So there is no cost key to read
    as zero: a caller has the count, and what each app said about its model.
    """
    grouped: dict[tuple[str, str | None], list[Row]] = defaultdict(list)
    for row in rows:
        grouped[row["source"], row.get("account")].append(row)

    def tally(group: Sequence[Row], name: str) -> list[dict[str, Any]]:
        counts: dict[str, int] = defaultdict(int)
        for row in group:
            counts[row.get(name) or "not reported"] += 1
        ordered = sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))
        return [{"value": value, "turns": turns} for value, turns in ordered]

    return [
        {
            "source": source,
            "account": account,
            "turns": len(group),
            "unanswered": sum(1 for r in group if not r.get("replied")),
            "chats": len({r["conversation_id"] for r in group}),
            "models": tally(group, "model"),
            "efforts": tally(group, "effort"),
        }
        for (source, account), group in sorted(
            grouped.items(), key=lambda kv: (-len(kv[1]), kv[0][0], kv[0][1] or "")
        )
    ]


# --- the whole view ----------------------------------------------------------


def _matches(row: Row, filters: Mapping[str, tuple[str, ...]]) -> bool:
    for name, wanted in filters.items():
        if not wanted:
            continue
        have = set(_models(row)) if name == "model" else {_field(row, name)}
        if name == "model" and not have:
            have = {"not reported"}
        if not have & set(wanted):
            return False
    return True


def _choices(
    rows: Sequence[Row], name_of: Callable[[str], str]
) -> dict[str, list[dict[str, Any]]]:
    """What each filter can be set to: the values present in the range, with
    how many turns carry each, commonest first."""
    out: dict[str, list[dict[str, Any]]] = {}
    for name in FILTERS:
        counts: dict[str, int] = defaultdict(int)
        for row in rows:
            values = (
                sorted(_models(row)) or ["not reported"]
                if name == "model"
                else [_field(row, name)]
            )
            for value in values:
                counts[value] += 1
        out[name] = [
            {
                "value": value,
                "label": name_of(value)
                if name == "person" and value != "unknown"
                else value,
                "turns": count,
            }
            for value, count in sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))
        ]
    return out


def build(
    rows: Sequence[Row],
    params: Params,
    *,
    name_of: Callable[[str], str] = str,
    truncated: bool = False,
) -> dict[str, Any]:
    """Everything the Costs view draws.

    `rows` covers the range AND the equal range before it (see
    `Params.previous_start`), newest first or in any order; the earlier ones
    are only ever summed, for the "against the period before" figures.
    """
    # The store already bounds the rows; bounded again here so the figures
    # are the range's whatever a caller passes.
    rows = [r for r in rows if r["recorded_at"] < params.end]
    current = [
        r for r in rows if params.start is None or r["recorded_at"] >= params.start
    ]
    earlier = [
        r for r in rows if params.start is not None and r["recorded_at"] < params.start
    ]
    shown = [r for r in current if _matches(r, params.filters)]
    before = [r for r in earlier if _matches(r, params.filters)]
    top = sorted(shown, key=lambda r: -(_num(r.get("cost_usd")) or 0))[:TOP_TURNS]
    drawn, lines = series(shown, params), breakdown(shown, params.group)
    if params.group == "person":
        # Keyed by the address, which is what a filter is set to, and shown
        # by the name the household gave it.
        for line in [*drawn["groups"], *lines]:
            if line["key"] not in (OTHER, "unknown"):
                line["label"] = name_of(line["key"])
    return {
        "params": params.as_dict(),
        "total": len(current),
        "shown": len(shown),
        "truncated": truncated,
        "choices": _choices(current, name_of),
        "summary": totals(shown),
        "previous": totals(before) if params.start is not None else None,
        "series": drawn,
        "breakdown": lines,
        "turns": [turn_line(r, name_of) for r in top],
        "checks": checks(shown, name_of),
    }
