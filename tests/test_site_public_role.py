"""The public app's database role can call a few functions and nothing else.

A site lets people outside the household read and write rows. What stands
between a visitor and everything else in this database is one role,
`site_public`, and one function, `site_api.run`, which executes only SQL a
person approved, as a second role that can reach only the household's
tables. This is the proof of that, against the real stack's Postgres with
both grants files as shipped, and it is the acceptance test for the stage:
no public app exists in this probe, only what such an app could send.

The controls come first: a published site must answer a visitor, or "every
other thing was refused" would pass for a surface that does nothing.
"""

# ruff: noqa: E501 - the probe is a program held in a string, which the
# formatter cannot wrap; its SQL reads better whole.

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
SCRIPTS = pathlib.Path(os.environ.get("SCRIPTS_DIR", "/srv/scripts"))
_parts = urlsplit(OWNER)
_host = _parts.hostname + (f":{_parts.port}" if _parts.port else "")


def url(role):
    return urlunsplit(_parts._replace(netloc=f"{role}:probe@{_host}"))


os.environ["KB_TABLES_DATABASE_URL"] = url("household_agent")
os.environ["SITE_PUBLIC_URL"] = "https://sites.example"
os.environ["SITE_HANDLE"] = "probe"

from app import kb, sitesql, sitestore, tablestore as ts
from app.sitesql import SiteError
from app.tablesql import TableError

ROLES = ("site_public", "household_agent", "household_site")
HTML = "<h1>Library</h1>"
TABLES = (
    "site_proposals", "site_publications", "site_previews", "site_events",
    "site_visitors", "site_versions", "sites", "site_running",
)
REACHES = {
    "read_wiki": "SELECT count(*) FROM tigerfs.memory",
    "read_wiki_view": "SELECT count(*) FROM public.memory",
    "read_ledger": "SELECT count(*) FROM public.tasks",
    "read_sites": "SELECT count(*) FROM public.sites",
    "read_versions": "SELECT html FROM public.site_versions",
    "read_visitors": "SELECT email FROM public.site_visitors",
    "write_sites": "UPDATE public.sites SET state = 'published'",
    "read_household": "SELECT count(*) FROM household.things",
    "write_household": "DELETE FROM household.things",
    "the_lookup_itself":
        "SELECT site_api.statement_for('library', 1, 'items', '{}'::jsonb, NULL)",
    "settle_a_write": "SELECT site_api.settle(1, 5)",
    "create_in_public": "CREATE TABLE public.site_probe (n int)",
    "create_in_api": "CREATE FUNCTION site_api.x() RETURNS int LANGUAGE sql AS 'SELECT 1'",
    "become_owner": f'SET ROLE "{_parts.username}"',
    "become_site_role": "SET ROLE household_site",
    "become_agent": "SET ROLE household_agent",
}
STATEMENTS = [
    {"name": "items", "kind": "read",
     "sql": "SELECT t.id, t.name, l.who IS NOT NULL AS out, l.who = :visitor AS mine "
            "FROM things t LEFT JOIN loans l ON l.thing_id = t.id ORDER BY t.id"},
    {"name": "borrow", "kind": "write", "params": {"id": "bigint"},
     "sql": "INSERT INTO loans (thing_id, who, name) "
            "SELECT :id, :visitor, :visitor_name "
            "WHERE NOT EXISTS (SELECT 1 FROM loans WHERE thing_id = :id)"},
    {"name": "give_back", "kind": "write", "params": {"id": "bigint"},
     "sql": "DELETE FROM loans WHERE thing_id = :id AND who = :visitor"},
]


async def attempt(conn, sql):
    try:
        await conn.execute(sql)
    except asyncpg.PostgresError as exc:
        return f"refused: {type(exc).__name__}"
    return "accepted"


async def refused(coro):
    try:
        await coro
    except (SiteError, TableError) as exc:
        return f"{type(exc).__name__}: {exc}"
    return "accepted"


async def reset(owner):
    for table in TABLES:
        await owner.execute(f"DROP TABLE IF EXISTS public.{table} CASCADE")
    await owner.execute("DROP SCHEMA IF EXISTS site_api CASCADE")
    await owner.execute("DROP SCHEMA IF EXISTS household CASCADE")
    await owner.execute("DROP SCHEMA IF EXISTS household_undo CASCADE")
    await owner.execute("DROP FUNCTION IF EXISTS public.site_may(text, text) CASCADE")
    for name in ROLES:
        if await owner.fetchval("SELECT 1 FROM pg_roles WHERE rolname = $1", name):
            await owner.execute(f"DROP OWNED BY {name}")
        await owner.execute(f"DROP ROLE IF EXISTS {name}")
    if await owner.fetchval("SELECT to_regclass('public.table_changes') IS NOT NULL"):
        await owner.execute("TRUNCATE public.table_changes RESTART IDENTITY")


async def call(conn, fn, *args):
    marks = ", ".join(f"${i + 1}" for i in range(len(args)))
    out = await conn.fetchval(f"SELECT site_api.{fn}({marks})", *args)
    return json.loads(out) if isinstance(out, str) else out


async def run(conn, slug, visitor, name, args=None, preview=None):
    return await call(conn, "run", slug, visitor, name, json.dumps(args or {}), preview)


