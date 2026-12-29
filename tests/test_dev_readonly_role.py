"""The developer role reads everything and can change nothing.

scripts/prod_query.py refuses a write before sending it, but that is a
courtesy: the control is the role in PROD_READONLY_DATABASE_URL, and this is
the proof of it, run against the real stack's Postgres with the grants file as
shipped. It takes the shape production will - the stack has already started as
the owning role and built its tables, and only then is the role created.

The first assertions are the control: the role must be able to read the wiki
and the ledgers, or "every write was refused" would pass for a role that can
do nothing at all.
"""

from __future__ import annotations

import json

import pytest

from .conftest import app_exec

pytestmark = pytest.mark.container

PROBE = r"""
import asyncio, json, os, pathlib, re

import asyncpg

OWNER = os.environ["KB_DATABASE_URL"]
GRANTS = pathlib.Path(
    os.environ.get("DEV_ROLE_SQL", "/srv/scripts/dev-readonly-role.sql")
).read_text()
# The query tool's own guard, as shipped: the text it sends ahead of every
# query to ask whether the role it connected as can change a table.
QUOTES = '"' * 3
GUARD = re.search(
    "GUARD = " + QUOTES + "(.*?)" + QUOTES,
    pathlib.Path(
        os.environ.get("PROD_QUERY_PY", "/srv/scripts/prod_query.py")
    ).read_text(),
    re.S,
).group(1)
WRITERS = {
    "dev_role_writes_public": "public.dev_role_probe",
    "dev_role_writes_wiki": "tigerfs.memory",
}
WRITES = {
    "insert": "INSERT INTO dev_role_probe (n) VALUES (2)",
    "update": "UPDATE dev_role_probe SET n = 3",
    "delete": "DELETE FROM dev_role_probe",
    "truncate": "TRUNCATE dev_role_probe",
    "drop": "DROP TABLE dev_role_probe",
    "create": "CREATE TABLE dev_role_made (n int)",
    "wiki_delete": "DELETE FROM tigerfs.memory",
    "ledger_update": "UPDATE turn_outcomes SET outcome = 'x'",
    "temp_table": "CREATE TEMP TABLE dev_role_tmp (n int)",
}


async def attempt(conn, sql):
    try:
        await conn.execute(sql)
    except asyncpg.PostgresError as exc:
        return f"refused: {type(exc).__name__}"
    return "accepted"


async def main():
    out = {}
    owner = await asyncpg.connect(OWNER)
    try:
        for leftover in ("dev_role_probe", "dev_role_later", "dev_role_made"):
            await owner.execute(f"DROP TABLE IF EXISTS {leftover}")
        if await owner.fetchval(
            "SELECT 1 FROM pg_roles WHERE rolname = 'dev_readonly'"
        ):
            await owner.execute("DROP OWNED BY dev_readonly")
        await owner.execute("DROP ROLE IF EXISTS dev_readonly")
        await owner.execute("CREATE ROLE dev_readonly LOGIN PASSWORD 'probe'")
        await owner.execute("CREATE TABLE dev_role_probe (n int)")
        await owner.execute("INSERT INTO dev_role_probe VALUES (1)")
        await owner.execute(GRANTS)
        # Twice: the file says it is idempotent.
        await owner.execute(GRANTS)
        # Made AFTER the grants, the way the next ledger table will be.
        await owner.execute("CREATE TABLE dev_role_later (n int)")
        await owner.execute("INSERT INTO dev_role_later VALUES (9)")

        head, _, tail = OWNER.partition("://")
        _, _, hostpart = tail.rpartition("@")
        role = await asyncpg.connect(f"{head}://dev_readonly:probe@{hostpart}")
        try:
            out["member_of"] = [
                r["rolname"]
                for r in await role.fetch(
                    "SELECT rolname FROM pg_roles "
                    "WHERE pg_has_role('dev_readonly', oid, 'member')"
                )
            ]
            out["reads_wiki"] = await role.fetchval(
                "SELECT count(*) FROM tigerfs.memory"
            ) > 0
            out["reads_ledger"] = await role.fetchval(
                "SELECT count(*) FROM turn_outcomes"
            ) >= 0
            out["reads_conversations"] = await role.fetchval(
                "SELECT count(*) FROM conversation_events"
            ) >= 0
            out["reads_later_table"] = await role.fetchval(
                "SELECT n FROM dev_role_later"
            )
            out["default_read_only"] = await role.fetchval(
                "SELECT current_setting('transaction_read_only')"
            )
            out["statement_timeout"] = await role.fetchval(
                "SELECT current_setting('statement_timeout')"
            )
            async with role.transaction(readonly=True):
                out["guard_as_role"] = await role.fetchval(GUARD)
            out["by_default"] = {k: await attempt(role, v) for k, v in WRITES.items()}
            # A session can switch its own default off. The grants must still
            # hold, or the role's safety would be one SET away from gone.
            await role.execute("SET default_transaction_read_only = off")
            out["read_only_switched_off"] = await role.fetchval(
                "SELECT current_setting('transaction_read_only')"
            )
            out["with_default_off"] = {
                k: await attempt(role, v) for k, v in WRITES.items()
            }
        finally:
            await role.close()
        async with owner.transaction(readonly=True):
            out["guard_as_owner"] = await owner.fetchval(GUARD)
        # One role per schema the guard names, able to write one table there
        # and nothing else: each half of the guard's schema list on its own.
        for name, table in WRITERS.items():
            await owner.execute(f"CREATE ROLE {name}")
            await owner.execute(f"GRANT INSERT ON {table} TO {name}")
            async with owner.transaction(readonly=True):
                await owner.execute(f"SET LOCAL ROLE {name}")
                out["guard_as_" + name] = await owner.fetchval(GUARD)
        out["probe_row_survived"] = await owner.fetchval(
            "SELECT n FROM dev_role_probe"
        )
        out["made_table_exists"] = await owner.fetchval(
            "SELECT to_regclass('public.dev_role_made') IS NOT NULL"
        )
    finally:
        for name in WRITERS:
            if await owner.fetchval("SELECT 1 FROM pg_roles WHERE rolname = $1", name):
                await owner.execute(f"DROP OWNED BY {name}")
            await owner.execute(f"DROP ROLE IF EXISTS {name}")
        for leftover in ("dev_role_probe", "dev_role_later", "dev_role_made"):
            await owner.execute(f"DROP TABLE IF EXISTS {leftover}")
        await owner.close()
    print("PROBE " + json.dumps(out))


asyncio.run(main())
"""

