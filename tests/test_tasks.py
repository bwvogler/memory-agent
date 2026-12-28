"""The work ledger as a table, and the `tasks` tools that reach it (ADR 0024).

The SQL itself runs in the container tier (tests/test_container.py), against
the real Postgres. What is pinned here is everything around it that decides
whether evidence survives the move from `bd`:

- a signal is born `deferred`, in one statement, so it never reaches `ready`;
- the import keeps every id, refuses to pick between two ledgers that share
  one, is one-shot, and makes the backlog and the shipped reconcile wait;
- the deferred-work Stop guard counts a `tasks` call as filing, and still
  blocks when nothing was filed;
- `bd`, still in the image for the import, is refused before a person could
  click Allow on it;
- no shipped skill still tells the agent to run `bd`.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import re
from pathlib import Path
from typing import Any

import pytest

from app import guards, kb, signals, tasks
from app.turns import Turn

ROOT = Path(__file__).resolve().parent.parent


# --- a recording connection ---------------------------------------------------


class FakeConn:
    """Records every statement; INSERT ... RETURNING id answers with the id."""

    def __init__(self, *, taken: set[str] | None = None, fail: bool = False):
        self.calls: list[tuple[str, tuple[Any, ...]]] = []
        self.taken = taken or set()
        self.fail = fail

    async def fetchval(self, sql: str, *args: Any, timeout: float | None = None):  # noqa: ASYNC109
        if self.fail:
            raise OSError("connection reset")
        self.calls.append((sql, args))
        if sql.lstrip().startswith("INSERT INTO public.tasks"):
            return None if args[0] in self.taken else args[0]
        return args[0] if args else None

    async def execute(self, sql: str, *args: Any, timeout: float | None = None):  # noqa: ASYNC109
        self.calls.append((sql, args))

    async def executemany(self, sql: str, rows: Any, timeout: float | None = None):  # noqa: ASYNC109
        self.calls.append((sql, tuple(rows)))


def fake_conn(monkeypatch, **kwargs: Any) -> FakeConn:
    conn = FakeConn(**kwargs)

    @contextlib.asynccontextmanager
    async def ledger_conn():
        yield conn

    monkeypatch.setattr(kb, "_ledger_conn", ledger_conn)
    return conn


# --- filing --------------------------------------------------------------------


def test_a_signal_is_born_deferred_in_one_statement(monkeypatch):
    """With bd this was create-then-update, and between the two the signal was
    `open` - in `ready`, the one place evidence must never be. Now the status
    rides on the INSERT, and there is no second statement to fail."""
    conn = fake_conn(monkeypatch)

    task_id = asyncio.run(
        kb.create_bead("u", "t", "body", labels=("signal",), status="deferred")
    )

    assert task_id is not None
    ((sql, args),) = conn.calls
    assert sql.lstrip().startswith("INSERT INTO public.tasks")
    assert args[3] == "deferred"
    assert args[6] == ["signal"]
    assert args[7] == "u"


def test_signals_still_file_deferred_through_the_table(monkeypatch):
    """The whole path, from signals.py down to the statement."""
    conn = fake_conn(monkeypatch)

    async def nothing_open(*_a, **_k):
        return []

    monkeypatch.setattr(kb, "list_beads", nothing_open)
    turn = Turn(id="t1", user_email="a@e.com")
    bead = asyncio.run(
        signals._file_signal("u", "Turn errored", "it broke", 1, ("error",), turn=turn)
    )

    assert bead is not None
    inserts = [
        a for s, a in conn.calls if s.lstrip().startswith("INSERT INTO public.tasks")
    ]
    assert [a[3] for a in inserts] == ["deferred"]
    assert signals.SIGNAL_LABEL in inserts[0][6]


def test_an_id_clash_tries_again(monkeypatch):
    suffixes = iter(["aaa", "bbb"])
    monkeypatch.setattr(kb, "_random_suffix", lambda _n: next(suffixes))
    conn = fake_conn(monkeypatch, taken={f"{kb.effective_beads_prefix()}-aaa"})

    task_id = asyncio.run(kb.create_bead("u", "t"))

    assert task_id == f"{kb.effective_beads_prefix()}-bbb"
    assert len(conn.calls) == 2


@pytest.mark.parametrize(
    ("settled", "length"), [("done", 3), ("blocked", 8), ("failed", 8)]
)
def test_ids_are_long_while_a_volume_ledger_waits(monkeypatch, settled, length):
    # Checked against the table only, a short id could take one a waiting
    # volume ledger holds and turn a blocked import into a permanent conflict.
    monkeypatch.setitem(kb._ledger_state, "import", settled)
    drawn: list[int] = []

    def suffix(n: int) -> str:
        drawn.append(n)
        return "x" * n

    monkeypatch.setattr(kb, "_random_suffix", suffix)
    fake_conn(monkeypatch)

    assert asyncio.run(kb.create_bead("u", "t"))
    assert drawn == [length]


def test_an_unknown_status_files_nothing(monkeypatch):
    conn = fake_conn(monkeypatch)

    assert asyncio.run(kb.create_bead("u", "t", status="blocked")) is None
    assert conn.calls == []


def test_an_unreachable_ledger_is_none_not_an_exception(monkeypatch):
    """Every caller - signals, evolve - is written to survive this."""
    fake_conn(monkeypatch, fail=True)

    assert asyncio.run(kb.create_bead("u", "t")) is None
    assert asyncio.run(kb.note_bead("u", "kb-1", "x")) is False


def test_blockers_are_edges_on_the_new_task(monkeypatch):
    conn = fake_conn(monkeypatch)

    task_id = asyncio.run(kb.create_bead("u", "t", blocked_by=("kb-a", "")))

    edges = [a for s, a in conn.calls if "task_blocks" in s]
    assert edges == [("kb-a", task_id)]


# --- the tools -------------------------------------------------------------------


def test_the_filing_tools_are_the_ones_the_stop_guard_counts():
    """guards.py cannot import tasks.py (it must load without the SDK)."""
    assert guards.FILING_TOOLS == tasks.FILING_TOOLS
    assert set(tasks.TOOLS) == {
        "mcp__tasks__add",
        "mcp__tasks__list",
        "mcp__tasks__update",
        "mcp__tasks__note",
    }


def test_add_files_as_the_turns_user(monkeypatch):
    seen: dict[str, Any] = {}

    async def create(user_slug, title, **kwargs):
        seen.update(user=user_slug, title=title, **kwargs)
        return "kb-new"

    monkeypatch.setattr(kb, "create_bead", create)
    out = asyncio.run(
        tasks.add(
            "alice",
            {
                "title": "Write the soup page",
                "description": "d",
                "labels": ["image"],
                "status": "deferred",
                "blocked_by": ["kb-x"],
            },
        )
    )

    assert "kb-new" in out["content"][0]["text"]
    assert not out.get("is_error")
    assert seen["user"] == "alice"
    assert seen["status"] == "deferred"
    assert seen["labels"] == ("image",)
    assert seen["blocked_by"] == ("kb-x",)


def test_a_filing_that_failed_is_said_to_the_agent(monkeypatch):
    """ADR 0024: a write that timed out must be reported to the turn, not
    logged and dropped - or the reply says "filed" over nothing."""

    async def unreachable(*_a, **_k):
        return None

    monkeypatch.setattr(kb, "create_bead", unreachable)
    out = asyncio.run(tasks.add("alice", {"title": "t", "description": "d"}))

    assert out["is_error"] is True
    assert "nothing was filed" in out["content"][0]["text"]


def test_list_ready_asks_for_ready(monkeypatch):
    seen: dict[str, Any] = {}

    async def listing(**kwargs):
        seen.update(kwargs)
        return [
            {
                "id": "kb-1",
                "title": "T",
                "status": "open",
                "priority": 1,
                "labels": [],
                "dependency_count": 0,
            }
        ]

    monkeypatch.setattr(kb, "list_beads", listing)
    out = asyncio.run(tasks.list_tasks({"ready": True}))

    assert seen["ready"] is True
    assert "kb-1" in out["content"][0]["text"]


def test_an_unknown_status_is_refused_with_the_list(monkeypatch):
    out = asyncio.run(tasks.update({"id": "kb-1", "status": "blocked"}))
    assert out["is_error"] is True
    assert "deferred" in out["content"][0]["text"]


def test_updating_a_missing_task_says_so(monkeypatch):
    async def missing(*_a, **_k):
        return False

    monkeypatch.setattr(kb, "update_task", missing)
    out = asyncio.run(tasks.update({"id": "kb-zz", "status": "closed"}))
    assert out["is_error"] is True
    assert "No task kb-zz" in out["content"][0]["text"]


def test_the_server_is_built_per_turn():
    server = tasks.tasks_server_for("alice")
    assert server["name"] == "tasks"


# --- the import --------------------------------------------------------------------

BD_EXPORT = "\n".join(
    json.dumps(r)
    for r in [
        {
            "_type": "issue",
            "id": "kb-1jh",
            "title": "first",
            "description": "d1",
            "status": "deferred",
            "priority": 1,
            "issue_type": "task",
            "created_at": "2026-12-28T04:02:50Z",
            "updated_at": "2026-12-28T04:02:50Z",
            "labels": ["signal", "x"],
        },
        {
            "_type": "issue",
            "id": "kb-mhf",
            "title": "second",
            "notes": "a note\nanother note",
            "status": "in_progress",
            "priority": 2,
            "issue_type": "task",
            "created_at": "2026-12-28T04:02:50Z",
            "updated_at": "2026-12-28T04:02:51Z",
            "dependencies": [
                {"issue_id": "kb-mhf", "depends_on_id": "kb-1jh", "type": "blocks"},
                {"issue_id": "kb-mhf", "depends_on_id": "kb-p", "type": "parent-child"},
            ],
        },
        {
            "_type": "issue",
            "id": "kb-cls",
            "title": "done",
            "status": "closed",
            "close_reason": "shipped",
            "closed_at": "2026-12-28T05:00:00Z",
        },
        {"_type": "issue", "id": "kb-blk", "title": "manual", "status": "blocked"},
        {"_type": "memory", "key": "not an issue"},
    ]
)


def test_the_import_keeps_every_id_status_and_edge():
    rows = {t.id: t for t in kb.parse_bd_export(BD_EXPORT, "alice")}

    assert set(rows) == {"kb-1jh", "kb-mhf", "kb-cls", "kb-blk"}
    assert rows["kb-1jh"].status == "deferred"
    assert rows["kb-1jh"].labels == ["signal", "x"]
    assert rows["kb-1jh"].filed_by == "alice"
    assert rows["kb-mhf"].status == "in_progress"
    assert rows["kb-mhf"].blocked_by == ["kb-1jh"]
    assert "a note\nanother note" in rows["kb-mhf"].notes
    assert any("parent-child" in n for n in rows["kb-mhf"].notes)
    assert rows["kb-cls"].close_reason == "shipped"
    assert rows["kb-cls"].closed_at is not None
    # bd's `blocked` is what an edge says; the old value is kept as a note.
    assert rows["kb-blk"].status == "open"
    assert any("blocked" in n for n in rows["kb-blk"].notes)


def test_bd_comments_are_imported_as_notes():
    # The volume ledger is read once; a comment not copied is lost for good.
    issue = {
        "id": "kb-c1",
        "title": "t",
        "notes": "the notes field",
        "comments": [
            {
                "author": "alice",
                "text": "first comment",
                "created_at": "2026-12-01T00:00:00Z",
            },
            {"author": "bob", "text": "", "created_at": "2026-12-02T00:00:00Z"},
            "not a dict",
        ],
    }
    (row,) = kb.parse_bd_export(json.dumps(issue), "alice")
    assert row.notes[0] == "the notes field"
    assert len(row.notes) == 2
    assert "alice" in row.notes[1]
    assert "first comment" in row.notes[1]


def test_a_line_that_will_not_parse_stops_the_import():
    """Skipping it would lose it for good: a source is never read twice."""
    with pytest.raises(ValueError, match="not JSON"):
        kb.parse_bd_export('{"id": "kb-1"}\n{truncated', "alice")


def test_an_id_in_two_ledgers_is_a_conflict_not_a_choice():
    a = kb.parse_bd_export(BD_EXPORT, "alice")
    b = kb.parse_bd_export(json.dumps({"id": "kb-1jh", "title": "other"}), "bob")

    assert kb.import_conflicts({"alice": a, "bob": b}, set()) == {
        "kb-1jh": ["alice", "bob"]
    }
    assert kb.import_conflicts({"alice": a}, {"kb-mhf"}) == {
        "kb-mhf": ["the table", "alice"]
    }
    assert kb.import_conflicts({"alice": a}, set()) == {}


def test_shipped_state_is_what_every_ledger_had_applied():
    assert kb.shipped_applied([{"a", "b"}, {"a"}, None]) == {"a"}
    # No state anywhere says nothing - it must not mean "everything applied".
    assert kb.shipped_applied([None, None]) == set()


@pytest.fixture
def volume(tmp_path, monkeypatch):
    """Two users' ledgers on a fake volume, a fake `bd export`, a fake table."""
    import dataclasses  # noqa: PLC0415

    monkeypatch.setattr(
        kb, "config", dataclasses.replace(kb.config, work_dir=str(tmp_path))
    )
    monkeypatch.setitem(kb._ledger_state, "state", "ready")
    monkeypatch.setitem(kb._ledger_state, "import", "unknown")
    exports = {"alice": BD_EXPORT, "bob": json.dumps({"id": "kb-bob", "title": "b"})}
    table: dict[str, Any] = {"imported": set(), "ids": set()}
    for slug in exports:
        (tmp_path / slug / ".beads").mkdir(parents=True)
    (tmp_path / "kb.git").mkdir()
    (tmp_path / "alice" / kb.SHIPPED_STATE_FILE).write_text('{"applied": ["kb-old"]}')

    async def fake_run(*argv, cwd=None, env=None, timeout=None):  # noqa: ASYNC109
        assert argv == ("bd", "export"), "the import only ever reads"
        assert cwd is not None
        out = exports.get(cwd.name)
        return (0, out, "") if out is not None else (1, "", "no database")

    async def fake_read(method, sql, *args):
        if "task_imports" in sql:
            return [{"source": s} for s in table["imported"]]
        return [{"id": i} for i in table["ids"] & set(args[0])]

    monkeypatch.setattr(kb, "_run", fake_run)
    monkeypatch.setattr(kb, "_read", fake_read)
    conn = fake_conn(monkeypatch)
    return table, exports, conn


