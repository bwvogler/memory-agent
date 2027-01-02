"""Nothing on the event loop may wait on the wiki mount.

A file operation on the mount is a query TigerFS makes, and after the host
has suspended the machine its connections are dead: the operation waits for
the kernel to give up on one. On the event loop that stops every request,
health check and timeout in the process, which is what production did for
sixteen minutes on 30 December 2026. `tests/test_mount_stall.py` shows it
against the real mount; these are the parts the fast tier can hold.
"""

from __future__ import annotations

import ast
import asyncio
import json
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from app import kb

APP = Path(__file__).resolve().parent.parent / "app"

# Functions that read or write the mount and are not coroutines. A new one
# belongs here, so that an `async def` calling it directly fails this test.
MOUNT_CALLS = {
    "_allowed",
    "_creation_refusal",
    "_options",
    "_post_tool_use_failure",
    "_read_guide",
    "_read_skills",
    "_reflection_options",
    "_resolve_viewer_context",
    "_retirement_floor",
    "_skill_listing",
    "_system_prompt_append",
    "_target",
    "apply_kb_edit_safely",
    "check_edit",
    "describe_edit",
    "exposed_tables",
    "finalise_changes",
    "icon_dir",
    "is_mounted",
    "kb_skill_ages",
    "mutable_skill_path",
    "probe_control_surface",
    "read_kb_source",
    "resolve_kb_path",
    "restore_before",
    "retire_backlog_page",
    "retire_memory_file",
    "retired_skills",
    "seed_bootstrap",
    "seed_guide",
    "skill_inventory",
    "skill_of",
    "toggle_checkbox",
    "undo_change",
    "undo_kb_edit",
    "write_kb_body",
    "write_kb_file_safely",
}

# (coroutine, function it calls on the loop): why that one is left.
ON_THE_LOOP = {
    # Startup, before the first request is accepted, on connections the
    # mount opened seconds earlier.
    ("lifespan", "is_mounted"),
    ("lifespan", "probe_control_surface"),
    ("lifespan", "seed_guide"),
    ("lifespan", "retire_memory_file"),
    ("lifespan", "seed_bootstrap"),
    # The path is emptied first, so this call cannot reach the mount.
    ("_viewer_context", "_resolve_viewer_context"),
    # The end of a reflection, straight after its own writes to the mount.
    # In a thread a pause could land while it ran and save its records twice
    # (see the comment where run_reflection calls it). Issue #149.
    ("run_reflection", "finalise_changes"),
    ("_salvage_reflection_edits", "finalise_changes"),
    ("_pause_reflection", "finalise_changes"),
}


def _direct_calls(coroutine: ast.AsyncFunctionDef):
    """Calls made by the coroutine itself, not by a function defined in it."""
    stack: list[ast.AST] = list(coroutine.body)
    while stack:
        node = stack.pop()
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef | ast.Lambda):
            continue
        if isinstance(node, ast.Call):
            func = node.func
            name = (
                func.attr
                if isinstance(func, ast.Attribute)
                else getattr(func, "id", "")
            )
            yield name, node.lineno
        stack.extend(ast.iter_child_nodes(node))


def test_no_coroutine_calls_a_mount_function_on_the_event_loop():
    found = []
    for path in sorted(APP.glob("*.py")):
        for node in ast.walk(ast.parse(path.read_text())):
            if not isinstance(node, ast.AsyncFunctionDef):
                continue
            for name, line in _direct_calls(node):
                if name in MOUNT_CALLS and (node.name, name) not in ON_THE_LOOP:
                    found.append(f"{path.name}:{line} {node.name} calls {name}()")
    assert not found, (
        "these wait on the mount with the event loop stopped; "
        "use asyncio.to_thread:\n" + "\n".join(found)
    )


def test_every_exception_still_names_a_real_call():
    """An entry left behind after its call moved would excuse the next one."""
    real = set()
    for path in APP.glob("*.py"):
        for node in ast.walk(ast.parse(path.read_text())):
            if isinstance(node, ast.AsyncFunctionDef):
                real |= {(node.name, name) for name, _ in _direct_calls(node)}
    assert real >= ON_THE_LOOP, ON_THE_LOOP - real