# A session-local temporary table is one of the things PUBLIC may do once a
# session switches its read-only default off (the role file lists the rest).
# Nothing anyone else can see, so it is named here rather than asserted away.
SESSION_LOCAL = {"temp_table"}


@pytest.fixture(scope="module")
def dev_role(stack):
    result = app_exec("python", "-c", PROBE)
    for line in result.stdout.splitlines():
        if line.startswith("PROBE "):
            return json.loads(line.removeprefix("PROBE "))
    pytest.fail(f"probe printed no result:\n{result.stdout}\n{result.stderr}")


def test_control_the_role_can_read_the_wiki_and_the_ledgers(dev_role):
    assert dev_role["reads_wiki"] is True
    assert dev_role["reads_ledger"] is True
    assert dev_role["reads_conversations"] is True


def test_the_role_inherits_nothing(dev_role):
    assert dev_role["member_of"] == ["dev_readonly"]


def test_a_table_created_after_the_grants_is_readable(dev_role):
    assert dev_role["reads_later_table"] == 9


def test_its_transactions_are_read_only_and_bounded_by_default(dev_role):
    assert dev_role["default_read_only"] == "on"
    assert dev_role["statement_timeout"] == "30s"


def test_every_write_is_refused_by_default(dev_role):
    assert set(dev_role["by_default"].values()) == {
        "refused: ReadOnlySQLTransactionError"
    }, dev_role["by_default"]


def test_the_grants_still_refuse_once_the_default_is_switched_off(dev_role):
    assert dev_role["read_only_switched_off"] == "off"
    durable = {
        k: v for k, v in dev_role["with_default_off"].items() if k not in SESSION_LOCAL
    }
    assert set(durable.values()) == {"refused: InsufficientPrivilegeError"}, durable


def test_the_query_tools_guard_tells_the_two_roles_apart(dev_role):
    """scripts/prod_query.py sends this ahead of every query and sends the
    query only on a plain false. The fast tests answer it from a mock, so
    this is the one place its SQL meets a database: a slip in its schema list
    would otherwise pass the owner with every test green."""
    assert dev_role["guard_as_role"] is False
    assert dev_role["guard_as_owner"] is True
    # The owner can write in both schemas, so it would pass with either name
    # misspelt. These two can each write in exactly one.
    assert dev_role["guard_as_dev_role_writes_public"] is True
    assert dev_role["guard_as_dev_role_writes_wiki"] is True


def test_nothing_was_changed(dev_role):
    assert dev_role["probe_row_survived"] == 1
    assert dev_role["made_table_exists"] is False