def test_every_ledger_is_imported_once(volume):
    table, _exports, conn = volume

    result = asyncio.run(kb.import_volume_ledgers())

    assert result["import"] == "done"
    assert result["imported"] == {"alice": 4, "bob": 1}
    inserted = [
        row[0]
        for sql, rows in conn.calls
        if sql.startswith("INSERT INTO public.tasks")
        for row in rows
    ]
    assert sorted(inserted) == ["kb-1jh", "kb-blk", "kb-bob", "kb-cls", "kb-mhf"]
    sources = [a[0] for s, a in conn.calls if "task_imports" in s]
    assert sorted(sources) == ["alice", "bob"]
    # bob had no state file, so alice's alone decides.
    shipped = [r for s, rows in conn.calls if "task_shipped" in s for r in rows]
    assert shipped == [("kb-old",)]
    assert kb.import_settled()

    # The second boot reads nothing.
    table["imported"] = {"alice", "bob"}
    conn.calls.clear()
    assert asyncio.run(kb.import_volume_ledgers())["import"] == "done"
    assert conn.calls == []


def test_a_shared_id_blocks_the_whole_import_and_writes_nothing(volume):
    _table, exports, conn = volume
    exports["bob"] = json.dumps({"id": "kb-1jh", "title": "a different first"})

    result = asyncio.run(kb.import_volume_ledgers())

    assert result["import"] == "blocked"
    assert "kb-1jh" in result["detail"]
    assert conn.calls == []
    assert kb.ledger_status()["import"] == "blocked"
    assert not kb.import_settled()


