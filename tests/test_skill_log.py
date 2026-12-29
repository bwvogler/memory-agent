"""The skill log as a table, and the old `memory/evolution.md` going into it.

`memory/evolution.md` was the one long-lived record of what the agent did to
its own skills, and it was a page in the wiki: inside savepoints, so a Revert
took lines out of it, and nothing could sort it or act on it. The log is
`public.skill_log` now and people read it in the Skills view (the Skills-view
amendment in docs/decisions/0008).

The SQL runs against a real Postgres in the container tier. What is pinned
here is everything that decides whether history survives the move:

- the old file is imported BEFORE it is deleted, and never deleted when the
  import did not land;
- a copy a Revert restores is deleted without being imported twice;
- a page a household happens to call `evolution.md` is left alone;
- a table that cannot be read is None, never an empty history.
"""

from __future__ import annotations

import asyncio
import contextlib
from typing import Any

import pytest

from app import evolve, kb

HEADER = (
    "# Evolution log\n\n"
    "Every change the agent has made to its own skills, newest first. "
    "Written by the application, not by the agent. See "
    "docs/decisions/0008.\n"
)
OLD_LOG = (
    HEADER
    + "\n## undone: lint (2026-12-26)\n\n"
    + "Brian undid change `abc` - lint: rewrote description. The skill is back "
    + "as it was before that change, and the proposal is marked rejected.\n"
    + "\n## reflect-bbb\n\nTriggered by: manual\n\n"
    + "- lint: rewrote description (`/mnt/kb/memory/skills/lint/SKILL.md`) - "
    + "change `abc`\n\nTo undo one change: its Undo button in the chat.\n"
    + "\n## reflect-aaa\n\nTriggered by: signal kb-1\n\n"
    + "- ingest: appended 2 line(s) under ## Learned (`/x`)\n"
)


def parsed(text: str) -> list[dict[str, Any]]:
    entries = evolve.parse_evolution_log(text)
    assert entries is not None
    return entries


def history() -> dict[str, Any]:
    found = asyncio.run(evolve.skill_history())
    assert found is not None
    return found


@pytest.fixture
def root(tmp_path, monkeypatch):
    monkeypatch.setattr(kb, "workspace_root", lambda: tmp_path)
    return tmp_path


# --- reading the old page --------------------------------------------------------


def test_the_old_page_splits_into_its_entries_in_order():
    entries = parsed(OLD_LOG)
    assert [e["summary"] for e in entries] == [
        "undone: lint (2026-12-26)",
        "reflect-bbb",
        "reflect-aaa",
    ]
    undo, newer, older = entries
    # A reflection's heading is its savepoint, so a Revert of that old
    # reflection finds the row; an undo's heading is not one.
    assert (newer["savepoint"], older["savepoint"]) == ("reflect-bbb", "reflect-aaa")
    assert undo["savepoint"] is None
    assert (newer["trigger"], older["trigger"], undo["trigger"]) == (
        "manual",
        "signal kb-1",
        None,
    )
    assert "change `abc`" in newer["body"]
    assert "## " not in newer["body"]


def test_a_page_with_only_the_header_has_no_entries():
    assert evolve.parse_evolution_log(HEADER) == []


@pytest.mark.parametrize(
    "text",
    [
        "# Evolution\n\nHow our family's routines changed over the years.\n",
        "# Evolution log\n\nNotes on Darwin.\n\n## reflect-aaa\n\nnot ours\n",
        "",
        "## reflect-aaa\n\nTriggered by: manual\n",
    ],
)
def test_a_page_without_the_apps_header_is_not_the_apps(text):
    assert evolve.parse_evolution_log(text) is None


def test_the_header_survives_a_store_that_reflows_whitespace():
    assert evolve.parse_evolution_log("\n" + OLD_LOG.replace("\n", "\r\n")) is not None


# --- import, then delete ---------------------------------------------------------


def test_the_old_page_is_imported_and_only_then_removed(root, skill_log):
    (root / "evolution.md").write_text(OLD_LOG, encoding="utf-8")

    assert asyncio.run(evolve.import_evolution_log()) == evolve.IMPORT_DONE

    assert not (root / "evolution.md").exists()
    rows = history()["rows"]
    assert [r["summary"] for r in rows] == [
        "undone: lint (2026-12-26)",
        "reflect-bbb",
        "reflect-aaa",
    ]
    assert {r["kind"] for r in rows} == {"legacy"}
    assert all(r["undoable"] is False for r in rows)
    assert skill_log.imports == {"evolution.md": 3}


