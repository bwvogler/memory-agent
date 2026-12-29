"""scripts/prod_query.py: a developer session reads production, and only reads.

The role it connects as is the control (tests/test_dev_readonly_role.py);
these cover what the script adds: it never falls back to the owning role's
URL, it never sends what is plainly a write, it asks the server for a
read-only transaction, and nothing it prints carries the password.
"""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path

import httpx
import pytest

ROOT = Path(__file__).resolve().parent.parent
_spec = importlib.util.spec_from_file_location(
    "prod_query", ROOT / "scripts" / "prod_query.py"
)
assert _spec is not None
assert _spec.loader is not None
pq = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(pq)

URL = "postgresql://dev_readonly:s3cret-pw@db.example.test/neondb?sslmode=require"


def _client(rows=None, *, status=200, body=None, seen=None, owns=False):
    def handler(request: httpx.Request) -> httpx.Response:
        (query,) = json.loads(request.content)["queries"]
        if "can_write" in query["query"]:
            # The guard, always answered: it is a request of its own.
            guard = {"rows": [{"can_write": owns}]}
            return httpx.Response(200, json={"results": [guard]})
        if seen is not None:
            seen.append(request)
        if body is not None:
            return httpx.Response(status, json=body)
        return httpx.Response(status, json={"results": [{"rows": rows or []}]})

    return httpx.Client(transport=httpx.MockTransport(handler))


def _never():
    def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError(f"a request was sent: {request.url}")

    return httpx.Client(transport=httpx.MockTransport(handler))


# --- which database ---------------------------------------------------------


def test_the_owning_roles_url_is_never_used_instead():
    with pytest.raises(pq.Refused, match="PROD_READONLY_DATABASE_URL is not set"):
        pq.database_url({"KB_DATABASE_URL": "postgresql://owner:pw@db/neondb"})


def test_an_empty_variable_is_unset():
    with pytest.raises(pq.Refused):
        pq.database_url({pq.ENV: "  "})


def test_main_without_the_variable_sends_nothing(monkeypatch, capsys):
    monkeypatch.delenv(pq.ENV, raising=False)
    monkeypatch.setenv("KB_DATABASE_URL", "postgresql://owner:pw@db/neondb")
    monkeypatch.setattr(pq.httpx, "Client", lambda **_kwargs: _never())

    assert pq.main(["SELECT 1"]) == 1
    assert "deliberately not" in capsys.readouterr().err


# --- what is sent -----------------------------------------------------------


@pytest.mark.parametrize(
    "sql",
    [
        "DELETE FROM tasks",
        "update tasks set title = 'x'",
        "INSERT INTO tasks VALUES (1)",
        "DROP TABLE memory",
        "-- just looking\nTRUNCATE conversation_events",
        "/* SELECT */ ALTER ROLE dev_readonly SET default_transaction_read_only = off",
        "SET default_transaction_read_only = off",
        "BEGIN",
    ],
)
def test_a_write_is_refused_before_anything_is_sent(sql):
    with pytest.raises(pq.Refused, match="only reads are sent"):
        pq.run(sql, URL, client=_never())


@pytest.mark.parametrize(
    "sql",
    ["SELECT 1; DELETE FROM tasks", "SELECT 1;\nSELECT 2", "SELECT ';' AS semi"],
)
def test_a_second_statement_is_refused(sql):
    with pytest.raises(pq.Refused, match="one statement at a time"):
        pq.run(sql, URL, client=_never())


@pytest.mark.parametrize("sql", ["", "   ", "-- nothing here", ";"])
def test_nothing_to_run_is_refused(sql):
    with pytest.raises(pq.Refused, match="no statement"):
        pq.run(sql, URL, client=_never())


def test_a_read_asks_the_server_for_a_read_only_transaction():
    seen: list[httpx.Request] = []

    rows, more = pq.run(
        "SELECT kind FROM turn_outcomes;",
        URL,
        client=_client([{"kind": "chat"}], seen=seen),
    )

    assert rows == [{"kind": "chat"}] and more is False
    (request,) = seen
    assert str(request.url) == "https://db.example.test/sql"
    assert request.headers["Neon-Batch-Read-Only"] == "true"
    assert request.headers["Neon-Connection-String"] == URL
    (query,) = json.loads(request.content)["queries"]
    # Wrapped, one row past the limit, and without the trailing semicolon.
    assert query["query"] == (
        "SELECT * FROM (\nSELECT kind FROM turn_outcomes\n) AS prod_query_rows "  # noqa: S608
        f"LIMIT {pq.DEFAULT_LIMIT + 1}"
    )


def test_a_result_past_the_limit_is_cut_and_says_so():
    rows, more = pq.run(
        "SELECT n", URL, limit=2, client=_client([{"n": 1}, {"n": 2}, {"n": 3}])
    )

    assert rows == [{"n": 1}, {"n": 2}]
    assert more is True


