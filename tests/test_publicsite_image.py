"""The public sites app's real image, against the real Postgres, end to end.

tests/test_publicsite.py drives the app with the database stubbed, and
tests/test_site_public_role.py proves the database role with no app. This is
the two together, and the only test that builds `publicsite/Dockerfile`: the
image boots, reaches a household's database as `site_public`, and a signed-in
visitor's click arrives as a row.

Google is not here. A session cookie is made with the test stack's own
secret, which is what a completed sign-in leaves behind.
"""

# ruff: noqa: E501, S608 - the setup program is held in a string, and its
# SQL is built from names fixed in this file.

from __future__ import annotations

import json
import time

import httpx
import pytest

from publicsite import session

from .conftest import app_exec

pytestmark = pytest.mark.container

URL = "http://localhost:18090"
# The same values as the `publicsite` service in tests/compose.test.yml.
SECRET = "test-only-session-secret-0123456789abcdef"  # noqa: S105 - a test value
HANDLE = "probe"

_COMMON = r"""
import asyncio, json, os, pathlib, sys
from urllib.parse import urlsplit, urlunsplit

import asyncpg

OWNER = os.environ["KB_DATABASE_URL"]
SCRIPTS = pathlib.Path(os.environ.get("SCRIPTS_DIR", "/srv/scripts"))
_parts = urlsplit(OWNER)
_host = _parts.hostname + (f":{_parts.port}" if _parts.port else "")
os.environ["KB_TABLES_DATABASE_URL"] = urlunsplit(
    _parts._replace(netloc=f"household_agent:probe@{_host}"))
os.environ["SITE_PUBLIC_URL"] = "http://localhost:18090"
os.environ["SITE_HANDLE"] = "probe"

from app import kb, sitesql, sitestore, tablestore as ts

async def reset(owner):
    for table in ("site_proposals", "site_publications", "site_previews", "site_events",
                  "site_visitors", "site_versions", "sites"):
        await owner.execute(f"DROP TABLE IF EXISTS public.{table} CASCADE")
    for schema in ("site_api", "household", "household_undo"):
        await owner.execute(f"DROP SCHEMA IF EXISTS {schema} CASCADE")
    for name in ("site_public", "household_agent", "household_site"):
        if await owner.fetchval("SELECT 1 FROM pg_roles WHERE rolname = $1", name):
            await owner.execute(f"DROP OWNED BY {name}")
        await owner.execute(f"DROP ROLE IF EXISTS {name}")
    if await owner.fetchval("SELECT to_regclass('public.table_changes') IS NOT NULL"):
        await owner.execute("TRUNCATE public.table_changes RESTART IDENTITY")
"""

SETUP = (
    _COMMON
    + r"""
PAGE = "<!DOCTYPE html><html><body><h1>Library</h1><script>site.query('items')</script></body></html>"
STATEMENTS = [
    {"name": "items", "kind": "read",
     "sql": "SELECT t.id, t.name, l.who = :visitor AS mine, l.name AS borrower "
            "FROM things t LEFT JOIN loans l ON l.thing_id = t.id ORDER BY t.id"},
    {"name": "borrow", "kind": "write", "params": {"id": "bigint"},
     "sql": "INSERT INTO loans (thing_id, who, name) SELECT :id, :visitor, :visitor_name "
            "WHERE NOT EXISTS (SELECT 1 FROM loans WHERE thing_id = :id)"},
]

async def main():
    owner = await asyncpg.connect(OWNER)
    await reset(owner)
    await owner.execute("CREATE ROLE household_agent LOGIN PASSWORD 'probe'")
    await owner.execute("CREATE ROLE household_site NOLOGIN")
    await owner.execute("CREATE ROLE site_public LOGIN PASSWORD 'probe'")
    for name in ("household-roles.sql", "site-public-role.sql"):
        await owner.execute((SCRIPTS / name).read_text())
    await owner.close()
    assert await ts.start(), ts.status()
    assert await sitestore.start(), sitestore.status()
    await ts.run(
        '''
        CREATE TABLE things (id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY, name text NOT NULL);
        CREATE TABLE loans (id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
            thing_id bigint NOT NULL REFERENCES things(id), who text, name text);
        INSERT INTO things (name) VALUES ('ladder'), ('drill');
        ''', summary="library", actor="probe")
    checked = await sitestore.check(sitesql.compile_all(STATEMENTS))
    await sitestore.create("library", title="Lending library", slug="library", by="probe")
    await sitestore.save_version("library", html=PAGE, statements=checked, by="probe")
    await sitestore.publish("pub-1", "library", 1, by="probe")
    await sitestore.save_version(
        "library", html=PAGE.replace("Library", "Library draft"), by="probe")
    # Only the page changed since the publish, so no press is asked for.
    preview = await sitestore.mint_preview("library", by="probe")
    sitestore.stop(); await ts.close(); await kb.close_pool()
    print("PROBE " + json.dumps({"preview": preview["url"]}))

asyncio.run(main())
"""
)