def test_a_failed_import_keeps_the_file(root, skill_log):
    """Delete-before-insert would lose the only long-lived record there is."""
    (root / "evolution.md").write_text(OLD_LOG, encoding="utf-8")
    skill_log.fail = True

    assert asyncio.run(evolve.import_evolution_log()) == evolve.IMPORT_FAILED

    assert (root / "evolution.md").read_text(encoding="utf-8") == OLD_LOG
    # And the next boot, with the table back, finishes the job.
    skill_log.fail = False
    assert asyncio.run(evolve.import_evolution_log()) == evolve.IMPORT_DONE
    assert not (root / "evolution.md").exists()
    assert len(skill_log.rows) == 3


def test_the_file_is_still_there_while_the_insert_runs(root, skill_log, monkeypatch):
    """The order itself, not just the outcome: at the moment the table is
    written, the file has not been touched."""
    (root / "evolution.md").write_text(OLD_LOG, encoding="utf-8")
    seen = {}
    real = kb.import_skill_log

    async def watching(source, entries, records=None):
        seen["exists"] = (root / "evolution.md").exists()
        return await real(source, entries, records)

    monkeypatch.setattr(kb, "import_skill_log", watching)
    asyncio.run(evolve.import_evolution_log())
    assert seen == {"exists": True}


def test_a_copy_a_revert_restores_is_deleted_not_imported_again(root, skill_log):
    """Every savepoint from before the Skills view holds the page, so a Revert
    to one brings it back. Its entries are already rows."""
    (root / "evolution.md").write_text(OLD_LOG, encoding="utf-8")
    asyncio.run(evolve.import_evolution_log())
    before = [dict(r) for r in skill_log.rows]

    # An older copy, as a savepoint from last week would hold it: the page
    # as it was before the two newer entries were put above this one.
    older = HEADER + "\n## reflect-aaa" + OLD_LOG.split("\n## reflect-aaa")[1]
    (root / "evolution.md").write_text(older, encoding="utf-8")
    assert asyncio.run(evolve.import_evolution_log()) == evolve.IMPORT_ALREADY

    assert not (root / "evolution.md").exists()
    assert skill_log.rows == before


def test_a_households_own_evolution_md_is_left_alone(root, skill_log):
    theirs = (
        "# Evolution\n\nHow the garden changed, year by year.\n\n## 2025\n\nBeans.\n"
    )
    (root / "evolution.md").write_text(theirs, encoding="utf-8")

    assert asyncio.run(evolve.import_evolution_log()) == evolve.IMPORT_FOREIGN

    assert (root / "evolution.md").read_text(encoding="utf-8") == theirs
    assert skill_log.rows == []
    assert skill_log.imports == {}


def test_no_file_is_nothing_to_do(root, skill_log):
    assert asyncio.run(evolve.import_evolution_log()) == evolve.IMPORT_ABSENT
    assert skill_log.imports == {}


def test_a_file_that_cannot_be_removed_is_reported_not_raised(
    root, skill_log, monkeypatch
):
    (root / "evolution.md").write_text(OLD_LOG, encoding="utf-8")
    monkeypatch.setattr(evolve, "_remove_evolution_log", lambda: False)
    assert asyncio.run(evolve.import_evolution_log()) == evolve.IMPORT_FAILED
    # The rows are in, and the next run only has the delete left to do.
    assert skill_log.imports == {"evolution.md": 3}


# --- the SQL's shape, against a recording connection ---------------------------------


class FakeConn:
    def __init__(
        self,
        *,
        imported: bool = False,
        fail_on: str = "",
        conflicts: bool = False,
        have: tuple[tuple[str, str], ...] = (),
    ):
        self.calls: list[tuple[str, tuple[Any, ...]]] = []
        self.imported = imported
        self.fail_on = fail_on
        # `conflicts`: every insert meets a row that is already there.
        self.conflicts = conflicts
        # `(change_id, kind)` rows the table holds.
        self.have = have

    def _note(self, sql: str, args: tuple[Any, ...]) -> None:
        if self.fail_on and self.fail_on in sql:
            raise OSError("connection reset")
        self.calls.append((" ".join(sql.split()), args))

    async def fetchval(self, sql: str, *args: Any, timeout: float | None = None):  # noqa: ASYNC109
        self._note(sql, args)
        return 1 if self.imported else None

    async def fetch(self, sql: str, *args: Any, timeout: float | None = None):  # noqa: ASYNC109
        self._note(sql, args)
        if sql.lstrip().startswith("SELECT change_id"):
            return [{"change_id": c, "kind": k} for c, k in self.have]
        if sql.lstrip().startswith("INSERT"):
            return [] if self.conflicts else [{"id": n} for n in range(len(args[0]))]
        return [{"id": 1}, {"id": 2}]

    async def execute(self, sql: str, *args: Any, timeout: float | None = None):  # noqa: ASYNC109
        self._note(sql, args)

    async def executemany(self, sql: str, rows: Any, timeout: float | None = None):  # noqa: ASYNC109
        self._note(sql, tuple(rows))


