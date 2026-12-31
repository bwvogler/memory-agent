"""The rules on SQL the agent writes for household tables (app/tablesql.py).

These are the lexical half of the control. The other half is the database
role the SQL runs as, which tests/test_household_roles.py proves against a
real Postgres; nothing here is what keeps the wiki out of reach.
"""

from __future__ import annotations

import pytest

from app import tablesql
from app.tablesql import TableError


def test_statements_are_split_on_semicolons_outside_quotes_and_comments():
    sql = """
        INSERT INTO t (a) VALUES ('one; two');  -- not; a split
        UPDATE t SET a = $tag$ three; four $tag$ /* five; /* six; */ seven */;
        UPDATE "odd;name" SET a = E'it\\'s; fine'
    """
    parts = tablesql.split(sql)

    assert len(parts) == 3
    assert parts[0].startswith("INSERT INTO t")
    assert "three; four" in parts[1]
    assert parts[2].startswith('UPDATE "odd;name"')


def test_a_doubled_quote_does_not_end_the_string():
    assert (
        len(tablesql.split("INSERT INTO t VALUES ('it''s; here'); DELETE FROM t")) == 2
    )


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT 'never closed",
        'SELECT "never closed',
        "SELECT /* never closed",
        "SELECT $a$ x",
    ],
)
def test_an_unterminated_quote_or_comment_is_refused(sql):
    with pytest.raises(TableError):
        tablesql.split(sql)


def test_a_positional_parameter_is_not_a_dollar_quote():
    assert tablesql.split("SELECT $1; SELECT $2") == ["SELECT $1", "SELECT $2"]


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT * FROM things",
        "WITH x AS (SELECT 1) SELECT * FROM x",
        "select t.name from things t join loans l on l.thing_id = t.id;",
        "TABLE things",
        "VALUES (1), (2)",
    ],
)
def test_a_query_is_one_read(sql):
    assert tablesql.check_query(sql)


@pytest.mark.parametrize(
    "sql",
    [
        "",
        "SELECT 1; SELECT 2",
        "DELETE FROM things",
        "UPDATE things SET a = 1 RETURNING *",
        "EXPLAIN ANALYZE DELETE FROM things",
        "SELECT pg_advisory_lock(1)",
        "SELECT * FROM household_undo.c1__things",
        "COPY things TO STDOUT",
    ],
)
def test_a_query_that_is_not_one_plain_read_is_refused(sql):
    with pytest.raises(TableError):
        tablesql.check_query(sql)


def test_a_change_may_create_restructure_and_fill_in_one_call():
    statements = tablesql.check_run(
        """
        CREATE TABLE things (
            id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY, name text);
        ALTER TABLE things ADD COLUMN first text, ADD COLUMN last text;
        UPDATE things SET first = split_part(name, ' ', 1);
        ALTER TABLE things DROP COLUMN name;
        CREATE UNIQUE INDEX things_first ON things (first);
        INSERT INTO things (first) VALUES ('a');
        DELETE FROM things WHERE first IS NULL;
        DROP INDEX things_first;
        COMMENT ON TABLE things IS 'lent out';
        """
    )
    assert len(statements) == 9


@pytest.mark.parametrize(
    "sql",
    [
        # Transaction control would end the transaction the copy was taken in.
        "INSERT INTO t VALUES (1); COMMIT",
        "BEGIN; DELETE FROM t",
        "ROLLBACK",
        "SAVEPOINT a",
        # Things a copy would not carry, or that run code.
        "CREATE VIEW v AS SELECT 1",
        "CREATE FUNCTION f() RETURNS int LANGUAGE sql AS 'select 1'",
        "CREATE TRIGGER t BEFORE INSERT ON x EXECUTE FUNCTION f()",
        "CREATE SCHEMA other",
        "CREATE EXTENSION dblink",
        "CREATE ROLE me",
        "DO $$ BEGIN PERFORM 1; END $$",
        "CALL something()",
        # Session and privilege.
        "SET ROLE owner",
        "RESET ROLE",
        "SET search_path = public",
        "GRANT ALL ON things TO PUBLIC",
        "COPY things FROM PROGRAM 'id'",
        "VACUUM",
        "LISTEN x",
        # The undo copies and advisory locks, by name.
        "DELETE FROM household_undo.c1__things",
        "UPDATE t SET a = pg_advisory_lock(1)",
    ],
)
def test_a_change_outside_plain_tables_is_refused(sql):
    with pytest.raises(TableError):
        tablesql.check_run(sql)


