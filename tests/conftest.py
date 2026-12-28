"""Test configuration: opt-in tiers and the Docker stack fixture.

The fast tier imports app modules directly and needs nothing installed beyond
the runtime requirements. The container tier builds and runs the real image,
because the bugs this suite exists to catch were all silent: a missing COPY, a
Postgres too old for the schema, a permission mode that blocked a subprocess.
None of them raised anything - they just quietly did nothing. Only running the
real thing tells "worked" apart from "did nothing".
"""

from __future__ import annotations

import dataclasses
import json
import os
import subprocess
import time
from pathlib import Path

import httpx
import pytest
from dotenv import load_dotenv

REPO_ROOT = Path(__file__).resolve().parent.parent

# A project name of its own, so teardown's `down -v` cannot touch the volumes
# of a dev stack started with a plain `docker compose up`.
PROJECT = "memory-agent-test"
BASE_URL = "http://localhost:18080"

# The per-user scratch dir for DEV_FAKE_EMAIL=dev@localhost.
USER_SLUG = "dev_localhost"

_COMPOSE = [
    "docker",
    "compose",
    "-p",
    PROJECT,
    "-f",
    str(REPO_ROOT / "docker-compose.yml"),
    "-f",
    str(REPO_ROOT / "tests" / "compose.test.yml"),
]


def pytest_addoption(parser):
    parser.addoption(
        "--container",
        action="store_true",
        default=False,
        help="run the Docker smoke tier (slow, ~3 min, no API key needed)",
    )
    parser.addoption(
        "--live",
        action="store_true",
        default=False,
        help="run one real agent turn (spends tokens; implies --container)",
    )


@pytest.fixture(autouse=True)
def _no_ambient_typesafe_key(request, monkeypatch):
    """Keep a developer's TYPESAFE_API_KEY out of every test that did not ask.

    `app.config.config` is read from the environment at import, and three
    modules consult app/decide.py on paths the fast tier exercises (the Stop
    guard, the search tool, the reflection gate). With a real key in the shell
    those tests would send their fixtures to TypeSafe and, in shadow mode,
    still pass - a tier documented as needing no key quietly making requests.
    A test that wants a key swaps `decide.config` itself, after this runs.
    """
    if "live" in request.keywords:
        return
    from app import decide  # noqa: PLC0415 - conftest must import without app deps

    monkeypatch.setattr(
        decide, "config", dataclasses.replace(decide.config, typesafe_api_key="")
    )


def pytest_collection_modifyitems(config, items):
    want_live = config.getoption("--live")
    # A live turn needs the stack, so --live implies --container.
    want_container = config.getoption("--container") or want_live

    skip_container = pytest.mark.skip(reason="needs --container")
    skip_live = pytest.mark.skip(reason="needs --live")
    for item in items:
        if "live" in item.keywords and not want_live:
            item.add_marker(skip_live)
        elif "container" in item.keywords and not want_container:
            item.add_marker(skip_container)


def compose(*args, check=True, capture=True):
    """Run a docker compose subcommand against the test project.

    `check` is handled here rather than by subprocess, because
    CalledProcessError prints the command and the exit status and drops the
    stderr - so a failure inside the container arrives as sixty lines of
    subprocess internals ending in "returned non-zero exit status 1", and the
    Python traceback that actually says what went wrong is thrown away. That
    happened, cost a diagnosis, and is the reason this is not `check=check`.
    """
    result = subprocess.run(
        [*_COMPOSE, *args],
        check=False,
        capture_output=capture,
        text=True,
        cwd=REPO_ROOT,
    )
    if check and result.returncode != 0:
        pytest.fail(
            f"docker compose {' '.join(args)}\nexit {result.returncode}\n"
            f"--- stdout ---\n{result.stdout}\n--- stderr ---\n{result.stderr}",
            pytrace=False,
        )
    return result


def app_exec(*argv: str, workdir: str | None = None, check=True):
    """Run a command inside the running app container."""
    args = ["exec", "-T"]
    if workdir:
        args += ["-w", workdir]
    args += ["-e", "BD_NON_INTERACTIVE=1", "app", *argv]
    return compose(*args, check=check)


