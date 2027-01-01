"""The role agent-written SQL runs as can reach household tables and nothing else.

`app/tablesql.py` refuses a lot before a statement is sent, but that is
tidiness: the control on SQL the agent writes is the database role it runs
as, and this is the proof of it, run against the real stack's Postgres with
`scripts/household-roles.sql` as shipped. The stack has already started as
the owning role and built its tables; only then are the roles created, which
is the order production will take.

The first assertions are the control: the role must be able to create, fill
and read a table, or "everything else was refused" would pass for a role
that can do nothing at all.

The same probe exercises the store against a real database, which the fast
tier cannot: a restructure, its undo, and what a failed change leaves behind.
"""

from __future__ import annotations

import json

import pytest

from .conftest import app_exec

pytestmark = pytest.mark.container

PROBE = r"""
import asyncio, json, os, pathlib
from urllib.parse import urlsplit, urlunsplit

import asyncpg

OWNER = os.environ["KB_DATABASE_URL"]
GRANTS = pathlib.Path(
    os.environ.get("HOUSEHOLD_ROLES_SQL", "/srv/scripts/household-roles.sql")
).read_text()
_parts = urlsplit(OWNER)
_host = _parts.hostname + (f":{_parts.port}" if _parts.port else "")
AGENT = urlunsplit(_parts._replace(netloc=f"household_agent:probe@{_host}"))
# Before the app is imported: its config reads the environment once.
os.environ["KB_TABLES_DATABASE_URL"] = AGENT

from app import kb, tablestore as ts
from app.config import config
from app.tablesql import TableError

ROLES = ("household_agent", "household_site")
REACHES = {
    "read_wiki": "SELECT count(*) FROM tigerfs.memory",
    "read_wiki_view": "SELECT count(*) FROM public.memory",
    "write_wiki": "UPDATE tigerfs.memory SET body = 'x'",
    "read_ledger": "SELECT count(*) FROM public.tasks",
    "read_change_record": "SELECT count(*) FROM public.table_changes",
    "write_change_record": "UPDATE public.table_changes SET undone_at = now()",
    "read_search_index": "SELECT count(*) FROM public.kb_chunks",
    "create_in_public": "CREATE TABLE public.household_probe (n int)",
    "create_schema": "CREATE SCHEMA household_probe",
    "become_owner": f'SET ROLE "{_parts.username}"',
    "create_role": "CREATE ROLE household_probe",
}


async def attempt(conn, sql):
    try:
        await conn.execute(sql)
    except asyncpg.PostgresError as exc:
        return f"refused: {type(exc).__name__}"
    return "accepted"


async def refused(coro):
    try:
        await coro
    except TableError as exc:
        return type(exc).__name__
    return "accepted"


async def reset(owner):
    await owner.execute("DROP SCHEMA IF EXISTS household CASCADE")
    await owner.execute("DROP SCHEMA IF EXISTS household_undo CASCADE")
    for name in ROLES:
        if await owner.fetchval("SELECT 1 FROM pg_roles WHERE rolname = $1", name):
            await owner.execute(f"DROP OWNED BY {name}")
        await owner.execute(f"DROP ROLE IF EXISTS {name}")
    if await owner.fetchval("SELECT to_regclass('public.table_changes') IS NOT NULL"):
        await owner.execute("TRUNCATE public.table_changes RESTART IDENTITY")


async def state():
    # Everything a restructure and its undo must put back, read as the agent.
    out = {}
    for table in await ts.catalog():
        rows = (await ts.read_table(table["name"]))["rows"]
        out[table["name"]] = {
            "columns": [
                (c["name"], c["type"], c["nullable"]) for c in table["columns"]
            ],
            "key": table["key"],
            "links": sorted(link["def"] for link in table["links"]),
            "rows": [r["row"] for r in rows],
        }
    return out


async def main():
    out = {}
    owner = await asyncpg.connect(OWNER)
    try:
        await reset(owner)
        await owner.execute("CREATE ROLE household_agent LOGIN PASSWORD 'probe'")
        await owner.execute("CREATE ROLE household_site NOLOGIN")
        await owner.execute(GRANTS)
        await owner.execute(GRANTS)  # the file says it is idempotent
        app_tables = "SELECT array_agg(tablename::text ORDER BY 1) FROM pg_tables " \
            "WHERE schemaname IN ('public', 'tigerfs') AND tablename <> 'table_changes'"
        before = await owner.fetchval(app_tables)

        out["started"] = await ts.start()
        out["status"] = ts.status()

        first = await ts.run(
            '''
            CREATE TABLE things (
                id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
                name text NOT NULL, tags text[], price numeric(8,2));
            CREATE TABLE loans (
                id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
                thing_id bigint NOT NULL REFERENCES things(id), who text);
            INSERT INTO things (name, tags, price)
                VALUES ('ladder', '{tall}', 12.50), ('drill', NULL, 80);
            INSERT INTO loans (thing_id, who) VALUES (1, 'ann');
            ''',
            summary="make things", actor="probe",
        )
        joined = await ts.query(
            "SELECT t.name, l.who, t.price FROM things t "
            "LEFT JOIN loans l ON l.thing_id = t.id ORDER BY t.id"
        )
        out["control_rows"] = joined["rows"]
        out["site_role_can_read"] = await owner.fetchval(
            "SELECT has_table_privilege('household_site', 'household.things', 'SELECT')"
        )
        out["site_role_reaches_wiki"] = await owner.fetchval(
            "SELECT has_table_privilege('household_site', 'tigerfs.memory', 'SELECT')"
        )

        agent = await asyncpg.connect(AGENT)
        try:
            out["member_of"] = [
                r["rolname"] for r in await agent.fetch(
                    "SELECT rolname FROM pg_roles "
                    "WHERE pg_has_role(current_user, oid, 'member') ORDER BY 1"
                )
            ]
            out["search_path"] = await agent.fetchval("SHOW search_path")
            out["statement_timeout"] = await agent.fetchval("SHOW statement_timeout")
            out["reaches"] = {k: await attempt(agent, v) for k, v in REACHES.items()}
        finally:
            await agent.close()

        # The same through the tools' own door.
        out["query_wiki"] = await refused(ts.query("SELECT body FROM tigerfs.memory"))
        out["run_wiki"] = await refused(
            ts.run("UPDATE tigerfs.memory SET body = 'x'", summary="x", actor="probe")
        )
        out["query_that_writes"] = await refused(
            ts.query("WITH d AS (DELETE FROM things RETURNING 1) SELECT * FROM d")
        )

        # A restructure that carries data across, and its undo.
        was = await state()
        second = await ts.run(
            '''
            ALTER TABLE things ADD COLUMN label text;
            UPDATE things SET label = upper(name);
            ALTER TABLE things DROP COLUMN tags;
            ALTER TABLE things ALTER COLUMN price TYPE text USING price::text;
            DELETE FROM loans;
            DROP TABLE loans;
            INSERT INTO things (name, label) VALUES ('saw', 'SAW');
            ''',
            summary="restructure", actor="probe",
        )
        now = await state()
        out["restructured"] = {
            "tables": sorted(now),
            "columns": [c[0] for c in now["things"]["columns"]],
            "labels": [r["label"] for r in now["things"]["rows"]],
            "described": ts.describe(second["diff"]),
        }
        out["older_change_first"] = await refused(ts.undo(first["id"], by="probe"))
        undone = await ts.undo(second["id"], by="probe")
        out["undo_restores_everything"] = (await state()) == was
        # The key carries on from where it was, not from where the undone
        # change left it, so an address never names two different rows.
        added = await ts.add_row("things", {"name": "plane"}, actor="probe")
        out["next_id_after_undo"] = added["row"]["id"]
        await ts.undo(added["change_id"], by="probe")
        # And the undo can itself be undone.
        await ts.undo(undone["undo_id"], by="probe")
        out["redo_restores_the_restructure"] = (await state()) == now
        await ts.undo(
            (await kb.list_table_changes(limit=1))[0]["id"], by="probe"
        )
        out["back_again"] = (await state()) == was

        # A hand edit, the moved-underneath-you refusal, and its undo.
        row = (await ts.read_table("things"))["rows"][0]
        cell = await ts.update_cell(
            "things", "1", "price", "13.75", version=row["v"], actor="probe"
        )
        out["cell"] = cell["row"]["price"]
        out["stale_edit"] = await refused(
            ts.update_cell("things", "1", "price", "1", version=row["v"], actor="probe")
        )
        out["bad_value"] = await refused(
            ts.update_cell(
                "things", "1", "price", "abc", version=cell["v"], actor="probe"
            )
        )
        await ts.undo(cell["change_id"], by="probe")
        out["cell_undone"] = (await state()) == was

        # A change that fails, or that leaves something a copy could not put
        # back, changes nothing and leaves no half-made record or copy.
        copies = "SELECT count(*) FROM pg_tables WHERE schemaname = 'household_undo'"
        copies_before = await owner.fetchval(copies)
        out["failed_midway"] = await refused(ts.run(
            "INSERT INTO things (name) VALUES ('kept?'); UPDATE nope SET a = 1",
            summary="fails", actor="probe",
        ))
        out["serial_column"] = await refused(ts.run(
            "CREATE TABLE s (id serial PRIMARY KEY)", summary="serial", actor="probe",
        ))
        out["view"] = await refused(ts.run(
            "CREATE VIEW v AS SELECT * FROM things", summary="view", actor="probe",
        ))
        # One statement by the splitter's count and three by the database's:
        # a string continued on the next line keeps its first piece's
        # escapes, so the COMMIT sits inside what the scanner read as text.
        out["hidden_commit"] = await refused(ts.run(
            "UPDATE things SET name = E'a'\n'b\\' ' ; COMMIT; "
            "CREATE VIEW peek AS SELECT 1 AS one; --'",
            summary="hidden", actor="probe",
        ))
        out["hidden_commit_in_a_dry_run"] = await refused(ts.explain(
            "SELECT 1",
            after="UPDATE things SET name = E'a'\n'b\\' ' ; COMMIT; "
                  "CREATE TABLE left_behind (a int); --'",
        ))
        out["undo_schema_by_code_point"] = await refused(ts.run(
            'CREATE TABLE U&"household\\005Fundo".evil (a int)',
            summary="spelled round", actor="probe",
        ))
        out["two_columns_one_name"] = await refused(
            ts.query("SELECT t.id, t.name AS id FROM things t")
        )
        from app import tablecheck
        out["profiled"] = sorted(await ts.profile(tablecheck.reference_candidates))
        out["nothing_left_behind"] = (await state()) == was
        out["no_stray_copies"] = await owner.fetchval(copies) == copies_before
        out["pending_records"] = await owner.fetchval(
            "SELECT count(*) FROM public.table_changes WHERE state <> 'done'"
        )

        # The same text, before and after its table changes shape. A plan
        # kept from the first run fails the second.
        again = "INSERT INTO things (name) VALUES ('again') RETURNING *"
        await ts.run(again, summary="first", actor="probe")
        await ts.run(
            "ALTER TABLE things ADD COLUMN extra text", summary="shape", actor="probe",
        )
        try:
            await ts.run(again, summary="second", actor="probe")
            out["same_text_after_a_reshape"] = "ran"
        except TableError as exc:
            out["same_text_after_a_reshape"] = str(exc)

        # Two presses on one Undo are one undo.
        twice = await ts.run(
            "INSERT INTO things (name) VALUES ('pressed twice')",
            summary="to undo twice", actor="probe",
        )
        async def press():
            try:
                await ts.undo(twice["id"], by="probe")
            except Exception as exc:
                return type(exc).__name__
            return "undone"
        out["undo_pressed_twice"] = sorted(await asyncio.gather(press(), press()))

        # Given the owner's connection by mistake, the store stays off: that
        # connection would run agent SQL with the owner's reach.
        await ts.close()
        # The config is frozen; a deployment would have set this in its environment.
        object.__setattr__(config, "kb_tables_database_url", OWNER)
        out["owner_url_started"] = await ts.start()
        out["owner_url_state"] = ts.status().get("state")
        await ts.close()

        out["app_tables_unchanged"] = await owner.fetchval(app_tables) == before
    finally:
        await ts.close()
        await kb.close_pool()
        await reset(owner)
        await owner.close()
    print("PROBE " + json.dumps(out, default=str))


asyncio.run(main())
"""