def test_a_ledger_bd_cannot_read_fails_the_import_for_a_retry(volume):
    _table, exports, conn = volume
    del exports["bob"]

    assert asyncio.run(kb.import_volume_ledgers())["import"] == "failed"
    assert conn.calls == []


def test_no_ledgers_at_all_is_settled(tmp_path, monkeypatch):
    import dataclasses  # noqa: PLC0415

    monkeypatch.setattr(
        kb, "config", dataclasses.replace(kb.config, work_dir=str(tmp_path))
    )
    monkeypatch.setitem(kb._ledger_state, "state", "ready")

    async def no_imports(*_a):
        return []

    monkeypatch.setattr(kb, "_read", no_imports)
    assert asyncio.run(kb.import_volume_ledgers())["import"] == "none"
    assert kb.import_settled()


def test_the_backlog_is_not_overwritten_while_the_import_is_unsettled(monkeypatch):
    monkeypatch.setitem(kb._ledger_state, "import", "blocked")

    async def must_not_list(*_a, **_k):
        raise AssertionError("listed an unsettled ledger")

    monkeypatch.setattr(kb, "list_beads", must_not_list)
    assert asyncio.run(kb.export_backlog()) is False


# --- the guards -----------------------------------------------------------------


def _says(text: str) -> dict:
    return {
        "message": {"role": "assistant", "content": [{"type": "text", "text": text}]}
    }