_LEDGER_CALL = (
    "import asyncio,json,sys\n"
    "from app import kb\n"
    "fn, args, kwargs = json.loads(sys.argv[1])\n"
    "async def main():\n"
    "    # A fresh process has no startup snapshot: settle the import the way\n"
    "    # startup does (idempotent), so the shipped reconcile will run.\n"
    "    await kb.ensure_ledger()\n"
    "    await kb.import_volume_ledgers()\n"
    "    try:\n"
    "        return await getattr(kb, fn)(*args, **kwargs)\n"
    "    finally:\n"
    "        await kb.close_pool()\n"
    "print('LEDGER ' + json.dumps(asyncio.run(main()), default=str))\n"
)


def ledger(fn: str, *args, **kwargs):
    """Call one `app.kb` ledger function inside the app container; its result.

    The task ledger is tables in the KB database (docs/decisions/0024), so the
    container tier reaches it the way the app does rather than through a
    binary. Arguments and the result travel as JSON.
    """
    payload = json.dumps([fn, list(args), kwargs])
    out = app_exec("python", "-c", _LEDGER_CALL, payload).stdout
    for line in out.splitlines():
        if line.startswith("LEDGER "):
            return json.loads(line.removeprefix("LEDGER "))
    msg = f"ledger call {fn} printed no result: {out}"
    raise AssertionError(msg)


def post_when_free(url: str, **kwargs) -> httpx.Response:
    """POST, retrying while the instance answers 409 busy.

    A turn that files a signal bead starts a reflection turn from `finish()`'s
    aftermath - after the client has already been told `done`, and a bead-filing
    subprocess later. That reflection is a real model call holding the whole
    instance, so the next live test's POST lands on a 409 it did nothing to
    deserve, and which one depends on timing. The refusal is the designed
    answer (test_container.py pins it directly); a live test that is about
    something else should wait its turn rather than fail on it.

    Gives up and returns the last response at `timeout_s`, so a turn that never
    finishes still surfaces as a failure with its body.
    """
    timeout_s = kwargs.pop("timeout_s", 300)
    kwargs.setdefault("timeout", 30)
    deadline = time.time() + timeout_s
    while True:
        response = httpx.post(url, **kwargs)
        if response.status_code != httpx.codes.CONFLICT or time.time() >= deadline:
            return response
        time.sleep(2)


def ledger_ids(**kwargs) -> set[str]:
    """The ids `kb.list_beads(**kwargs)` returns, e.g. `label="signal"`."""
    return {t["id"] for t in ledger("list_beads", **kwargs)}


@pytest.fixture(scope="session")
def stack(request):
    """Build and run the real stack for the session, then destroy it."""
    # A shell variable beats .env in compose, so what is set here is what the
    # container gets. Only --live is allowed a real key.
    #
    # This tier advertises "no API key needed" and its tests assert on a turn
    # that fails fast, so a real key breaks them twice over: the turn calls the
    # actual model, takes longer than wait_until_idle's deadline, and spends
    # tokens on a tier nobody expects to cost anything. That is not
    # hypothetical - .env was loaded here unconditionally, so every developer
    # with a key ran the smoke tier against the live API and watched two tests
    # fail for reasons unrelated to their change, while CI (which has no .env)
    # passed and disagreed with them.
    want_live = request.config.getoption("--live")
    if want_live and os.environ.get("ANTHROPIC_API_KEY") is None:
        load_dotenv(REPO_ROOT / ".env")

    if want_live:
        if os.environ.get("ANTHROPIC_API_KEY") is None:
            pytest.fail("--live needs ANTHROPIC_API_KEY in the environment or .env")
    else:
        # Deliberately overwrites a real key rather than deferring to it.
        os.environ["ANTHROPIC_API_KEY"] = "unused-by-the-smoke-tier"

    # The same override, for the same reason, for VOYAGE_API_KEY - and it is
    # not optional just because a missing one degrades soft instead of
    # failing. `docker compose` reads a project-directory `.env` file for
    # `${VAR}` substitution ITSELF, independent of this process's os.environ,
    # so the instant a developer's .env carries a real key, the plain
    # `--container` tier (no --live) would silently start talking to Voyage
    # too - not a crash, just a tier that advertised "no API key needed"
    # quietly spending real requests. Measured, not assumed: this exact
    # container run reported search.state=="hybrid" before this override
    # existed, on a bare `--container` invocation with no --live and no key
    # in this process's own environment.
    if not want_live:
        os.environ["VOYAGE_API_KEY"] = ""

    # TYPESAFE_API_KEY too, and in BOTH tiers. A key in a developer's .env
    # would otherwise have this stack sending turn descriptions and search
    # queries to a second third party, in shadow mode, changing no assertion
    # and saying nothing. Nothing that needs the stack asserts on Jev: the one
    # test that talks to it (tests/test_live_decide.py) runs in this process
    # and read its key at import, before this line.
    os.environ["TYPESAFE_API_KEY"] = ""

    compose("up", "-d", "--build")
    try:
        _wait_for_health()
        yield BASE_URL
    finally:
        compose("down", "-v", check=False)