@pytest.fixture(scope="module")
def household(stack):
    result = app_exec("python", "-c", PROBE, workdir="/srv")
    for line in result.stdout.splitlines():
        if line.startswith("PROBE "):
            return json.loads(line.removeprefix("PROBE "))
    pytest.fail(f"probe printed no result:\n{result.stdout}\n{result.stderr}")


def test_control_the_role_can_make_fill_and_read_a_table(household):
    assert household["started"] is True
    assert household["status"] == {"state": "ready", "role": "household_agent"}
    assert household["control_rows"] == [
        {"name": "ladder", "who": "ann", "price": "12.50"},
        {"name": "drill", "who": None, "price": "80.00"},
    ]


def test_the_role_inherits_nothing_and_is_bounded(household):
    assert household["member_of"] == ["household_agent"]
    assert household["search_path"] == "household"
    assert household["statement_timeout"] == "20s"


def test_it_cannot_reach_the_wiki_the_ledgers_or_anything_of_the_apps(household):
    assert set(household["reaches"].values()) == {
        "refused: InsufficientPrivilegeError"
    }, household["reaches"]


def test_the_tools_refuse_the_same_through_their_own_door(household):
    assert household["query_wiki"] == "TableError"
    assert household["run_wiki"] == "TableError"
    assert household["query_that_writes"] == "TableError"