READ = (
    _COMMON
    + r"""
async def main():
    owner = await asyncpg.connect(OWNER)
    loans = [dict(r) for r in await owner.fetch(
        "SELECT thing_id, who, name FROM household.loans ORDER BY thing_id")]
    visitors = [dict(r) for r in await owner.fetch(
        "SELECT id, google_sub, email, name FROM public.site_visitors ORDER BY id")]
    events = {r["kind"]: r["n"] for r in await owner.fetch(
        "SELECT kind, count(*) AS n FROM public.site_events GROUP BY kind")}
    changed = [r["changed"] for r in await owner.fetch(
        "SELECT changed FROM public.site_events WHERE kind = 'write' ORDER BY id")]
    await owner.close()
    print("PROBE " + json.dumps(
        {"loans": loans, "visitors": visitors, "events": events, "changed": changed}))

asyncio.run(main())
"""
)

TEARDOWN = (
    _COMMON
    + r"""
async def main():
    owner = await asyncpg.connect(OWNER)
    await reset(owner)
    await owner.close()
    print("PROBE {}")

asyncio.run(main())
"""
)


def _probe(program: str) -> dict:
    result = app_exec("python", "-c", program, workdir="/srv")
    for line in result.stdout.splitlines():
        if line.startswith("PROBE "):
            return json.loads(line.removeprefix("PROBE "))
    pytest.fail(f"probe printed no result:\n{result.stdout}\n{result.stderr}")


def _wait_for_boot() -> None:
    deadline = time.time() + 90
    while time.time() < deadline:
        try:
            if httpx.get(f"{URL}/healthz", timeout=5).status_code == httpx.codes.OK:
                return
        except httpx.HTTPError:
            pass
        time.sleep(1)
    pytest.fail("the public sites app did not answer /healthz")


@pytest.fixture(scope="module")
def published(stack):
    """A published lending library, and a draft with a preview address."""
    _wait_for_boot()
    made = _probe(SETUP)
    try:
        # The roles were just created, perhaps replacing ones a connection
        # the app still holds was made as. Its first call after that fails
        # and clears the pool; wait until the site answers.
        deadline = time.time() + 60
        while time.time() < deadline:
            ready = httpx.get(f"{URL}/{HANDLE}/library", timeout=20)
            if ready.status_code == httpx.codes.OK:
                break
            time.sleep(1)
        yield made
    finally:
        _probe(TEARDOWN)


def _visitor(sub: str, name: str) -> httpx.Client:
    cookie = session.sign(
        SECRET,
        "session",
        {"sub": sub, "email": f"{name.lower()}@example.com", "name": name},
    )
    return httpx.Client(base_url=URL, cookies={"site_session": cookie}, timeout=20)


def _run(client: httpx.Client, path: str, name: str, args: dict | None = None):
    return client.post(
        path,
        json={"name": name, "args": args or {}},
        headers={"Origin": URL, "X-Site-Call": "1"},
    )


def test_the_image_boots_and_reaches_the_household_as_its_narrow_role(published):
    # Fresh, not the cached answer from before the role existed.
    deadline = time.time() + 90
    body: dict = {}
    while time.time() < deadline:
        body = httpx.get(f"{URL}/healthz", timeout=10).json()
        if body["api"]["ready"] == 1:
            break
        time.sleep(5)
    assert body["ok"] is True
    assert body["configured"] is True
    assert body["households"] == 1
    assert body["api"] == {"ready": 1, "mismatched": 0, "unreachable": 0}
    # And says what it is and what it keeps, under the names it was given.
    for path in ("/", "/privacy"):
        page = httpx.get(f"{URL}{path}", timeout=10)
        assert page.status_code == httpx.codes.OK
        assert "Probe pages" in page.text
        assert "owner@example.com" in page.text