@pytest.fixture(scope="session")
def tasks_ready(stack):
    """The task ledger's tables exist: startup creates them before serving.

    Asserted rather than assumed, through /healthz, because a ledger that could
    not start leaves every other ledger test failing for a reason it does not
    name.
    """
    health = httpx.get(f"{stack}/healthz", timeout=10).json()
    assert health["ledger"]["state"] == "ready", health["ledger"]
    return stack


def _wait_for_health(timeout_s: int = 180) -> None:
    """Wait for every subsystem the suite goes on to assert about.

    `kb_mounted` alone was not enough. The session store starts once, and when
    it lost a boot race the app logged it, set the store to None and carried on
    reporting a healthy mount - so the suite started against a stack that could
    not record anything, and failed twelve tests later in two places that read
    like unrelated flakes. Gating on `transcripts` here turns that into one
    failure, at startup, naming the subsystem.
    """
    deadline = time.time() + timeout_s
    last = ""
    while time.time() < deadline:
        try:
            r = httpx.get(f"{BASE_URL}/healthz", timeout=5)
            body = r.json() if r.status_code == 200 else {}
            if body.get("kb_mounted") and body.get("transcripts") == "ready":
                return
            last = r.text
        except Exception as exc:  # noqa: BLE001 - the stack is still starting
            last = str(exc)
        time.sleep(2)

    logs = compose("logs", "app", check=False).stdout or ""
    pytest.fail(
        f"stack never became healthy within {timeout_s}s.\n"
        f"last /healthz: {last}\n\n--- app logs (tail) ---\n"
        + "\n".join(logs.splitlines()[-30:])
    )