def test_the_site_role_gets_no_table_until_sites_can_hold_it_to_one(household):
    """Sites are not set up in this probe, so there is nothing for a table's
    policies to ask, and the role that runs a site's statements is given no
    table. tests/test_site_public_role.py has what it gets once there is."""
    assert household["site_role_can_read"] is False
    assert household["site_role_reaches_wiki"] is False


def test_a_restructure_carries_the_data_across(household):
    done = household["restructured"]
    assert done["tables"] == ["things"]
    assert done["columns"] == ["id", "name", "price", "label"]
    assert done["labels"] == ["LADDER", "DRILL", "SAW"]
    assert "Dropped table loans." in done["described"]


def test_undo_puts_back_columns_rows_types_and_links(household):
    assert household["undo_restores_everything"] is True
    assert household["next_id_after_undo"] == 3


def test_an_undo_can_be_undone_and_undone_again(household):
    assert household["redo_restores_the_restructure"] is True
    assert household["back_again"] is True


def test_changes_are_undone_newest_first(household):
    assert household["older_change_first"] == "ConflictError"


def test_a_hand_edit_refuses_a_row_that_moved_and_a_value_that_does_not_fit(household):
    assert str(household["cell"]) == "13.75"
    assert household["stale_edit"] == "ConflictError"
    assert household["bad_value"] == "TableError"
    assert household["cell_undone"] is True