def _calls(name: str, **tool_input: Any) -> dict:
    return {
        "message": {
            "role": "assistant",
            "content": [{"type": "tool_use", "name": name, "input": tool_input}],
        }
    }


_USER = {"message": {"role": "user", "content": "Add a page."}}


def test_a_tasks_call_counts_as_filing():
    rows = [_USER, _calls("mcp__tasks__add", title="x"), _says("Filed as follow-up.")]
    assert guards.unfiled_deferral(rows) is None


def test_reading_the_ledger_does_not_count_as_filing():
    rows = [
        _USER,
        _calls("mcp__tasks__list", ready=True),
        _says("A follow-up for later."),
    ]
    assert guards.unfiled_deferral(rows) == "follow-up"


def test_the_laptop_route_into_the_table_counts_too():
    rows = [
        _USER,
        _calls("Bash", command="scripts/fly.sh run python -m app.tasks add --title x"),
        _says("Filed as a follow-up."),
    ]
    assert guards.unfiled_deferral(rows) is None


def test_a_guide_gap_filed_with_the_tool_satisfies_reflection():
    rows = [
        {"message": {"role": "user", "content": "[reflection]"}},
        _calls("mcp__tasks__add", title="t", labels=["guide-gap"], status="deferred"),
    ]
    assert guards.guide_gap_filed(rows)
    rows[1] = _calls("mcp__tasks__add", title="t", labels=["image"])
    assert not guards.guide_gap_filed(rows)