def test_a_limit_of_zero_sends_the_query_as_written():
    seen: list[httpx.Request] = []

    pq.run("SELECT n FROM t", URL, limit=0, client=_client([], seen=seen))

    assert json.loads(seen[0].content)["queries"][0]["query"] == "SELECT n FROM t"


@pytest.mark.parametrize("sql", ["EXPLAIN SELECT 1", "SHOW statement_timeout"])
def test_what_cannot_be_a_subquery_is_not_wrapped(sql):
    seen: list[httpx.Request] = []

    pq.run(sql, URL, client=_client([], seen=seen))

    assert json.loads(seen[0].content)["queries"][0]["query"] == sql


def test_every_stock_query_is_one_read():
    for name, sql in pq.NAMED.items():
        _, first = pq.checked(sql)
        assert first in pq.WRAPPED, name


# --- what comes back --------------------------------------------------------


def test_the_databases_own_refusal_is_reported():
    client = _client(status=400, body={"message": 'column "nope" does not exist'})

    with pytest.raises(pq.Refused, match='column "nope" does not exist'):
        pq.run("SELECT nope", URL, client=client)


def test_no_message_carries_the_url_or_its_password():
    echoing = _client(
        status=400, body={"message": f"could not connect with {URL} (s3cret-pw)"}
    )

    with pytest.raises(pq.Refused) as refusal:
        pq.run("SELECT 1", URL, client=echoing)

    assert "s3cret-pw" not in str(refusal.value)
    assert "[redacted]" in str(refusal.value)


def test_a_password_cut_in_half_by_the_length_limit_is_still_redacted():
    padding = "x" * (600 - len("the database refused it: ") - 4)
    client = _client(status=400, body={"message": f"{padding}s3cret-pw and more"})

    with pytest.raises(pq.Refused) as refusal:
        pq.run("SELECT 1", URL, client=client)

    assert "s3cr" not in str(refusal.value)


def test_a_percent_encoded_password_is_redacted_in_both_spellings():
    url = "postgresql://dev_readonly:p%40ss%2Fword@db.example.test/neondb"
    client = _client(status=400, body={"message": "bad p@ss/word or p%40ss%2Fword"})

    with pytest.raises(pq.Refused) as refusal:
        pq.run("SELECT 1", url, client=client)

    assert "p@ss" not in str(refusal.value)
    assert "p%40ss" not in str(refusal.value)


@pytest.mark.parametrize("owns", [True, None, "f"])
def test_a_role_that_can_write_never_has_its_query_run(owns):
    """The owner's URL, or the mount role's, under the read-only name: the
    database is asked what the role can change before anything else is sent.
    Anything but a plain `false` is a refusal, so a guard that could not
    answer does not pass - and the query is not sent, so neither its rows nor
    an error quoting a cell can come back."""
    seen: list[httpx.Request] = []
    client = _client([{"secret": "row"}], owns=owns, seen=seen)

    with pytest.raises(pq.Refused, match="can change tables"):
        pq.run("SELECT 1", URL, client=client)

    assert seen == []


def test_the_guard_is_asked_first_and_read_only():
    order: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        (query,) = json.loads(request.content)["queries"]
        guard = "can_write" in query["query"]
        order.append("guard" if guard else "query")
        assert request.headers["Neon-Batch-Read-Only"] == "true"
        row = {"can_write": False} if guard else {"n": 1}
        return httpx.Response(200, json={"results": [{"rows": [row]}]})

    client = httpx.Client(transport=httpx.MockTransport(handler))

    assert pq.run("SELECT 1 AS n", URL, client=client) == ([{"n": 1}], False)
    assert order == ["guard", "query"]


def test_an_advisory_lock_is_never_sent():
    with pytest.raises(pq.Refused, match="advisory"):
        pq.run("SELECT pg_advisory_xact_lock(1)", URL, client=_never())


def test_a_comment_marker_inside_a_literal_fails_closed():
    statement, _ = pq.checked("SELECT 1 WHERE 'a' LIKE '%--%'; DROP TABLE x")

    # Cut at the marker: the rest, second statement included, is never sent.
    assert statement == "SELECT 1 WHERE 'a' LIKE '%"


def test_a_connection_failure_is_a_refusal_without_the_password():
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError(f"no route to {URL}", request=request)

    client = httpx.Client(transport=httpx.MockTransport(handler))

    with pytest.raises(pq.Refused) as refusal:
        pq.run("SELECT 1", URL, client=client)

    assert "could not reach the database" in str(refusal.value)
    assert "s3cret-pw" not in str(refusal.value)


def test_the_table_bounds_a_long_cell_and_flattens_newlines():
    text = pq.table([{"id": 1, "data": "line one\nline two " + "x" * 200, "n": None}])
    header, rule, row = text.splitlines()

    assert header.split() == ["id", "data", "n"]
    assert "\\n" in row and row.rstrip().endswith("…")
    assert len(row) < pq.MAX_CELL + 20
    assert set(rule) <= {"-", " "}


def test_no_rows_says_so():
    assert pq.table([]) == "(no rows)"