class FakeSkillLog:
    """`public.skill_log` as a list, with the table's two rules.

    The real SQL is checked in the container tier. What the fast tier needs is
    its behaviour: one row per `(change_id, kind)`, newest first with the old
    file's entries last, and an import that takes each old entry once (by its
    `sha`) and leaves out one whose changes are rows already. Set `fail` to
    make every call behave as an unreachable table does.
    """

    NAMES = (
        "log_skill_entry",
        "list_skill_log",
        "mark_skill_log_rolled_back",
        "import_skill_log",
        "count_unattributed_skill_log",
    )

    def __init__(self):
        self.rows: list[dict] = []
        self.imports: dict[str, int] = {}
        self.fail = False
        self.real: dict = {}
        self._clock = 0

    def _at(self) -> str:
        self._clock += 1
        return f"2026-12-28T10:{self._clock // 60:02d}:{self._clock % 60:02d}+00:00"

    def _add(self, **row) -> None:
        self.rows.append(
            {
                "id": len(self.rows) + 1,
                "at": self._at(),
                "skill": None,
                "summary": "",
                "trigger": None,
                "savepoint": None,
                "change_id": None,
                "by": None,
                "body": None,
                "rolled_back_at": None,
            }
            | row
        )

    async def log_skill_entry(self, kind, **fields) -> bool:
        if self.fail:
            return False
        change_id = fields.get("change_id")
        if change_id and any(
            r["change_id"] == change_id and r["kind"] == kind for r in self.rows
        ):
            return True
        self._add(kind=kind, **fields)
        return True

    async def list_skill_log(self, limit=500, skill=None):
        if self.fail:
            return None
        rows = [r for r in self.rows if skill is None or r["skill"] == skill]
        rows.sort(key=lambda r: (r["kind"] != "legacy", r["at"], r["id"]), reverse=True)
        legacy = [r for r in rows if r["kind"] == "legacy"]
        rows = [r for r in rows if r["kind"] != "legacy"] + legacy
        return {"rows": [dict(r) for r in rows[:limit]], "total": len(rows)}

    async def mark_skill_log_rolled_back(self, savepoints):
        if self.fail:
            return None
        marked = 0
        for row in self.rows:
            if (
                row["savepoint"] in savepoints
                and not row["rolled_back_at"]
                and row["kind"] != "undo"
            ):
                row["rolled_back_at"] = self._at()
                marked += 1
        return marked

    async def count_unattributed_skill_log(self):
        if self.fail:
            return None
        return sum(1 for r in self.rows if r["kind"] == "legacy" and not r["skill"])

    def _has(self, change_id, kind) -> bool:
        return any(r["change_id"] == change_id and r["kind"] == kind for r in self.rows)

    async def import_skill_log(self, source, entries, records=None):
        if self.fail:
            return None
        added = 0
        for record in records or []:
            if self._has(record["change_id"], record["kind"]):
                continue
            self._add(**{**record, "at": record["at"].isoformat()})
            added += 1
        # Newest first in the file, so the first entry gets the latest time.
        stamps = sorted((self._at() for _ in entries), reverse=True)
        for stamp, entry in zip(stamps, entries, strict=True):
            kind, ids = entry.get("covered_by") or ("", [])
            if ids and all(self._has(i, kind) for i in ids):
                continue
            if any(r.get("entry_sha") == entry["sha"] for r in self.rows):
                continue
            fields = ("summary", "body", "trigger", "savepoint", "skill")
            self._add(
                kind="legacy",
                entry_sha=entry["sha"],
                **{k: entry.get(k) for k in fields},
            )
            self.rows[-1]["at"] = stamp
            added += 1
        seen = source in self.imports
        self.imports[source] = self.imports.get(source, 0) + added
        return "already" if seen and not added else "imported"


@pytest.fixture(autouse=True)
def skill_log(monkeypatch):
    """Every fast test gets an in-memory skill log instead of a database.

    `evolve.log_changes` runs at the end of every reflection, and unpatched it
    would try to open a real connection pool from whatever test got there.
    `skill_log.real` holds the functions it replaced, for the tests of them.
    """
    from app import kb  # noqa: PLC0415 - keep conftest import-light

    fake = FakeSkillLog()
    for name in FakeSkillLog.NAMES:
        fake.real[name] = getattr(kb, name)
        monkeypatch.setattr(kb, name, getattr(fake, name))
    return fake


@pytest.fixture(autouse=True)
def _isolated_outbox_and_pending_reflection(tmp_path, monkeypatch):
    """Keep the message queue and the pending-reflection slot per test.

    Both are process-wide by design (app/outbox.py, agent.defer_reflection),
    and the slot is a file under WORK_DIR - without this a test that defers a
    reflection leaves it for every later test to find, and writes to a real
    /work on a developer's machine.
    """
    from app import agent  # noqa: PLC0415 - keep conftest import-light
    from app.outbox import outbox  # noqa: PLC0415

    slot = tmp_path / ".pending-reflection.json"
    monkeypatch.setattr(agent, "_pending_path", lambda: slot)
    outbox.clear()
    yield
    outbox.clear()