def _bash(command: str, turn: Any = None) -> dict:
    hook = guards.ledger_moved_guard_for(turn)
    payload = {"tool_name": "Bash", "tool_input": {"command": command}}
    return asyncio.run(hook(payload, None, None))


@pytest.mark.parametrize(
    "command",
    [
        "bd ready --json",
        'bd create --title="x" --description="y"',
        "cd /work/a && bd list",
        "BD_NON_INTERACTIVE=1 bd update kb-1 --status closed",
        "/usr/local/bin/bd note kb-1 hi",
        "echo $(bd ready)",
        # Review of #70: a multi-line block from skill prose, a quoted
        # script, and prefixes that run the next word as a command.
        "echo start\nbd create --title=x",
        'bash -c "bd note kb-1 hi"',
        "sh -c 'bd close kb-1'",
        'bash -lc "bd ready"',
        "echo kb-1 | xargs bd close",
        "command bd ready",
        "exec bd list",
        "time bd ready",
        "env BD_X=1 bd list",
    ],
)
def test_bd_is_refused_with_the_tool_that_replaced_it(command):
    turn = Turn(id="t", user_email="a@e.com")
    out = _bash(command, turn)
    decision = out["hookSpecificOutput"]
    assert decision["permissionDecision"] == "deny"
    assert "mcp__tasks__add" in decision["permissionDecisionReason"]
    # A guard doing its job must not read as a deployment defect.
    assert turn.guard_denials == ["Bash"]


