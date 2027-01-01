"""The form of a site's statements (app/sitesql.py).

What a statement may reach is the database role's business and is proved in
the container tier (tests/test_site_public_role.py). This is the half that
is text: one statement, of the kind it claims, with its parameters named and
the visitor's own never supplied by a page.
"""

from __future__ import annotations

import pytest

from app import sitesql
from app.sitesql import SiteError


def _compile(sql, kind="read", params=None, name="items"):
    return sitesql.compile_statement(name, kind, sql, params or {})


def test_a_named_parameter_becomes_a_typed_lookup_in_the_one_argument():
    out = _compile(
        "UPDATE gifts SET claimed_by = :visitor WHERE id = :id AND claimed_by IS NULL",
        kind="write",
        params={"id": "bigint"},
    )

    assert out["sql"] == (
        "UPDATE gifts SET claimed_by = (($1::jsonb)->>'visitor')::text "
        "WHERE id = (($1::jsonb)->>'id')::bigint AND claimed_by IS NULL"
    )
    assert "$1" not in out["check_sql"]
    # Not a constant: the planner would fold one, and drop the table.
    assert "(((SELECT '{}'::jsonb))->>'id')::bigint" in out["check_sql"]
    assert out["source"].startswith("UPDATE gifts")
    assert out["params"] == {"id": "bigint"}
    assert out["visitor"] is True


def test_a_read_may_join_several_tables():
    out = _compile(
        "SELECT t.name, l.due FROM things t LEFT JOIN loans l ON l.thing_id = t.id"
    )
    assert out["kind"] == "read"
    assert out["visitor"] is False


def test_a_cast_a_string_and_a_quoted_name_are_not_parameters():
    out = _compile(
        "SELECT now()::date AS d, ':not_one' AS s, \"odd:name\" AS q, "
        "tags[1:2] AS t\nFROM things WHERE id = :id",
        params={"id": "bigint"},
    )
    assert out["sql"].count("$1::jsonb") == 1
    assert "':not_one'" in out["sql"]
    assert '"odd:name"' in out["sql"]
    assert "tags[1:2]" in out["sql"]
    assert "now()::date" in out["sql"]


def test_a_parameter_used_twice_is_declared_once():
    out = _compile(
        "SELECT 1 FROM loans WHERE thing_id = :id OR id = :id", params={"id": "bigint"}
    )
    assert out["sql"].count("->>'id'") == 2


@pytest.mark.parametrize("name", ["visitor", "visitor_name", "visitor_email"])
def test_the_visitors_own_values_cannot_be_declared_by_a_site(name):
    """Declared, a page could send one. They are the server's to fill."""
    with pytest.raises(SiteError, match="filled in by the server"):
        _compile(f"SELECT :{name}", params={name: "text"})


@pytest.mark.parametrize(
    ("sql", "kind", "params"),
    [
        ("", "read", {}),
        ("SELECT 1; SELECT 2", "read", {}),
        ("SELECT 1; DROP TABLE things", "read", {}),
        ("DELETE FROM things", "read", {}),
        ("SELECT 1", "write", {}),
        ("DROP TABLE things", "write", {}),
        ("TRUNCATE things", "write", {}),
        ("CREATE TABLE x (a int)", "write", {}),
        ("COPY things TO STDOUT", "read", {}),
        ("SELECT 1", "admin", {}),
        ("SELECT :nope", "read", {}),
        ("SELECT 1", "read", {"unused": "text"}),
        ("SELECT :id", "read", {"id": "regclass"}),
        ("SELECT :id", "read", {"id": "text; DROP TABLE x"}),
        ("SELECT :Bad", "read", {"Bad": "text"}),
        ("SELECT $1", "read", {}),
        ("SELECT site_api.statement_for('a', 1, 'b', '{}', NULL)", "read", {}),
        ('SELECT * FROM "site_api"."x"', "read", {}),
        ("SELECT * FROM household_undo.c1__things", "read", {}),
        ("SELECT pg_advisory_lock(1)", "read", {}),
        ("SELECT 'never closed", "read", {}),
        ("SELECT " + "1, " * 3000 + "1", "read", {}),
    ],
)
def test_a_statement_that_is_not_one_plain_read_or_write_is_refused(sql, kind, params):
    with pytest.raises(SiteError):
        _compile(sql, kind, params)