def test_a_read_sent_as_a_change_is_pointed_at_the_query_tool():
    with pytest.raises(TableError, match="mcp__tables__query"):
        tablesql.check_run("SELECT * FROM things")


def test_a_change_has_a_bound_on_its_size():
    with pytest.raises(TableError):
        tablesql.check_run("INSERT INTO t VALUES (1);" * (tablesql.MAX_STATEMENTS + 1))
    long = "x" * tablesql.MAX_SQL_CHARS
    with pytest.raises(TableError):
        tablesql.check_run(f"INSERT INTO t VALUES ('{long}')")  # noqa: S608 - never sent


def _table(name="things", **over):
    table = {
        "name": name,
        "kind": "r",
        "inherits": False,
        "columns": [
            {"name": "id", "default": None, "identity": True},
            {"name": "name", "default": None, "identity": False},
        ],
    }
    table.update(over)
    return table


def _shape(*tables, **counts):
    base = dict.fromkeys(
        ("functions", "triggers", "rules", "policies", "loose_sequences", "types"), 0
    )
    return {"tables": list(tables), **base, **counts}


def test_a_schema_of_plain_tables_is_supported():
    assert tablesql.unsupported(_shape(_table(), _table("loans"))) == []


@pytest.mark.parametrize(
    "shape",
    [
        _shape(_table(kind="v")),
        _shape(_table(name="Bad Name")),
        _shape(_table(name="x" * 41)),
        _shape(_table(inherits=True)),
        _shape(
            _table(
                columns=[
                    {
                        "name": "id",
                        "default": "nextval('things_id_seq'::regclass)",
                        "identity": False,
                    }
                ]
            )
        ),
        _shape(_table(columns=[{"name": "Bad", "default": None, "identity": False}])),
        _shape(_table(), functions=1),
        _shape(_table(), triggers=1),
        _shape(_table(), rules=1),
        _shape(_table(), policies=1),
        _shape(_table(), loose_sequences=1),
        _shape(_table(), types=1),
        _shape(*[_table(f"t{i}") for i in range(tablesql.MAX_TABLES + 1)]),
        _shape(
            _table(
                columns=[
                    {"name": f"c{i}", "default": None, "identity": False}
                    for i in range(tablesql.MAX_COLUMNS + 1)
                ]
            )
        ),
    ],
)
def test_what_a_copy_could_not_put_back_is_refused_after_the_fact(shape):
    """The post-state check: a statement that slipped the lexical rules (a
    serial column, say, is just `CREATE TABLE`) still cannot commit."""
    assert tablesql.unsupported(shape)


def test_identifiers_are_quoted_whatever_they_hold():
    assert tablesql.quote_ident('a"b') == '"a""b"'
    assert tablesql.qualified("things") == '"household"."things"'


@pytest.mark.parametrize(
    "sql",
    [
        'CREATE TABLE U&"household\\005Fundo".evil (a int)',
        "INSERT INTO things (name) VALUES (u&'\\0061')",
        "CREATE TABLE pg_temp.scratch (a int)",
    ],
)
def test_a_name_spelled_by_code_point_and_a_temporary_table_are_refused(sql):
    # The first names the undo schema without containing its name.
    with pytest.raises(TableError):
        tablesql.check_run(sql)