@pytest.mark.parametrize(
    "command",
    [
        "echo bd",
        "ls /work/bd/",
        "grep -r abd .",
        "git log",
        'echo "use bd"',
        "bdx run",
        # Review of #70: quoting `bd` as text is not running it.
        "grep -rn 'bd' memory/skills/",
        'grep -c "bd " x.md',
        'echo "bd is gone"',
    ],
)
def test_other_commands_are_not_the_ledger_guards_business(command):
    assert _bash(command) == {}


def test_a_broken_ledger_guard_fails_open():
    hook = guards.ledger_moved_guard_for(None)
    assert (
        asyncio.run(hook({"tool_name": "Bash", "tool_input": None}, None, None)) == {}
    )


# --- the prose ------------------------------------------------------------------

_BD_LINE = re.compile(r"(?m)^\s*(?:\$\s*)?bd\s+(?!lint\b)[a-z]")


@pytest.mark.parametrize(
    "path",
    sorted(
        p.relative_to(ROOT).as_posix()
        for p in [*(ROOT / "skills").rglob("*.md"), *(ROOT / "bootstrap").rglob("*.md")]
    ),
)
def test_no_shipped_skill_tells_the_agent_to_run_bd(path):
    """A command in skill prose is covered by no tier but this one, and the
    `bd` binary leaves the image in the next release."""
    text = (ROOT / path).read_text(encoding="utf-8")
    assert not _BD_LINE.search(text), f"{path} still shows a bd command"


# --- the laptop export --------------------------------------------------------


def _task(task_id: str = "kb-n1") -> dict[str, Any]:
    return {
        "id": task_id,
        "title": "t",
        "description": "",
        "status": "open",
        "priority": 2,
        "issue_type": "task",
        "labels": ["image"],
        "created_at": "2026-12-28T00:00:00+00:00",
        "updated_at": "2026-12-28T00:00:00+00:00",
    }


def test_the_export_carries_notes_so_the_pull_keeps_them():
    # `bd import` reads a row without `notes` as "clear the notes": an export
    # that dropped them wiped the repo copy's notes on every newer prod row.
    notes = [
        {"body": "evidence", "author": "alice", "at": "2026-12-27T10:00:00+00:00"},
        {
            "body": "shipped (commit abc)",
            "author": "shipped",
            "at": "2026-12-28T10:00:00+00:00",
        },
    ]
    row = json.loads(tasks._export_line(_task(), notes))
    assert row["notes"].index("evidence") < row["notes"].index("shipped (commit abc)")
    assert "alice" in row["notes"]


def test_a_task_with_no_notes_exports_no_notes_key():
    assert "notes" not in json.loads(tasks._export_line(_task()))


def test_the_export_command_reads_the_notes(monkeypatch, capsys):
    async def listing(**_kwargs: Any) -> list[dict]:
        return [_task("kb-n1"), _task("kb-n2")]

    async def notes(ids: list[str]) -> dict[str, list[dict]]:
        assert ids == ["kb-n1", "kb-n2"]
        return {
            "kb-n1": [{"body": "hi", "author": "a", "at": "2026-12-28T00:00:00+00:00"}]
        }

    async def closed() -> None:
        return None

    monkeypatch.setattr(kb, "list_beads", listing)
    monkeypatch.setattr(kb, "notes_by_task", notes)
    monkeypatch.setattr(kb, "close_pool", closed)

    assert asyncio.run(tasks._cli(["export", "--label", "image"])) == 0
    rows = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert "hi" in rows[0]["notes"]
    assert "notes" not in rows[1]