@pytest.mark.parametrize("name", ["", "Items", "1st", "has space", "x" * 41, "a-b"])
def test_a_statement_name_is_a_plain_word(name):
    with pytest.raises(SiteError):
        _compile("SELECT 1", name=name)


def test_a_sites_statements_are_a_short_list_with_unique_names():
    one = {"name": "items", "kind": "read", "sql": "SELECT 1"}
    assert list(sitesql.compile_all([one])) == ["items"]
    assert sitesql.compile_all([]) == {}

    with pytest.raises(SiteError, match="Two statements"):
        sitesql.compile_all([one, one])
    with pytest.raises(SiteError):
        sitesql.compile_all(
            [{**one, "name": f"s{i}"} for i in range(sitesql.MAX_STATEMENTS + 1)]
        )
    for bad in ("SELECT 1", [1], [{**one, "params": ["id"]}], {"items": one}):
        with pytest.raises(SiteError):
            sitesql.compile_all(bad)


def test_the_tables_a_statement_touches_come_from_the_databases_plan():
    plan = [
        {
            "Plan": {
                "Node Type": "ModifyTable",
                "Operation": "Insert",
                "Relation Name": "loans",
                "Schema": "household",
                "Plans": [
                    {
                        "Node Type": "Result",
                        "InitPlan": [],
                        "Plans": [
                            {
                                "Node Type": "Seq Scan",
                                "Relation Name": "loans",
                                "Schema": "household",
                            },
                            {
                                "Node Type": "Index Scan",
                                "Relation Name": "things",
                                "Schema": "household",
                            },
                            {
                                "Node Type": "Seq Scan",
                                "Relation Name": "memory",
                                "Schema": "tigerfs",
                            },
                        ],
                    }
                ],
            }
        }
    ]
    assert sitesql.tables_of(plan) == {
        "reads": ["things", "tigerfs.memory"],
        "writes": ["loans"],
    }
    assert sitesql.tables_of([{"Plan": {"Node Type": "Result"}}]) == {
        "reads": [],
        "writes": [],
    }


@pytest.mark.parametrize("slug", ["library", "kids-wishlist-2026", "a1b", "x" * 40])
def test_a_chosen_address_is_plain(slug):
    assert sitesql.clean_slug(f"  {slug.upper()} ") == slug


@pytest.mark.parametrize(
    "slug",
    ["", "ab", "-abc", "abc-", "a b c", "a/b", "a.b", "../etc", "x" * 41, "é" * 5],
)
def test_an_address_that_could_be_a_path_or_too_short_is_refused(slug):
    with pytest.raises(SiteError):
        sitesql.clean_slug(slug)


def test_allowed_emails_are_lowercased_and_deduplicated():
    assert sitesql.clean_emails([" Ann@Example.com", "ann@example.com", "b@x.org"]) == [
        "ann@example.com",
        "b@x.org",
    ]
    for bad in (
        ["not-an-email"],
        "ann@example.com",
        [f"a{i}@x.org" for i in range(201)],
    ):
        with pytest.raises(SiteError):
            sitesql.clean_emails(bad)


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT query_to_xml(:q, true, false, '')",
        "SELECT name, table_to_xml('money', true, false, '') FROM things",
        "SELECT Schema_To_Xml('household', true, false, '')",
    ],
)
def test_a_function_that_reads_whatever_its_text_names_is_refused(sql):
    # The plan shows no table for these, so the review said "reads no table".
    with pytest.raises(SiteError):
        sitesql.compile_statement(
            "peek", "read", sql, {"q": "text"} if ":q" in sql else {}
        )


@pytest.mark.parametrize(
    ("sql", "tied"),
    [
        ("UPDATE things SET who = :visitor WHERE id = :id AND who IS NULL", True),
        ("DELETE FROM loans WHERE id = :id AND who = :visitor", True),
        # A name is text another row may hold; it ties the write to nobody.
        ("UPDATE things SET note = :visitor_name WHERE id = :id", False),
        ("UPDATE things SET mail = :visitor_email WHERE id = :id", False),
        ("UPDATE things SET note = 'x' WHERE id = :id", False),
    ],
)
def test_only_the_visitor_itself_ties_a_write_to_who_is_signed_in(sql, tied):
    spec = sitesql.compile_statement("w", "write", sql, {"id": "integer"})
    assert spec["visitor"] is tied