def conn_for(monkeypatch, **kwargs: Any) -> FakeConn:
    conn = FakeConn(**kwargs)

    @contextlib.asynccontextmanager
    async def ledger_conn():
        yield conn

    monkeypatch.setattr(kb, "_ledger_conn", ledger_conn)
    return conn


def test_both_tables_are_in_public_and_named_with_the_schema():
    """In `public`, never `tigerfs`: the restricted mount role is granted the
    whole `tigerfs` schema, so a table there would be a writable directory on
    the mount (tests/test_mount_role.py checks the mount itself)."""
    for table in kb.SKILL_LOG_TABLES:
        assert f"CREATE TABLE IF NOT EXISTS public.{table} " in kb._LEDGER_SCHEMA
    assert "GRANT" not in kb._LEDGER_SCHEMA.upper()


def test_a_row_is_one_insert_that_a_repeat_cannot_double(monkeypatch, skill_log):
    conn = conn_for(monkeypatch)
    wrote = asyncio.run(
        skill_log.real["log_skill_entry"](
            "change",
            skill="lint",
            summary="lint: rewrote description",
            trigger="manual",
            savepoint="reflect-a",
            change_id="c1",
        )
    )
    assert wrote is True
    ((sql, args),) = conn.calls
    assert sql.startswith("INSERT INTO public.skill_log ")
    assert sql.endswith("ON CONFLICT DO NOTHING")
    assert args == (
        "change",
        "lint",
        "lint: rewrote description",
        "manual",
        "reflect-a",
        "c1",
        None,
    )
    assert "(change_id, kind)" in " ".join(kb._LEDGER_SCHEMA.split())


def test_an_unknown_kind_or_a_dead_table_is_false_not_an_exception(
    monkeypatch, skill_log
):
    conn = conn_for(monkeypatch, fail_on="INSERT")
    log_entry = skill_log.real["log_skill_entry"]
    assert asyncio.run(log_entry("change", skill="lint")) is False
    assert asyncio.run(log_entry("rewrite", skill="lint")) is False
    assert conn.calls == []


def test_a_log_that_cannot_be_read_is_none_not_empty(monkeypatch, skill_log):
    async def dead(*_a, **_k):
        raise OSError("connection reset")

    monkeypatch.setattr(kb, "_read", dead)
    assert asyncio.run(skill_log.real["list_skill_log"]()) is None


def test_reading_puts_the_old_entries_last_and_counts_past_the_limit(
    monkeypatch, skill_log
):
    asked = {}

    async def read(method, sql, *args):
        asked["sql"], asked["args"] = " ".join(sql.split()), args
        return [
            {"id": 9, "kind": "change", "at": None, "rolled_back_at": None, "total": 7}
        ]

    monkeypatch.setattr(kb, "_read", read)
    got = asyncio.run(skill_log.real["list_skill_log"](2, "lint"))
    assert got == {
        "rows": [{"id": 9, "kind": "change", "at": None, "rolled_back_at": None}],
        "total": 7,
    }
    assert "ORDER BY (kind = 'legacy'), at DESC, id DESC LIMIT $1" in asked["sql"]
    assert asked["args"] == (2, "lint")


def test_the_import_is_checked_written_and_recorded_on_one_connection(
    monkeypatch, skill_log
):
    conn = conn_for(monkeypatch)
    entries = parsed(OLD_LOG)
    status = asyncio.run(skill_log.real["import_skill_log"]("evolution.md", entries))
    assert status == kb.SKILL_LOG_IMPORTED
    check, insert, record = conn.calls
    assert check[0].startswith("SELECT 1 FROM public.skill_log_imports")
    assert insert[0].startswith("INSERT INTO public.skill_log ")
    assert record[0].startswith("INSERT INTO public.skill_log_imports")
    assert record[1] == ("evolution.md", 3)
    stamps, skills, summaries, _triggers, _savepoints, _bodies, shas = insert[1]
    # Newest first in the file, so each entry is older than the one before.
    assert stamps == sorted(stamps, reverse=True)
    assert len(set(stamps)) == 3
    assert summaries == [e["summary"] for e in entries]
    assert skills == ["lint", "lint", "ingest"]
    assert shas == [e["sha"] for e in entries]