def test_a_visitor_signs_in_sees_the_page_and_their_click_becomes_a_row(published):
    with httpx.Client(base_url=URL, timeout=20) as nobody:
        unsigned = nobody.get(f"/{HANDLE}/library")
        assert "Sign in with Google" in unsigned.text
        assert "<iframe" not in unsigned.text
        assert _run(nobody, f"/{HANDLE}/library/call", "items").status_code == 401

    with _visitor("sub-ann", "Ann") as ann, _visitor("sub-bob", "Bob") as bob:
        wrapper = ann.get(f"/{HANDLE}/library")
        assert wrapper.status_code == httpx.codes.OK
        assert 'sandbox="allow-scripts"' in wrapper.text
        assert "<h1>Library</h1>" not in wrapper.text

        frame = ann.get(
            f"/{HANDLE}/library/frame", headers={"Sec-Fetch-Dest": "iframe"}
        )
        assert "<h1>Library</h1>" in frame.text
        assert frame.headers["content-security-policy"].startswith(
            "sandbox allow-scripts;"
        )

        rows = _run(ann, f"/{HANDLE}/library/call", "items").json()["rows"]
        assert [r["name"] for r in rows] == ["ladder", "drill"]

        took = _run(
            ann,
            f"/{HANDLE}/library/call",
            "borrow",
            {"id": 1, "visitor": "v999", "visitor_name": "Mallory"},
        )
        assert took.json() == {"ok": True, "changed": 1}
        again = _run(bob, f"/{HANDLE}/library/call", "borrow", {"id": 1})
        assert again.json() == {"ok": True, "changed": 0}

        seen_by_bob = _run(bob, f"/{HANDLE}/library/call", "items").json()["rows"]
        assert (seen_by_bob[0]["borrower"], seen_by_bob[0]["mine"]) == ("Ann", False)

        refused = _run(ann, f"/{HANDLE}/library/call", "secrets")
        assert refused.status_code == httpx.codes.BAD_REQUEST
        assert refused.json()["error"] == "unknown_statement"
        bad = _run(ann, f"/{HANDLE}/library/call", "borrow", {"id": "x"})
        assert bad.status_code == httpx.codes.UNPROCESSABLE_ENTITY
        elsewhere = ann.post(
            f"/{HANDLE}/library/call",
            json={"name": "items"},
            headers={"Origin": "https://evil.example", "X-Site-Call": "1"},
        )
        assert elsewhere.status_code == httpx.codes.FORBIDDEN

    after = _probe(READ)
    ann_id = next(v["id"] for v in after["visitors"] if v["google_sub"] == "sub-ann")
    assert after["loans"] == [{"thing_id": 1, "who": f"v{ann_id}", "name": "Ann"}]
    assert after["events"]["open"] == 1
    # Three writes were tried and are logged; one changed a row.
    assert after["events"]["write"] == 3
    assert after["changed"] == [1, 0, None]


def test_a_preview_shows_the_draft_without_sign_in_and_writes_nothing(published):
    path = published["preview"].removeprefix(URL)
    with httpx.Client(base_url=URL, timeout=20) as member:
        assert "Changes are not saved" in member.get(path).text
        frame = member.get(f"{path}/frame", headers={"Sec-Fetch-Dest": "iframe"})
        assert "<h1>Library draft</h1>" in frame.text
        assert _run(member, f"{path}/call", "items").json()["ok"] is True
        write = _run(member, f"{path}/call", "borrow", {"id": 2})
        assert write.status_code == httpx.codes.FORBIDDEN
        assert write.json()["error"] == "preview_reads_only"
        assert member.get(f"/preview/{HANDLE}/{'x' * 43}").status_code == 404


def test_an_address_nobody_published_is_a_404_with_the_headers_still_on(published):
    response = httpx.get(f"{URL}/{HANDLE}/nothing-here", timeout=20)

    assert response.status_code == httpx.codes.NOT_FOUND
    assert response.headers["x-content-type-options"] == "nosniff"
    assert "frame-ancestors 'none'" in response.headers["content-security-policy"]
    assert httpx.get(f"{URL}/nobody/library", timeout=20).status_code == 404