@pytest.mark.parametrize(
    "sql",
    [
        # Runs its text as a query, and is not spelled `_to_xml`.
        "SELECT word, ndoc FROM ts_stat(:q)",
        "SELECT ts_rewrite('a'::tsquery, :q)",
        # The refused name, spelled so the text does not contain it.
        "SELECT U&\"query\\005Fto\\005Fxml\"(:q, true, false, '')::text AS x",
        'SELECT "ts_stat"(:q)',
        "SELECT pg_catalog.ts_stat (:q)",
        "SELECT some_function_nobody_checked(:q)",
    ],
)
def test_a_statement_may_call_only_functions_known_to_read_nothing(sql):
    with pytest.raises(SiteError):
        sitesql.compile_statement("peek", "read", sql, {"q": "text"})


@pytest.mark.parametrize(
    ("kind", "sql"),
    [
        ("read", "SELECT count(*), coalesce(max(price), 0)::numeric(8,2) FROM things"),
        (
            "read",
            "SELECT lower(name) AS n FROM things WHERE id IN (SELECT thing FROM loans)",
        ),
        ("read", "SELECT t.a FROM (VALUES (1), (2)) AS t(a) WHERE EXISTS (SELECT 1)"),
        (
            "read",
            "SELECT name, row_number() OVER (PARTITION BY who ORDER BY id) FROM things",
        ),
        ("read", "SELECT 'ts_stat(x)' AS label, name FROM things"),
        ("read", "SELECT t.name FROM things t LEFT JOIN LATERAL (SELECT 1) l ON true"),
        ("read", "SELECT who, count(*) FROM loans GROUP BY ROLLUP (who)"),
        (
            "write",
            "INSERT INTO rsvp (who, coming) VALUES (:visitor, true) "
            "ON CONFLICT (who) DO UPDATE SET coming = excluded.coming",
        ),
        ("write", 'INSERT INTO "Loans" (thing) VALUES (:id)'),
        ("write", "INSERT INTO loans (thing, who) VALUES (:id, :visitor)"),
        ("write", "INSERT INTO household.loans (thing, at) VALUES (:id, now())"),
        ("write", "UPDATE things SET who = :visitor WHERE id = :id AND (who IS NULL)"),
    ],
)
def test_ordinary_statements_are_not_taken_for_a_refused_call(kind, sql):
    sitesql.compile_statement(
        "ok", kind, sql, {"id": "integer"} if ":id" in sql else {}
    )


@pytest.mark.parametrize(
    "sql",
    [
        # Each hid `ts_stat` from the check while Postgres still ran it.
        # Written with a literal and no parameter, so nothing but the rule
        # on comments, backslashes and `$` refuses them.
        "SELECT word, ndoc FROM ts_stat/**/('select 1')",
        "SELECT word, ndoc FROM ts_stat -- x\n('select 1')",
        "SELECT name, E'a'\n'b\\' ' || (select string_agg(word, ',') "
        "from ts_stat('select 1')) || 'x' || E'\\'' AS extra FROM things",
        "SELECT name AS x$a$, (select string_agg(word, ',') "
        "from ts_stat('select 1')) AS y$a$ FROM things",
        "SELECT $q$ x $q$ AS label FROM things",
    ],
)
def test_a_statement_holds_nothing_the_check_and_the_database_read_differently(sql):
    with pytest.raises(SiteError):
        sitesql.compile_statement("peek", "read", sql, {})


@pytest.mark.parametrize(
    "sql",
    [
        # `(x).f` calls `f(x)`, with no bracket after the name.
        "SELECT name, ((:q).ts_stat).word AS extra FROM things",
        'SELECT ((:q)."ts_stat").word AS word',
        "SELECT (ARRAY[:q])[1].ts_stat",
        "SELECT :q.ts_stat",
    ],
)
def test_a_function_called_as_a_field_is_refused(sql):
    with pytest.raises(SiteError, match="field of a bracketed value"):
        sitesql.compile_statement("peek", "read", sql, {"q": "text"})