def test_an_entry_already_in_the_table_is_left_to_the_index(monkeypatch, skill_log):
    """The import is decided per entry, not per file: every entry is offered
    with its hash and the unique index drops the ones the table has. A source
    read before, with nothing new in it, is `already`."""
    assert "ON public.skill_log (entry_sha)" in " ".join(kb._LEDGER_SCHEMA.split())
    conn = conn_for(monkeypatch, imported=True, conflicts=True)
    entries = parsed(OLD_LOG)
    status = asyncio.run(skill_log.real["import_skill_log"]("evolution.md", entries))
    assert status == kb.SKILL_LOG_ALREADY
    _check, insert, record = conn.calls
    assert "entry_sha" in insert[0]
    assert insert[0].endswith("ON CONFLICT DO NOTHING RETURNING id")
    assert insert[1][-1] == [e["sha"] for e in entries]
    # The import row counts what went in, and nothing did.
    assert record[1] == ("evolution.md", 0)
    assert "ON CONFLICT (source) DO UPDATE" in record[0]


def test_a_source_read_before_still_gives_the_entries_it_added(monkeypatch, skill_log):
    """An older image, run after a rollback, writes a fresh page. Its entries
    are not in the table, and "this file name was imported once" must not be
    what decides."""
    conn = conn_for(monkeypatch, imported=True)
    status = asyncio.run(
        skill_log.real["import_skill_log"]("evolution.md", parsed(OLD_LOG))
    )
    assert status == kb.SKILL_LOG_IMPORTED
    assert [sql.split()[0] for sql, _args in conn.calls] == [
        "SELECT",
        "INSERT",
        "INSERT",
    ]


def test_records_go_in_first_and_an_entry_they_cover_is_not_kept(
    monkeypatch, skill_log
):
    """One change is one row: a change record gets its `change` row, and the
    old entry that only repeats it is not also inserted as `legacy`."""
    change_id = "c" * 32
    page = (
        HEADER
        + f"\n## undone: lint (2026-12-26)\n\nBrian undid change `{change_id}` - x.\n"
        + "\n## reflect-bbb\n\nTriggered by: manual\n\n"
        + f"- lint: rewrote description (`/x`) - change `{change_id}`\n"
        + "\n## reflect-aaa\n\nTriggered by: signal kb-1\n\n- ingest: appended\n"
    )
    rows = evolve.record_rows(
        [
            {
                "id": change_id,
                "skill": "lint",
                "summary": "lint: rewrote description",
                "reflection_id": "bbb",
                "trigger": "manual",
                "saved_at": 1_800_000_000.0,
            }
        ]
    )
    # The table has the change row (just written) and no undo row.
    conn = conn_for(monkeypatch, have=((change_id, "change"),))
    status = asyncio.run(
        skill_log.real["import_skill_log"]("evolution.md", parsed(page), rows)
    )
    assert status == kb.SKILL_LOG_IMPORTED
    _check, records, lookup, insert, _record = conn.calls
    assert records[0].startswith("INSERT INTO public.skill_log ")
    assert records[0].endswith("ON CONFLICT DO NOTHING RETURNING id")
    assert records[1][1:] == (
        ["change"],
        ["lint"],
        ["lint: rewrote description"],
        ["manual"],
        ["reflect-bbb"],
        [change_id],
        [None],
    )
    assert lookup[1] == ([change_id],)
    # The undo entry stays (no undo row covers it); the change entry does not.
    assert insert[1][2] == ["undone: lint (2026-12-26)", "reflect-aaa"]


def test_an_import_that_fails_partway_says_so(monkeypatch, skill_log):
    conn_for(monkeypatch, fail_on="skill_log_imports (source")
    status = asyncio.run(
        skill_log.real["import_skill_log"]("evolution.md", [{"summary": "reflect-a"}])
    )
    assert status is None


def test_marking_names_only_the_given_savepoints_and_never_an_undo(
    monkeypatch, skill_log
):
    conn = conn_for(monkeypatch)
    mark = skill_log.real["mark_skill_log_rolled_back"]
    assert asyncio.run(mark([])) == 0
    assert conn.calls == []
    assert asyncio.run(mark(["turn-a", "", "reflect-b"])) == 2
    ((sql, args),) = conn.calls
    assert "savepoint = ANY($1::text[])" in sql
    assert "kind <> 'undo'" in sql
    assert "rolled_back_at IS NULL" in sql
    assert args == (["turn-a", "reflect-b"],)