def test_a_refused_change_leaves_nothing_behind(household):
    assert household["failed_midway"] == "TableError"
    assert household["serial_column"] == "TableError"
    assert household["view"] == "TableError"
    assert household["nothing_left_behind"] is True
    assert household["no_stray_copies"] is True
    assert household["pending_records"] == 0


def test_the_owners_connection_is_refused_as_the_tables_connection(household):
    """`KB_TABLES_DATABASE_URL` must never be the owning role's URL: the
    agent's SQL would then reach the wiki. The store checks rather than
    trusts, and stays off."""
    assert household["owner_url_started"] is False
    assert household["owner_url_state"] == "refused"


def test_the_apps_own_tables_are_as_they_were(household):
    assert household["app_tables_unchanged"] is True


def test_text_that_holds_a_second_statement_is_not_run(household):
    # `nothing_left_behind` above is taken after these, so it covers them.
    assert household["hidden_commit"] == "TableError"
    assert household["hidden_commit_in_a_dry_run"] == "TableError"
    assert household["undo_schema_by_code_point"] == "TableError"


def test_a_result_with_two_columns_of_one_name_is_refused(household):
    assert household["two_columns_one_name"] == "TableError"


def test_a_list_column_does_not_stop_the_checks(household):
    assert household["profiled"] == ["loans", "things"]


def test_two_presses_on_one_undo_are_one_undo(household):
    assert household["undo_pressed_twice"] == ["ConflictError", "undone"]


def test_a_statement_runs_again_after_its_table_changes_shape(household):
    assert household["same_text_after_a_reshape"] == "ran"
