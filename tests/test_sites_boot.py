"""Sites come up at every start, for an owner that is not a superuser.

The stack's own database user is a superuser, and a hosted database's owner
is not. That difference hid a defect: setting sites up worked once in
production and was refused at every start after it, because one statement
touched a function that belongs to another role by then. So this starts the
app's tables and sites several times, each in a process of its own, as an
owner made the way a hosting provider makes one.
"""

from __future__ import annotations

import json

import pytest

from .conftest import app_exec

pytestmark = pytest.mark.container

PROBE = r"""
import asyncio, json, os, pathlib, subprocess, sys
from urllib.parse import urlsplit, urlunsplit

import asyncpg

SUPER = os.environ["KB_DATABASE_URL"]
SCRIPTS = pathlib.Path(os.environ.get("SCRIPTS_DIR", "/srv/scripts"))
_parts = urlsplit(SUPER)
_host = _parts.hostname + (f":{_parts.port}" if _parts.port else "")
ROLES = {
    "household_agent": "LOGIN PASSWORD 'probe'",
    "household_site": "NOLOGIN",
    "site_public": "LOGIN PASSWORD 'probe'",
}

BOOT = '''
import asyncio, json
from app import kb, sitestore, tablestore
async def main():
    await kb.ensure_ledger()
    await tablestore.start()
    await sitestore.start()
    if not await tablestore.catalog():
        await tablestore.run("CREATE TABLE things (id bigint PRIMARY KEY)",
                             summary="a table", actor="probe")
    print(json.dumps([tablestore.status(), sitestore.status()]))
asyncio.run(main())
'''


def url(role, database):
    return urlunsplit(
        _parts._replace(netloc=f"{role}:probe@{_host}", path=f"/{database}"))


async def drop(conn):
    await conn.execute("DROP DATABASE IF EXISTS boot_probe WITH (FORCE)")
    if await conn.fetchval("SELECT 1 FROM pg_roles WHERE rolname = 'boot_owner'"):
        await conn.execute("DROP OWNED BY boot_owner CASCADE")
        await conn.execute("DROP ROLE boot_owner")


async def main():
    out = {}
    top = await asyncpg.connect(SUPER)
    await drop(top)
    try:
        await top.execute(
            "CREATE ROLE boot_owner LOGIN CREATEROLE PASSWORD 'probe'")
        await top.execute("CREATE DATABASE boot_probe OWNER boot_owner")
        for role, how in ROLES.items():
            if not await top.fetchval(
                    "SELECT 1 FROM pg_roles WHERE rolname = $1", role):
                await top.execute(f"CREATE ROLE {role} {how}")
            # What an owner has over a role it created itself.
            await top.execute(
                f"GRANT {role} TO boot_owner "
                "WITH ADMIN TRUE, INHERIT FALSE, SET FALSE")
        owner = await asyncpg.connect(url("boot_owner", "boot_probe"))
        out["superuser"] = await owner.fetchval(
            "SELECT rolsuper FROM pg_roles WHERE rolname = current_user")
        for name in ("household-roles.sql", "site-public-role.sql"):
            await owner.execute((SCRIPTS / name).read_text())
        env = {**os.environ,
               "KB_DATABASE_URL": url("boot_owner", "boot_probe"),
               "KB_TABLES_DATABASE_URL": url("household_agent", "boot_probe"),
               "SITE_PUBLIC_URL": "https://sites.example", "SITE_HANDLE": "probe"}
        out["starts"] = []
        for _ in range(3):
            done = subprocess.run([sys.executable, "-c", BOOT], env=env,
                                  capture_output=True, text=True, timeout=60)
            lines = done.stdout.strip().splitlines()
            out["starts"].append(
                json.loads(lines[-1]) if lines else done.stderr[-2000:])
        out["public_may_call"] = [r["fn"] for r in await owner.fetch(
            "SELECT p.oid::regprocedure::text AS fn FROM pg_proc p, "
            "LATERAL aclexplode(coalesce(p.proacl, acldefault('f', p.proowner))) a "
            "WHERE p.pronamespace = 'site_api'::regnamespace AND a.grantee = 0")]
        out["run_belongs_to"] = await owner.fetchval(
            "SELECT proowner::regrole::text FROM pg_proc "
            "WHERE pronamespace = 'site_api'::regnamespace AND proname = 'run'")
        await owner.close()
    finally:
        await drop(top)
        await top.close()
    print("RESULT " + json.dumps(out))


asyncio.run(main())
"""


@pytest.fixture(scope="module")
def boots(stack):
    result = app_exec("python", "-c", PROBE, workdir="/srv")
    for line in result.stdout.splitlines():
        if line.startswith("RESULT "):
            return json.loads(line.removeprefix("RESULT "))
    pytest.fail(f"probe printed no result:\n{result.stdout}\n{result.stderr}")


def test_sites_are_ready_at_every_start_and_not_only_the_first(boots):
    assert boots["superuser"] is False  # or this proves nothing
    for tables, sites in boots["starts"]:
        assert tables["state"] == "ready", tables
        assert sites["state"] == "ready", sites


def test_no_function_is_left_for_everyone_to_call(boots):
    assert boots["public_may_call"] == []
    assert boots["run_belongs_to"] == "household_site"