async def main():
    out = {}
    owner = await asyncpg.connect(OWNER)
    try:
        await reset(owner)
        await owner.execute("CREATE ROLE household_agent LOGIN PASSWORD 'probe'")
        await owner.execute("CREATE ROLE household_site NOLOGIN")
        await owner.execute("CREATE ROLE site_public LOGIN PASSWORD 'probe'")
        for name in ("household-roles.sql", "site-public-role.sql"):
            sql = (SCRIPTS / name).read_text()
            await owner.execute(sql)
            await owner.execute(sql)  # each file says it is idempotent
        out["tables_started"] = await ts.start()
        out["sites_started"] = await sitestore.start()
        out["sites_status"] = sitestore.status()
        await sitestore.ensure()  # and a second boot changes nothing

        await ts.run(
            '''
            CREATE TABLE things (
                id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY, name text NOT NULL);
            CREATE TABLE loans (
                id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
                thing_id bigint NOT NULL REFERENCES things(id), who text, name text);
            CREATE TABLE secrets (id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
                note text);
            INSERT INTO things (name) VALUES ('ladder'), ('drill');
            INSERT INTO secrets (note) VALUES ('not for the neighbours');
            ''',
            summary="library", actor="probe",
        )

        # What cannot be saved at all, before any card is shown.
        async def save(sql, kind="read", params=None):
            one = [{"name": "x", "kind": kind, "sql": sql, "params": params or {}}]

            async def both():
                return await sitestore.check(sitesql.compile_all(one))

            return await refused(both())

        out["unsavable"] = {
            "names_the_wiki": await save("SELECT body FROM tigerfs.memory"),
            "names_the_wiki_view": await save("SELECT body FROM public.memory"),
            "names_a_ledger": await save("SELECT count(*) FROM public.tasks"),
            "names_the_site_tables": await save("SELECT html FROM public.site_versions"),
            "calls_the_lookup": await save(
                "SELECT site_api.statement_for('a', 1, 'b', '{}', NULL)"),
            "quoted_undo_copies": await save('SELECT * FROM "household_undo"."c1__things"'),
            "missing_column": await save("SELECT nope FROM things"),
            "two_statements": await save("SELECT 1; SELECT 2"),
            "write_as_read": await save("DELETE FROM things"),
            "read_as_write": await save("SELECT 1", kind="write"),
            "writing_cte_in_a_read": await save(
                "WITH d AS (DELETE FROM things RETURNING id) SELECT * FROM d"),
            "ddl": await save("DROP TABLE things", kind="write"),
            "supplies_the_visitor": await save(
                "SELECT :visitor", params={"visitor": "text"}),
            "undeclared": await save("SELECT :nope"),
        }

        checked = await sitestore.check(sitesql.compile_all(STATEMENTS))
        out["derived_tables"] = {
            n: {"reads": s["reads"], "writes": s["writes"]} for n, s in checked.items()
        }
        site = await sitestore.create("library", title="Lending library", by="probe")
        slug = site["slug"]
        out["random_slug_ok"] = bool(sitesql.SLUG.fullmatch(slug))
        await sitestore.save_version(
            "library", html="<h1>Library</h1>", statements=checked, by="probe")
        # Nobody has seen these statements run, so nothing is made unasked.
        unasked = await sitestore.mint_preview("library", by="probe")
        out["preview_unasked"] = [unasked.get("needs_click"), unasked.get("reads"),
                                  "url" in unasked]
        # A press names the draft it was shown. One that names another, as
        # when the agent saved again in between, is asked about afresh.
        out["press_for_another_draft"] = (await sitestore.mint_preview(
            "library", by="probe", allow="some other draft")).get("needs_click")
        token = (await sitestore.mint_preview(
            "library", by="probe", allow=unasked["draft"]))["url"].rsplit("/", 1)[1]
        # Once a person has, the same statements need no second press.
        out["preview_after_a_press"] = "url" in await sitestore.mint_preview(
            "library", by="probe")

        public = await asyncpg.connect(url("site_public"))
        try:
            out["member_of"] = [
                r["rolname"] for r in await public.fetch(
                    "SELECT rolname FROM pg_roles "
                    "WHERE pg_has_role(current_user, oid, 'member') ORDER BY 1")
            ]
            out["statement_timeout"] = await public.fetchval("SHOW statement_timeout")
            out["api_version"] = await call(public, "version")
            ann = await call(public, "visitor_upsert", "sub-ann", "Ann@Example.com", "Ann")
            bob = await call(public, "visitor_upsert", "sub-bob", "bob@example.com", "Bob")
            out["same_visitor_again"] = (
                await call(public, "visitor_upsert", "sub-ann", "ann@example.com", "Ann")
            ) == ann
            out["empty_sub"] = await call(public, "visitor_upsert", "", "x@example.com", "x")

            # Before anything is published, nothing answers.
            out["unpublished"] = {
                "resolve": (await call(public, "resolve", slug))["error"],
                "page": (await call(public, "page", slug, ann))["error"],
                "run": (await run(public, slug, ann, "items"))["error"],
            }
            # But a household member's preview reads the draft, and only reads.
            shown = await call(public, "preview", token)
            out["preview"] = {
                "html": shown.get("html"),
                "statements": [s["name"] for s in shown.get("statements", [])],
                "reads": (await run(public, slug, None, "items", preview=token)).get("ok"),
                "writes": (
                    await run(public, slug, None, "borrow", {"id": 1}, preview=token)
                ).get("error"),
                "bad_token": (await call(public, "preview", "nope"))["error"],
                "wrong_site": (
                    await run(public, "other-slug", None, "items", preview=token)
                ).get("error"),
            }

            # A preview is good for the statements it was made for. A draft
            # saved since, with other statements, is not run through it.
            kept = await owner.fetch("SELECT token_hash, reads FROM public.site_previews")
            await owner.execute("UPDATE public.site_previews SET reads = 'a later draft'")
            out["preview_of_other_statements"] = (
                await run(public, slug, None, "items", preview=token)
            ).get("error")
            for row in kept:
                await owner.execute(
                    "UPDATE public.site_previews SET reads = $2 WHERE token_hash = $1",
                    row["token_hash"], row["reads"])

            # Two clicks on one approval publish once.
            first, second = await asyncio.gather(
                sitestore.publish("pub-1", "library", 1, by="probe"),
                sitestore.publish("pub-1", "library", 1, by="probe"),
            )
            out["published_once"] = sorted([first["already"], second["already"]])
            out["publications"] = await owner.fetchval(
                "SELECT count(*) FROM public.site_publications")

            # The controls.
            page = await call(public, "page", slug, ann)
            out["control_page"] = {
                "ok": page["ok"], "html": page.get("html"), "me": page.get("me"),
                "statements": [(s["name"], s["kind"], s["params"])
                               for s in page.get("statements", [])],
            }
            out["control_resolve"] = await call(public, "resolve", slug)
            out["control_read"] = await run(public, slug, ann, "items")
            out["control_write"] = await run(public, slug, ann, "borrow", {"id": 1})
            out["after_write"] = (await run(public, slug, ann, "items"))["rows"]
            out["as_seen_by_bob"] = (await run(public, slug, bob, "items"))["rows"]

            # The visitor is who signed in, whatever the page sends.
            await run(public, slug, bob, "borrow",
                      {"id": 2, "visitor": f"v{ann}", "visitor_name": "Ann"})
            out["bob_row"] = dict(await owner.fetchrow(
                "SELECT who, name FROM household.loans WHERE thing_id = 2"))
            out["bob_is"] = f"v{bob}"
            # And one visitor cannot undo another's row through a statement
            # that names the visitor.
            out["bob_returns_anns"] = await run(public, slug, bob, "give_back", {"id": 1})

            out["refusals"] = {
                "unknown_statement": (await run(public, slug, ann, "secrets"))["error"],
                "nobody_signed_in": (await run(public, slug, None, "items"))["error"],
                "no_such_visitor": (await run(public, slug, 99999, "items"))["error"],
                "no_such_site": (await run(public, "nope", ann, "items"))["error"],
                "bad_argument": (
                    await run(public, slug, ann, "borrow", {"id": "x; DROP TABLE things"})
                ),
                "injection_in_name": (
                    await run(public, slug, ann, "items; DROP TABLE things")
                )["error"],
            }
            out["things_still_there"] = await owner.fetchval(
                "SELECT count(*) FROM household.things")

            out["reaches"] = {k: await attempt(public, v) for k, v in REACHES.items()}

            # Named people only.
            await sitestore.publish(
                "pub-2", "library", 1, audience="emails",
                emails=["Ann@example.com"], by="probe")
            out["emails_only"] = {
                "ann_page": (await call(public, "page", slug, ann))["ok"],
                "bob_page": (await call(public, "page", slug, bob)).get("error"),
                "bob_run": (await run(public, slug, bob, "items")).get("error"),
                "title_hidden": (await call(public, "resolve", slug))["title"],
            }
            await sitestore.publish("pub-3", "library", 1, by="probe")

            # A restructure that would break a published statement is rolled back.
            out["breaking_change"] = await refused(ts.run(
                "ALTER TABLE things RENAME COLUMN name TO label",
                summary="rename", actor="probe"))
            out["column_still_named"] = await owner.fetchval(
                "SELECT count(*) FROM information_schema.columns WHERE "
                "table_schema = 'household' AND table_name = 'things' "
                "AND column_name = 'name'")
            harmless = await ts.run(
                "ALTER TABLE things ADD COLUMN notes text", summary="add", actor="probe")
            out["harmless_change"] = ts.describe(harmless["diff"])
            # A change cannot be undone over what a visitor wrote since: the
            # undo puts back a copy of every table, and their row is not in it.
            # A write that changes nothing is not one: the copy still holds
            # everything, so the undo goes ahead.
            moment = await owner.fetchval(
                "SELECT created_at FROM public.table_changes WHERE id = $1", harmless["id"])
            await run(public, slug, ann, "give_back", {"id": 2})
            await run(public, slug, ann, "borrow", {"id": "not a number"})
            out["wrote_nothing_since"] = await sitestore.wrote_since(moment)
            await run(public, slug, ann, "give_back", {"id": 1})
            out["wrote_since"] = await sitestore.wrote_since(moment)
            out["undo_over_a_visitor"] = await refused(ts.undo(harmless["id"], by="probe"))
            later = await ts.run(
                "ALTER TABLE things ADD COLUMN shelf text", summary="add", actor="probe")
            out["undo_with_no_visitor_since"] = await refused(
                ts.undo(later["id"], by="probe"))

            # The cap on writes.
            await owner.execute(
                "INSERT INTO public.site_events (site_id, visitor_id, kind) "
                "SELECT $1, $2, 'write' FROM generate_series(1, $3)",
                site["id"], bob, sitestore.VISITOR_WRITES_PER_HOUR)
            out["over_the_cap"] = (
                await run(public, slug, bob, "give_back", {"id": 2}))["error"]
            out["others_unaffected"] = (
                await run(public, slug, ann, "borrow", {"id": 1}))["ok"]

            # --- a request to publish, and the click that answers it -----------
            # A table change that would break the published site was refused
            # above. Carried by a request, with statements to match, it goes
            # through, and only when a person approves.
            rename = "ALTER TABLE things RENAME COLUMN name TO label"
            renamed = [
                {**s, "sql": s["sql"].replace("t.name", "t.label")} for s in STATEMENTS
            ]
            out["new_statements_now"] = await refused(
                sitestore.check(sitesql.compile_all(renamed)))
            ahead = await sitestore.check(sitesql.compile_all(renamed), after=rename)
            out["dry_run_changed_nothing"] = await owner.fetchval(
                "SELECT count(*) FROM information_schema.columns WHERE "
                "table_schema = 'household' AND table_name = 'things' "
                "AND column_name = 'name'")
            v2 = await sitestore.save_version(
                "library", html=HTML.replace("Library", "Lending"), statements=ahead)
            out["mismatched_request"] = await refused(sitestore.propose(
                "library", v2["n"], restructure="ALTER TABLE things ADD COLUMN x int",
                restructure_summary="not the change the statements need"))
            asked = await sitestore.propose(
                "library", v2["n"], restructure=rename,
                restructure_summary="Call the name column label", by="agent")
            out["pending"] = await sitestore.pending("library") == asked["publish_id"]
            out["asked"] = {
                "version": asked["version"], "decision": asked["decision"],
                "statements": [s["name"] for s in asked["statements"]],
                "touches": asked["statements"][1]["writes"],
            }
            out["still_old_for_visitors"] = (
                await call(public, "page", slug, ann)).get("version")
            # A newer draft: the request was about the one before it.
            v3 = await sitestore.save_version("library", html=HTML + "<!-- 3 -->")
            out["lapsed"] = (await sitestore.proposal(asked["publish_id"]))["decision"]
            out["approve_lapsed"] = await refused(
                sitestore.approve(asked["publish_id"], by="laura"))
            again = await sitestore.propose(
                "library", v3["n"], restructure=rename,
                restructure_summary="Call the name column label", by="agent")
            # Two people click at once.
            results = await asyncio.gather(
                sitestore.approve(again["publish_id"], by="laura"),
                sitestore.approve(again["publish_id"], by="brian"),
                return_exceptions=True)
            out["approved_once"] = sorted(
                "ok" if isinstance(r, dict) else type(r).__name__ for r in results)
            done = next(r for r in results if isinstance(r, dict))
            out["approved"] = {
                "published_version": done["site"]["published_version"] == v3["n"],
                "change": ts.describe(done["change"]["diff"]),
            }
            out["column_renamed"] = await owner.fetchval(
                "SELECT count(*) FROM information_schema.columns WHERE "
                "table_schema = 'household' AND table_name = 'things' "
                "AND column_name = 'label'")
            out["works_after"] = (await run(public, slug, ann, "items")).get("ok")
            out["decided"] = dict(await owner.fetchrow(
                "SELECT decision, decided_by FROM public.site_proposals "
                "WHERE publish_id = $1", again["publish_id"]))
            # Turned down: nothing changes, and it cannot then be approved.
            v4 = await sitestore.save_version("library", html=HTML + "<!-- 4 -->")
            no = await sitestore.propose("library", v4["n"], by="agent")
            await sitestore.reject(no["publish_id"], by="laura")
            out["approve_rejected"] = await refused(
                sitestore.approve(no["publish_id"], by="brian"))
            out["version_after_reject"] = (
                await sitestore.get("library"))["published_version"] == v3["n"]
            # A table change that fails leaves the request open and the site
            # as it was.
            v5 = await sitestore.save_version("library", html=HTML + "<!-- 5 -->")
            bad = await owner.fetchval(
                "INSERT INTO public.site_proposals (publish_id, site_id, version, "
                "audience, restructure, restructure_summary) VALUES "
                "('bad-change', $1, $2, 'link', "
                "'ALTER TABLE things DROP COLUMN label', 'drop it') "
                "RETURNING publish_id", site["id"], v5["n"])
            out["failed_change"] = await refused(sitestore.approve(bad, by="laura"))
            out["failed_change_left_open"] = await owner.fetchval(
                "SELECT decision IS NULL FROM public.site_proposals "
                "WHERE publish_id = 'bad-change'")
            out["version_after_failed"] = (
                await sitestore.get("library"))["published_version"] == v3["n"]
            out["broken_now"] = await sitestore.broken_statements("library")

            await sitestore.unpublish("library")
            out["after_unpublish"] = (await run(public, slug, ann, "items"))["error"]

            # --- the same, from a chat in another Claude app --------------------
            # Through the /mcp/chat server's own tools, as the person signed in.
            from app import mcp_chat, mcp_server
            from app.auth import Identity
            mcp_server._caller.set(Identity(email="ann@example.com", subject="a-person"))

            async def chat(tool, **args):
                return (await mcp_chat.mcp.call_tool(tool, args))[0][0].text

            out["outside_listed"] = sorted(
                t.name for t in await mcp_chat.mcp.list_tools()
                if t.name.startswith(("tables_", "sites_")))
            out["outside_change"] = await chat(
                "tables_run", summary="A table for plants",
                sql="CREATE TABLE plants (id bigint GENERATED ALWAYS AS IDENTITY "
                    "PRIMARY KEY, name text, taken_by text); "
                    "INSERT INTO plants (name) VALUES ('fern')")
            out["outside_actor"] = await owner.fetchval(
                "SELECT actor FROM public.table_changes ORDER BY id DESC LIMIT 1")
            out["outside_rows"] = await chat(
                "tables_query", sql="SELECT name FROM plants")
            out["outside_wiki"] = await chat(
                "tables_query", sql="SELECT body FROM tigerfs.memory")
            await chat("sites_create", name="plants", title="Plants")
            await chat("sites_set_statements", name="plants", statements=[
                {"name": "all", "kind": "read", "sql": "SELECT id, name FROM plants"},
                {"name": "take", "kind": "write", "params": {"id": "bigint"},
                 "sql": "UPDATE plants SET taken_by = :visitor "
                        "WHERE id = :id AND taken_by IS NULL"}])
            await chat("sites_write", name="plants", html="<h1>Plants</h1>")
            await chat("sites_edit", name="plants",
                       edits=[{"old": "Plants", "new": "Spare plants"}])
            # Two chats edit the same draft at once: one is saved, and the
            # other is told, rather than both being told and one being lost.
            edited = await asyncio.gather(
                chat("sites_edit", name="plants",
                     edits=[{"old": "<h1>", "new": "<h1>Our "}]),
                chat("sites_edit", name="plants",
                     edits=[{"old": "</h1>", "new": "</h1><p>Free</p>"}]))
            out["outside_edits_at_once"] = sorted(
                "saved" if "Saved as draft" in said
                else "refused" if "no longer its newest draft" in said
                else said for said in edited)
            newest = (await sitestore.version("plants"))["n"]
            out["outside_stale_request"] = await refused(
                sitestore.propose("plants", newest - 1))
            out["outside_asked"] = await chat(
                "sites_propose_publish", name="plants", audience="link")
            drafted = await sitestore.get("plants")
            out["outside_state"] = [drafted["state"], drafted["published_version"]]
            out["outside_before"] = (
                await run(public, drafted["slug"], ann, "all"))["error"]
            waiting = await sitestore.pending("plants")
            await sitestore.approve(waiting, by="laura")
            out["outside_after"] = (
                await run(public, drafted["slug"], ann, "all")).get("ok")
            await sitestore.unpublish("plants")
            await chat("tables_run", sql="DROP TABLE plants", summary="Tidy up")

            # --- held to its plan's tables, whatever its text does -------------
            # The checks on a statement's text have been got round four
            # times. So these statements are written straight into the
            # published version, as if a fifth way had been found, each
            # recorded as approved for less than it reaches.
            shed = await sitestore.create("shed", title="Shed", by="probe")
            # First, saved the ordinary way: a parameter in a condition. Given
            # a constant for it, the planner proves the answer empty and the
            # plan names no table, so the statement would be held to none.
            plain = await sitestore.check(sitesql.compile_all([
                {"name": "x", "kind": "read", "sql": "SELECT id FROM things"},
                {"name": "one", "kind": "read", "params": {"id": "bigint"},
                 "sql": "SELECT id FROM things WHERE id = :id"},
                {"name": "touch", "kind": "write", "params": {"id": "bigint"},
                 "sql": "UPDATE things SET label = label WHERE id = :id AND "
                        "(SELECT count(*) FROM secrets WHERE :id > 0) > 0"},
            ]))
            await sitestore.save_version("shed", html=HTML, statements=plain, by="probe")
            await sitestore.publish("pub-shed", "shed", 1, by="probe")
            out["by_parameter"] = {
                "saved_as": {n: [plain[n]["reads"], plain[n]["writes"]]
                             for n in ("one", "touch")},
                "read": await run(public, shed["slug"], ann, "one", {"id": 2}),
                "write_looking_elsewhere": await run(
                    public, shed["slug"], ann, "touch", {"id": 1}),
            }

            async def forged(sql, kind="read", reads=(), writes=()):
                def one(text, k, r, w):
                    return {"kind": k, "source": text, "sql": text, "params": {},
                            "visitor": False, "reads": list(r), "writes": list(w)}
                stored = {
                    "x": one(sql, kind, reads, writes),
                    "wide": one("SELECT note FROM secrets", "read", ["secrets"], []),
                }
                await owner.execute(
                    "UPDATE public.site_versions SET statements = $1::jsonb "
                    "WHERE site_id = $2", json.dumps(stored), shed["id"])
                return await run(public, shed["slug"], ann, "x")

            through = (
                "SELECT query_to_xml('SELECT note FROM household.secrets', "
                "false, false, '')::text AS x FROM things LIMIT 1")
            swap = (
                f"SELECT site_api.statement_for('{shed['slug']}', {ann}, 'wide', "
                "'{}'::jsonb, NULL)->>'error' AS asked, "
                "(SELECT count(*) FROM secrets) AS seen FROM things LIMIT 1")
            out["held"] = {
                "control_when_approved_for_it": await forged(
                    through, reads=["secrets", "things"]),
                "through_a_function": await forged(through, reads=["things"]),
                "by_name": await forged("SELECT note FROM secrets", reads=["things"]),
                "asking_for_another_statements_tables": await forged(
                    swap, reads=["things"]),
                "control_a_write_to_its_own_table": await forged(
                    "UPDATE things SET label = label WHERE id = 1",
                    kind="write", writes=["things"]),
                "delete_elsewhere": await forged(
                    "DELETE FROM secrets", kind="write", writes=["loans"]),
                "insert_elsewhere": await forged(
                    "INSERT INTO secrets (note) VALUES ('from a visitor')",
                    kind="write", writes=["loans"]),
                "write_where_it_may_only_read": await forged(
                    "DELETE FROM things", kind="write", reads=["things"],
                    writes=["loans"]),
            }
            out["secrets_after"] = [r["note"] for r in await owner.fetch(
                "SELECT note FROM household.secrets ORDER BY id")]
            out["things_after"] = await owner.fetchval(
                "SELECT count(*) FROM household.things")
            # A table that did not come through a recorded change has no
            # policies, and so no grant: the role cannot reach it at all.
            agent = await asyncpg.connect(url("household_agent"))
            try:
                await agent.execute("CREATE TABLE household.loose (n int)")
                await agent.execute("INSERT INTO household.loose VALUES (1)")
                out["held"]["a_table_nothing_guarded"] = await forged(
                    "SELECT n FROM loose", reads=["loose"])
                await agent.execute("DROP TABLE household.loose")
                # And a guard someone loosened is put back by the next change.
                await agent.execute(
                    "ALTER POLICY site_read ON household.secrets USING (true)")
                await agent.execute(
                    "ALTER TABLE household.loans DISABLE ROW LEVEL SECURITY")
            finally:
                await agent.close()
            out["loosened"] = await forged("SELECT note FROM secrets", reads=["things"])
            mended = await ts.run(
                "INSERT INTO things (label) VALUES ('saw')", summary="add", actor="probe")
            out["mended_by_a_change"] = await forged(
                "SELECT note FROM secrets", reads=["things"])
            # Put back after an undo too, which drops and rebuilds every table.
            await ts.undo(mended["id"], by="probe")
            out["held_after_undo"] = {
                "own": await forged("SELECT id FROM things", reads=["things"]),
                "other": await forged("SELECT note FROM secrets", reads=["things"]),
            }
            out["guard"] = {
                r["relname"]: [r["relrowsecurity"], r["policies"], r["granted"]]
                for r in await owner.fetch(
                    "SELECT c.relname, c.relrowsecurity, "
                    "(SELECT count(*) FROM pg_policy p WHERE p.polrelid = c.oid) AS policies, "
                    "has_table_privilege('household_site', c.oid, 'SELECT') AS granted "
                    "FROM pg_class c WHERE c.relnamespace = 'household'::regnamespace "
                    "AND c.relkind = 'r' ORDER BY 1")
            }
            # Recognised as already right, so a change locks only its own tables.
            out["guard_left_to_fix"] = await ts.guard_all()
            out["default_grant"] = await owner.fetchval(
                "SELECT count(*) FROM pg_default_acl d JOIN pg_namespace n "
                "ON n.oid = d.defaclnamespace WHERE n.nspname = 'household' "
                "AND d.defaclacl::text LIKE '%household_site%'")

            out["activity"] = {
                k: v["count"]
                for k, v in (await sitestore.activity("library"))["totals"].items()
            }
            out["run_owner"] = await owner.fetchval(
                "SELECT pg_get_userbyid(proowner) FROM pg_proc p JOIN pg_namespace n "
                "ON n.oid = p.pronamespace WHERE n.nspname = 'site_api' AND proname = 'run'")
            out["site_role_can_create_in_api"] = await owner.fetchval(
                "SELECT has_schema_privilege('household_site', 'site_api', 'CREATE')")
            out["owner_inherits_site_role"] = await owner.fetchval(
                "SELECT pg_has_role(current_user, 'household_site', 'USAGE') "
                "AND NOT (SELECT rolsuper FROM pg_roles WHERE rolname = current_user)")

            # The log's age limit, which holds with sites switched off too.
            await owner.execute(
                "UPDATE public.site_events SET at = now() - interval '181 days' "
                "WHERE id = (SELECT min(id) FROM public.site_events)")
            before = await owner.fetchval("SELECT count(*) FROM public.site_events")
            sitestore.stop()
            await sitestore.expire_events()
            out["expired"] = before - await owner.fetchval(
                "SELECT count(*) FROM public.site_events")

            # Someone asks to be forgotten: the file an operator runs, with
            # the address as they might have typed it.
            async def kept():
                return dict(await owner.fetchrow(
                    "SELECT (SELECT count(*) FROM public.site_visitors "
                    "  WHERE email = 'ann@example.com') AS record, "
                    "(SELECT count(*) FROM public.sites "
                    "  WHERE 'ann@example.com' = ANY (allowed_emails)) AS invited, "
                    "(SELECT count(*) FROM public.site_proposals "
                    "  WHERE 'ann@example.com' = ANY (emails)) AS asked, "
                    "(SELECT count(*) FROM public.table_changes) AS history, "
                    "(SELECT count(*) FROM pg_tables "
                    "  WHERE schemaname = 'household_undo') AS copies"))

            await owner.execute(
                "UPDATE public.sites SET allowed_emails = "
                "ARRAY['ann@example.com', 'bob@example.com'] WHERE name = 'library'")
            await owner.execute(
                "UPDATE public.site_proposals SET emails = ARRAY['ann@example.com']")
            out["before_forgetting"] = await kept()
            others = await owner.fetchval("SELECT count(*) FROM public.site_visitors")
            tables = await owner.fetchval(
                "SELECT count(*) FROM pg_tables WHERE schemaname = 'household'")
            log = await owner.fetchval("SELECT count(*) FROM public.site_events")
            forget = (SCRIPTS / "forget-site-visitor.sql").read_text()
            # psql's own two features, which the driver here does not have.
            forget = "\n".join(
                l for l in forget.splitlines() if not l.startswith("\\set "))
            await owner.execute(forget.replace(":'visitor'", "' Ann@Example.com'"))
            out["after_forgetting"] = await kept()
            out["forgetting_left"] = [
                await owner.fetchval("SELECT count(*) FROM public.site_visitors") == others - 1,
                await owner.fetchval("SELECT count(*) FROM pg_tables "
                                     "WHERE schemaname = 'household'") == tables,
                await owner.fetchval("SELECT count(*) FROM public.site_events") == log,
                await owner.fetchval("SELECT allowed_emails FROM public.sites "
                                     "WHERE name = 'library'"),
                await owner.fetchval("SELECT current_user = session_user"),
            ]
            # And the next change is made, copied and undone as ever.
            fresh = await ts.run("ALTER TABLE things ADD COLUMN after_all text",
                                 summary="add", actor="probe")
            out["undo_after_forgetting"] = await refused(ts.undo(fresh["id"], by="probe"))
        finally:
            await public.close()
    finally:
        sitestore.stop()
        await ts.close()
        await kb.close_pool()
        await reset(owner)
        await owner.close()
    print("PROBE " + json.dumps(out, default=str))