@pytest.fixture
def silent_mount(monkeypatch):
    """A mount whose every probe waits until the test lets go."""
    release = threading.Event()
    calls = []

    def is_mounted() -> bool:
        calls.append(threading.current_thread())
        release.wait(10)
        return True

    monkeypatch.setattr(kb, "is_mounted", is_mounted)
    monkeypatch.setattr(kb, "probe_control_surface", lambda: {kb.MOUNT_PROBE: True})
    monkeypatch.setattr(kb, "exposed_tables", list)
    yield calls, release
    release.set()


def test_a_silent_mount_is_reported_not_waited_for(silent_mount):
    calls, release = silent_mount

    async def go():
        started = time.monotonic()
        health = await kb.mount_health(wait=0.2)
        took = time.monotonic() - started
        release.set()  # or asyncio.run waits for the probe's thread
        return health, took

    health, took = asyncio.run(go())
    assert health.mounted is False
    assert health.control_surface[kb.MOUNT_PROBE] is False
    assert took < 2
    assert calls[0] is not threading.main_thread()


def test_a_mount_that_stays_silent_costs_one_thread(silent_mount):
    calls, release = silent_mount

    async def go():
        first = await kb.mount_health(wait=0.1)
        second = await kb.mount_health(wait=0.1)
        asked = len(calls)
        # Once the mount answers, the probe in flight says so to whoever is
        # waiting, and the request after that asks afresh.
        waiting = asyncio.create_task(kb.mount_health(wait=5))
        await asyncio.sleep(0.05)
        release.set()
        return first, second, asked, await waiting, await kb.mount_health(wait=5)

    first, second, asked, third, fourth = asyncio.run(go())
    assert (first.mounted, second.mounted) == (False, False)
    assert asked == 1
    assert (third.mounted, fourth.mounted) == (True, True)
    assert len(calls) == 2


def test_two_requests_at_once_both_hear_that_a_live_mount_is_live(silent_mount):
    calls, release = silent_mount

    async def go():
        both = asyncio.gather(kb.mount_health(wait=5), kb.mount_health(wait=5))
        await asyncio.sleep(0.05)
        release.set()
        return await both

    assert [h.mounted for h in asyncio.run(go())] == [True, True]
    assert len(calls) == 1


def test_a_request_that_gives_up_does_not_cancel_the_probe_for_others(silent_mount):
    """Only a probe its thread has not started yet can be cancelled."""
    _, release = silent_mount
    busy = threading.Event()

    async def go():
        kb._mount_probe_thread.submit(busy.wait, 10)
        patient = asyncio.create_task(kb.mount_health(wait=5))
        hasty = await kb.mount_health(wait=0.05)
        busy.set()
        release.set()
        return hasty, await patient

    hasty, patient = asyncio.run(go())
    assert (hasty.mounted, patient.mounted) == (False, True)


def test_a_full_thread_pool_neither_blocks_nor_wedges_the_probe(monkeypatch):
    """Requests waiting on the mount fill the shared pool; the probe is not in it."""
    monkeypatch.setattr(kb, "is_mounted", lambda: True)
    monkeypatch.setattr(kb, "probe_control_surface", lambda: {kb.MOUNT_PROBE: True})
    monkeypatch.setattr(kb, "exposed_tables", list)
    release = threading.Event()

    async def go():
        loop = asyncio.get_running_loop()
        loop.set_default_executor(ThreadPoolExecutor(1))
        stuck = asyncio.create_task(asyncio.to_thread(release.wait, 10))
        await asyncio.sleep(0.05)
        during = await kb.mount_health(wait=1)
        release.set()
        await stuck
        return during, await kb.mount_health(wait=1)

    during, after = asyncio.run(go())
    assert (during.mounted, after.mounted) == (True, True)


