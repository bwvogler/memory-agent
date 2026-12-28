"""The Tasks tab: the household's task ledger, filtered, sorted and counted.

Pure, like `app/kbview.py`: task dicts in, a dict out, no database. All three
pytest tiers are Python and none executes the served JavaScript, so every
decision that can live on this side of the wire is one that gets tested by
default - which tasks a filter keeps, in what order, and above all how many it
hides. `static/tasks.js` paints the result.

**A filter here hides tasks, and ADR 0018 says a view must never drop an
entry.** That rule is about an index that silently omits files that exist. A
ledger of ~100 tasks, most of them `deferred` signal evidence, needs a filter
to be usable at all, so the rule is kept in the form that matters: nothing is
hidden without saying so. Every active filter is reported with the number of
tasks it hides (`hidden`), the counts add up to exactly `total - shown`, and
the client draws each as a chip that one click removes. See the amendment in
`docs/decisions/0024`.

Each hidden task is counted once, against the first filter in `FILTER_ORDER`
that excludes it. Counting "everything this filter excludes" instead would
count a closed signal task twice and the numbers would not add up to what is
missing, which is the one thing the summary line has to get right.
"""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping, Sequence

# The label that `signals._file_signal` puts on every signal task. Hidden by
# default together with every `deferred` task: both are evidence for a
# reflection, not work for a person.
SIGNAL_LABEL = "signal"

# The status choices the tab offers. `active` (the default) is every status but
# `closed`; whether `deferred` is among them is the `quiet` toggle's business,
# so that one switch, and one count, covers all of the evidence. `ready` is
# kb.list_beads' definition: open, with no open blocker.
STATUS_CHOICES = (
    "active",
    "ready",
    "open",
    "in_progress",
    "deferred",
    "closed",
    "all",
)
DEFAULT_STATUS = "active"

SORT_CHOICES = ("priority", "newest", "updated")
DEFAULT_SORT = "priority"

# The order in which a hidden task is attributed to a filter. The toggle comes
# first because it hides the most and is the one a reader is most likely to
# forget is on.
FILTER_ORDER = ("quiet", "status", "label", "priority", "filed_by", "q")

# What a list row carries. No description: the text search runs here, and the
# detail route returns the description in full, so the list never ships ~100
# descriptions to draw ~100 titles.
LIST_FIELDS = (
    "id",
    "title",
    "status",
    "priority",
    "issue_type",
    "labels",
    "filed_by",
    "created_at",
    "updated_at",
    "closed_at",
)

# A search string is the reader's own, but it arrives in a URL and is matched
# against every task; there is no reason for it to be long.
MAX_QUERY_CHARS = 200


@dataclass(frozen=True)
class Filters:
    """What the reader asked for, already normalised. Defaults are the tab's
    landing view: open work, by priority, with deferred and signal tasks
    hidden."""

    status: str = DEFAULT_STATUS
    quiet: bool = True
    label: str | None = None
    priority: int | None = None
    filed_by: str | None = None
    q: str = ""
    sort: str = DEFAULT_SORT

    def as_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "quiet": self.quiet,
            "label": self.label,
            "priority": self.priority,
            "filed_by": self.filed_by,
            "q": self.q,
            "sort": self.sort,
        }


def _blank(value: str | None) -> str | None:
    value = (value or "").strip()
    return value or None


def normalise(
    *,
    status: str | None = None,
    quiet: str | bool | None = None,
    label: str | None = None,
    priority: str | int | None = None,
    filed_by: str | None = None,
    q: str | None = None,
    sort: str | None = None,
) -> Filters:
    """Query parameters to `Filters`. An unknown value falls back to the
    default rather than erroring, because the values come from a filter state
    the client saved, which can outlive the choices it was saved against."""
    status = (status or "").strip()
    if status not in STATUS_CHOICES:
        status = DEFAULT_STATUS
    sort = (sort or "").strip()
    if sort not in SORT_CHOICES:
        sort = DEFAULT_SORT
    if isinstance(quiet, str):
        quiet_on = quiet.strip().lower() not in {"0", "false", "no", "off"}
    else:
        quiet_on = True if quiet is None else bool(quiet)
    level: int | None
    try:
        level = None if priority in (None, "") else int(priority)
    except (TypeError, ValueError):
        level = None
    if level is not None and not 0 <= level <= 4:  # noqa: PLR2004 - the CHECK in kb._LEDGER_SCHEMA
        level = None
    return Filters(
        status=status,
        quiet=quiet_on,
        label=_blank(label),
        priority=level,
        filed_by=_blank(filed_by),
        q=(q or "").strip()[:MAX_QUERY_CHARS],
        sort=sort,
    )


def open_blockers(task: Mapping[str, Any]) -> int:
    """`kb._TASK_COLUMNS` calls it `dependency_count`: blockers not closed."""
    try:
        return int(task.get("dependency_count") or 0)
    except (TypeError, ValueError):
        return 0