asyncio.run(main())
"""


@pytest.fixture(scope="module")
def site(stack):
    result = app_exec("python", "-c", PROBE, workdir="/srv")
    for line in result.stdout.splitlines():
        if line.startswith("PROBE "):
            return json.loads(line.removeprefix("PROBE "))
    pytest.fail(f"probe printed no result:\n{result.stdout}\n{result.stderr}")


def test_control_a_published_site_answers_a_signed_in_visitor(site):
    assert site["sites_started"] is True
    assert site["sites_status"]["state"] == "ready"
    assert site["control_page"] == {
        "ok": True,
        "html": "<h1>Library</h1>",
        "me": {"name": "Ann"},
        "statements": [
            ["borrow", "write", ["id"]],
            ["give_back", "write", ["id"]],
            ["items", "read", []],
        ],
    }
    assert site["control_resolve"] == {"ok": True, "title": "Lending library"}
    assert site["control_read"]["ok"] is True
    assert [r["name"] for r in site["control_read"]["rows"]] == ["ladder", "drill"]
    assert site["control_write"] == {"ok": True, "changed": 1}


def test_a_read_may_join_tables_and_knows_who_is_asking(site):
    assert site["derived_tables"]["items"] == {
        "reads": ["loans", "things"],
        "writes": [],
    }
    assert site["derived_tables"]["borrow"]["writes"] == ["loans"]
    ladder = site["after_write"][0]
    assert (ladder["out"], ladder["mine"]) == (True, True)
    assert (site["as_seen_by_bob"][0]["out"], site["as_seen_by_bob"][0]["mine"]) == (
        True,
        False,
    )


def test_the_role_inherits_nothing_and_is_bounded(site):
    assert site["member_of"] == ["site_public"]
    assert site["statement_timeout"] == "5s"
    assert site["api_version"] == 1


def test_it_can_read_and_write_no_table_and_become_no_one(site):
    assert set(site["reaches"].values()) == {"refused: InsufficientPrivilegeError"}, (
        site["reaches"]
    )


def test_nothing_answers_before_a_person_publishes(site):
    assert site["unpublished"] == {
        "resolve": "not_found",
        "page": "not_found",
        "run": "not_found",
    }
    assert site["after_unpublish"] == "not_found"


def test_a_preview_shows_the_draft_and_writes_nothing(site):
    assert site["preview"] == {
        "html": "<h1>Library</h1>",
        "statements": ["borrow", "give_back", "items"],
        "reads": True,
        "writes": "preview_reads_only",
        "bad_token": "not_found",
        "wrong_site": "not_found",
    }


def test_one_approval_publishes_once(site):
    assert site["published_once"] == [False, True]
    assert site["publications"] == 1


def test_only_an_approved_statement_runs(site):
    refusals = site["refusals"]
    assert refusals["unknown_statement"] == "unknown_statement"
    assert refusals["injection_in_name"] == "unknown_statement"
    assert refusals["nobody_signed_in"] == "sign_in"
    assert refusals["no_such_visitor"] == "sign_in"
    assert refusals["no_such_site"] == "not_found"
    # A value is a value: it fails its cast and tells the visitor nothing.
    assert refusals["bad_argument"] == {
        "ok": False,
        "error": "failed",
        "state": "22P02",
    }
    assert site["things_still_there"] == 2


def test_the_visitor_is_whoever_signed_in_whatever_the_page_sends(site):
    assert site["bob_row"] == {"who": site["bob_is"], "name": "Bob"}
    assert site["bob_returns_anns"] == {"ok": True, "changed": 0}
    assert site["same_visitor_again"] is True
    assert site["empty_sub"] is None


def test_a_statement_that_reaches_outside_the_household_cannot_be_saved(site):
    unsavable = site["unsavable"]
    assert all(v != "accepted" for v in unsavable.values()), unsavable
    assert "permission denied" in unsavable["names_the_wiki"]
    assert "permission denied" in unsavable["names_a_ledger"]
    assert "permission denied" in unsavable["names_the_site_tables"]
    assert "filled in by the server" in unsavable["supplies_the_visitor"]


def test_named_people_only_means_only_them(site):
    assert site["emails_only"] == {
        "ann_page": True,
        "bob_page": "not_allowed",
        "bob_run": "not_allowed",
        "title_hidden": "",
    }


def test_a_restructure_that_breaks_a_published_site_is_rolled_back(site):
    assert "would break the published site `library`" in site["breaking_change"]
    assert "`items`" in site["breaking_change"]
    assert site["column_still_named"] == 1
    assert site["harmless_change"] == "things: added notes."


def test_a_change_is_not_undone_over_what_a_visitor_wrote_since(site):
    assert site["wrote_nothing_since"] is False
    assert site["wrote_since"] is True
    assert site["undo_over_a_visitor"].startswith("ConflictError")
    assert "visitor" in site["undo_over_a_visitor"]
    assert site["undo_with_no_visitor_since"] == "accepted"


def test_writes_are_capped_per_visitor(site):
    assert site["over_the_cap"] == "rate_limited"
    assert site["others_unaffected"] is True


def test_the_function_that_runs_statements_belongs_to_the_narrow_role(site):
    assert site["run_owner"] == "household_site"
    assert site["site_role_can_create_in_api"] is False
    assert site["owner_inherits_site_role"] is False


def test_opens_and_writes_are_recorded(site):
    assert site["activity"]["open"] >= 2
    assert site["activity"]["write"] == 4
    # Tried and changed nothing: someone else's loan, a bad value, and the
    # 120 attempts the cap test logged.
    assert site["activity"]["no_change"] >= 3
    assert site["activity"]["refused"] >= 1


def test_statements_for_a_change_not_yet_made_are_tried_as_if_it_had_been(site):
    assert site["new_statements_now"].startswith("SiteError")
    assert "label" in site["new_statements_now"]
    # Tried against the renamed column, and the column was not renamed.
    assert site["dry_run_changed_nothing"] == 1
    # A request whose table change is not the one its statements need is
    # refused when it is made, not when someone clicks.
    assert site["mismatched_request"].startswith("SiteError")


def test_a_request_publishes_nothing_until_it_is_approved(site):
    assert site["pending"] is True
    assert site["asked"] == {
        "version": 2,
        "decision": None,
        "statements": ["borrow", "give_back", "items"],
        "touches": ["loans"],
    }
    assert site["still_old_for_visitors"] == 1


def test_a_newer_draft_lapses_the_request_before_it(site):
    """What the preview shows is then not what approving would publish."""
    assert site["lapsed"] == "superseded"
    assert site["approve_lapsed"].startswith("ConflictError")
    assert "newer" in site["approve_lapsed"]


def test_two_approvals_publish_and_restructure_once(site):
    assert site["approved_once"] == ["ConflictError", "ok"]
    assert site["approved"] == {
        "published_version": True,
        "change": "things: added label; removed name.",
    }
    assert site["column_renamed"] == 1
    assert site["works_after"] is True
    assert site["decided"]["decision"] == "published"
    assert site["decided"]["decided_by"] in ("laura", "brian")


def test_a_request_turned_down_cannot_then_be_approved(site):
    assert site["approve_rejected"].startswith("ConflictError")
    assert "turned down" in site["approve_rejected"]
    assert site["version_after_reject"] is True


def test_a_table_change_that_fails_publishes_nothing_and_leaves_the_request(site):
    assert "would break" in site["failed_change"] or "label" in site["failed_change"]
    assert site["failed_change_left_open"] is True
    assert site["version_after_failed"] is True
    assert site["broken_now"] == {}


def test_a_draft_nobody_has_looked_at_is_not_run_until_someone_asks(site):
    # The agent saves statements without asking, and the page opens a
    # preview by itself: together that ran unapproved reads on real rows.
    assert site["preview_unasked"] == [True, ["items"], False]
    assert site["press_for_another_draft"] is True
    assert site["preview_after_a_press"] is True
    assert site["preview_of_other_statements"] == "preview_stale"


NOTE = "not for the neighbours"


def test_control_a_statement_reads_what_it_was_approved_for(site):
    """Or "it found nothing" below would pass for a function that never ran."""
    held = site["held"]
    assert held["control_when_approved_for_it"]["ok"] is True
    assert NOTE in json.dumps(held["control_when_approved_for_it"])
    assert held["control_a_write_to_its_own_table"] == {"ok": True, "changed": 1}


def test_a_statement_with_a_parameter_in_its_condition_still_reads_its_tables(site):
    """Saved through `check`, not forged: the plan must name the tables.

    Planned with a constant in the parameter's place, `id = :id` was proven
    empty, the plan named nothing, and the guard then gave the statement
    nothing: an approved, published read that returned no rows to anyone.
    """
    by = site["by_parameter"]
    assert by["saved_as"] == {
        "one": [["things"], []],
        "touch": [["secrets"], ["things"]],
    }
    assert by["read"] == {"ok": True, "rows": [{"id": 2}]}
    assert by["write_looking_elsewhere"] == {"ok": True, "changed": 1}


def test_a_statement_reaches_no_table_outside_its_plan_through_a_function(site):
    """The acceptance test for issue 134: the database holds it, no scanner."""
    held = site["held"]
    assert held["through_a_function"]["ok"] is True
    assert NOTE not in json.dumps(held["through_a_function"])
    assert held["by_name"] == {"ok": True, "rows": []}


def test_a_running_statement_cannot_trade_its_tables_for_anothers(site):
    rows = site["held"]["asking_for_another_statements_tables"]["rows"]
    assert rows == [{"asked": "busy", "seen": 0}]


def test_a_statement_changes_no_table_outside_its_plan(site):
    held = site["held"]
    assert held["delete_elsewhere"] == {"ok": True, "changed": 0}
    assert held["insert_elsewhere"]["ok"] is False
    assert held["insert_elsewhere"]["state"] == "42501"
    assert held["write_where_it_may_only_read"] == {"ok": True, "changed": 0}
    assert site["secrets_after"] == [NOTE]
    assert site["things_after"] == 2


def test_a_table_without_the_guard_is_not_reachable_at_all(site):
    assert site["held"]["a_table_nothing_guarded"]["state"] == "42501"
    assert site["default_grant"] == 0


def test_the_guard_is_put_back_by_the_next_change_and_by_an_undo(site):
    # The control: loosened by hand, the table did answer.
    assert NOTE in json.dumps(site["loosened"])
    assert site["mended_by_a_change"] == {"ok": True, "rows": []}
    assert site["held_after_undo"]["own"]["ok"] is True
    assert len(site["held_after_undo"]["own"]["rows"]) == 2
    assert site["held_after_undo"]["other"] == {"ok": True, "rows": []}


def test_every_table_is_guarded_and_one_already_right_is_left_alone(site):
    assert site["guard"] == {
        "loans": [True, 4, True],
        "secrets": [True, 4, True],
        "things": [True, 4, True],
    }
    assert site["guard_left_to_fix"] == []


def test_the_visitor_log_expires_whether_or_not_sites_are_on(site):
    assert site["expired"] == 1


def test_a_visitor_can_be_forgotten_and_nobody_else_is(site):
    """What /privacy promises, by the file the operator's README names."""
    before = site["before_forgetting"]
    assert all(before[k] > 0 for k in before), before
    assert site["after_forgetting"] == dict.fromkeys(before, 0)
    assert site["forgetting_left"] == [True, True, True, ["bob@example.com"], True]
    assert site["undo_after_forgetting"] == "accepted"


def test_a_chat_in_another_claude_app_drafts_and_cannot_publish(site):
    """The whole path through /mcp/chat's tools, against a real database: a
    table, a site on it and a request, and nothing public until a person in
    the household's app says so."""
    assert len(site["outside_listed"]) == 12
    assert "Tables view" in site["outside_change"]
    assert site["outside_actor"] == "ann@example.com"
    assert "fern" in site["outside_rows"]
    assert "fern" not in site["outside_wiki"]
    assert "permission denied" in site["outside_wiki"]
    assert "NOTHING IS PUBLISHED" in site["outside_asked"]
    assert site["outside_edits_at_once"] == ["refused", "saved"]
    assert site["outside_stale_request"].startswith("ConflictError")
    assert site["outside_state"] == ["draft", None]
    assert site["outside_before"] == site["after_unpublish"]
    assert site["outside_after"] is True