def test_healthz_answers_503_while_the_mount_is_silent(silent_mount, monkeypatch):
    from app import main  # noqa: PLC0415 - heavy, and only this test needs it

    _, release = silent_mount
    monkeypatch.setattr(kb, "MOUNT_PROBE_SECONDS", 0.2)

    async def go():
        response = await asyncio.wait_for(main.healthz(), 3)
        release.set()
        return response

    response = asyncio.run(go())
    body = json.loads(bytes(response.body))
    assert response.status_code == 503
    assert body["kb_mounted"] is False
    assert "busy" in body


def test_two_ticks_at_once_both_land(tmp_path, monkeypatch):
    """On the loop nothing ran between the read and the write; in threads it can."""
    page = tmp_path / "list.md"
    page.write_text("- [ ] a\n- [ ] b\n")
    monkeypatch.setattr(kb, "resolve_kb_path", lambda _rel: page)
    real = Path.read_text

    def slow(self, *args, **kwargs):
        text = real(self, *args, **kwargs)
        time.sleep(0.05)
        return text

    monkeypatch.setattr(Path, "read_text", slow)

    async def go():
        await asyncio.gather(
            *(
                asyncio.to_thread(kb.toggle_checkbox, "list.md", i, checked=True)
                for i in (0, 1)
            )
        )

    asyncio.run(go())
    assert real(page) == "- [x] a\n- [x] b\n"


def test_a_tick_and_the_redo_of_a_failed_edit_both_land(tmp_path, monkeypatch):
    page = tmp_path / "list.md"
    page.write_text("- [ ] a\nold\n")
    monkeypatch.setattr(kb, "resolve_kb_path", lambda _rel: page)
    monkeypatch.setattr(kb, "_resolve_absolute_kb_path", lambda _path: page)
    real = Path.read_text

    def slow(self, *args, **kwargs):
        text = real(self, *args, **kwargs)
        time.sleep(0.05)
        return text

    monkeypatch.setattr(Path, "read_text", slow)

    async def go():
        await asyncio.gather(
            asyncio.to_thread(kb.toggle_checkbox, "list.md", 0, checked=True),
            asyncio.to_thread(kb.apply_kb_edit_safely, str(page), "old", "new"),
        )

    asyncio.run(go())
    assert real(page) == "- [x] a\nnew\n"


def test_a_message_does_not_wait_for_the_open_page(monkeypatch):
    from app import main  # noqa: PLC0415 - heavy, and few tests here need it

    release = threading.Event()
    monkeypatch.setattr(main, "VIEWER_CONTEXT_SECONDS", 0.1)
    monkeypatch.setattr(kb, "resolve_kb_path", lambda _rel: release.wait(10) and None)

    async def go():
        started = time.monotonic()
        context = await main._viewer_context({"path": "a.md", "selection": "some text"})
        took = time.monotonic() - started
        release.set()
        return context, took

    context, took = asyncio.run(go())
    assert context == {"selection": "some text"}
    assert took < 2


def test_two_writes_sent_together_are_judged_one_after_the_other(monkeypatch, tmp_path):
    """A reflection may change one skill, and each check now yields the loop."""
    from app import evolve  # noqa: PLC0415
    from app.turns import Turn  # noqa: PLC0415

    monkeypatch.setattr(kb, "workspace_root", lambda: tmp_path)
    for name in ("one", "two"):
        (tmp_path / "skills" / name).mkdir(parents=True)
    turn = Turn(id="t", user_email="dev@localhost")
    turn.wide_remit = True
    guard = evolve.write_guard_for(turn)

    def write(name):
        content = f"---\nname: {name}\ndescription: Does {name}.\n---\n\nDo it.\n"
        path = str(tmp_path / "skills" / name / "SKILL.md")
        call = {
            "tool_name": "Write",
            "tool_input": {"file_path": path, "content": content},
        }
        return guard(call, None, None)

    async def go():
        return await asyncio.gather(write("one"), write("two"))

    first, second = asyncio.run(go())
    assert first == {}
    assert "One skill per reflection" in json.dumps(second)