def is_ready(task: Mapping[str, Any]) -> bool:
    return task.get("status") == "open" and not open_blockers(task)


def _labels(task: Mapping[str, Any]) -> list[str]:
    return [str(x) for x in task.get("labels") or []]


def is_quiet(task: Mapping[str, Any]) -> bool:
    """What the default toggle hides: deferred, or labelled `signal`."""
    return task.get("status") == "deferred" or SIGNAL_LABEL in _labels(task)


def _status_keeps(status: str, task: Mapping[str, Any]) -> bool:
    if status == "all":
        return True
    if status == "active":
        return task.get("status") != "closed"
    if status == "ready":
        return is_ready(task)
    return task.get("status") == status


def _matches_text(q: str, task: Mapping[str, Any]) -> bool:
    needle = q.casefold()
    return any(
        needle in str(task.get(key) or "").casefold()
        for key in ("id", "title", "description")
    )


def _predicates(
    f: Filters,
) -> list[tuple[str, Callable[[Mapping[str, Any]], bool]]]:
    """The active filters, in `FILTER_ORDER`, as (name, keeps-this-task)."""
    active: list[tuple[str, Callable[[Mapping[str, Any]], bool]]] = []
    if f.quiet:
        active.append(("quiet", lambda t: not is_quiet(t)))
    if f.status != "all":
        active.append(("status", lambda t: _status_keeps(f.status, t)))
    if f.label is not None:
        active.append(("label", lambda t: f.label in _labels(t)))
    if f.priority is not None:
        active.append(("priority", lambda t: t.get("priority") == f.priority))
    if f.filed_by is not None:
        active.append(("filed_by", lambda t: t.get("filed_by") == f.filed_by))
    if f.q:
        active.append(("q", lambda t: _matches_text(f.q, t)))
    return active


def _priority(task: Mapping[str, Any]) -> int:
    value = task.get("priority")
    return value if isinstance(value, int) else 4


def _sorted(tasks: list[Mapping[str, Any]], sort: str) -> list[Mapping[str, Any]]:
    # Timestamps are ISO-8601 strings from kb._task_row, all in one zone, so
    # they order as text. Sorting by id first makes ties stable either way.
    by_id = sorted(tasks, key=lambda t: str(t.get("id")))
    if sort == "newest":
        return sorted(by_id, key=lambda t: str(t.get("created_at") or ""), reverse=True)
    if sort == "updated":
        return sorted(by_id, key=lambda t: str(t.get("updated_at") or ""), reverse=True)
    # Priority, then age: the oldest of equally urgent work first.
    return sorted(by_id, key=lambda t: (_priority(t), str(t.get("created_at") or "")))


def _row(task: Mapping[str, Any]) -> dict[str, Any]:
    row = {key: task.get(key) for key in LIST_FIELDS}
    row["labels"] = _labels(task)
    row["open_blockers"] = open_blockers(task)
    row["ready"] = is_ready(task)
    return row


def facets(tasks: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """What the filter menus offer, counted over every task.

    Over every task, not the filtered ones: a menu that only offered labels
    still on screen could never take you anywhere new.
    """
    statuses = Counter(str(t.get("status")) for t in tasks)
    labels = Counter(label for t in tasks for label in set(_labels(t)))
    filers = Counter(str(t.get("filed_by")) for t in tasks if t.get("filed_by"))
    priorities = Counter(_priority(t) for t in tasks)
    return {
        "status": {s: statuses.get(s, 0) for s in sorted(statuses)},
        "ready": sum(1 for t in tasks if is_ready(t)),
        "quiet": sum(1 for t in tasks if is_quiet(t)),
        # Lists of pairs rather than objects: these keys are free text a turn
        # wrote, and a key named `__proto__` is a trap on the client's side.
        "labels": sorted(labels.items(), key=lambda kv: (-kv[1], kv[0])),
        "filed_by": sorted(filers.items(), key=lambda kv: (-kv[1], kv[0])),
        "priority": [[p, priorities.get(p, 0)] for p in range(5)],
    }


def build(tasks: Sequence[Mapping[str, Any]], f: Filters) -> dict[str, Any]:
    """The list the tab draws, and an account of everything it left out."""
    predicates = _predicates(f)
    hidden = Counter[str]()
    shown: list[Mapping[str, Any]] = []
    for task in tasks:
        for name, keeps in predicates:
            if not keeps(task):
                hidden[name] += 1
                break
        else:
            shown.append(task)
    shown = _sorted(shown, f.sort)
    return {
        "filters": f.as_dict(),
        "total": len(tasks),
        "shown": len(shown),
        # One entry per active filter, in the order the client draws them,
        # including a filter that happens to hide nothing: it is still on.
        "hidden": [{"filter": name, "count": hidden[name]} for name, _ in predicates],
        "tasks": [_row(t) for t in shown],
        "facets": facets(tasks),
    }
