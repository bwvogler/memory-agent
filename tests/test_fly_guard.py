"""The read-only guard in `scripts/fly.sh` and `scripts/pi.sh`.

Each script reaches a bead graph on one unreplicated volume with no savepoint
covering it - Fly's, or the Raspberry Pi's - so `--write` is the whole of the
protection: past the flag there is no confirmation and no undo. The guard works
by matching the bd verb against a list, which makes it exactly as good as that
list is complete - and a verb nobody added is not a weaker guard, it is no
guard, silently.

`bd sql` is the case that motivated these tests. It reads like a query and takes
arbitrary SQL, so `fly.sh bd sql 'DELETE FROM issues'` looked read-only and went
straight through.

Nothing here touches the network. `check_read_only` runs *before* `wake` by
design - the script's own comment says a refusal should cost nothing - and the
stubs below prove it rather than trust it.

Every test runs once per host. The guard itself is one file both scripts source
(`scripts/lib/ledger-guard.sh`), which is what keeps them from drifting - but
"both source it" is a claim about today's code, and what has to stay true is
that neither transport is reachable past a refusal. `scripts/prod.sh` picks
between the two from `deploy/target`, and is covered at the bottom.
"""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
SCRIPTS = REPO / "scripts"

# script, the command it reaches the machine with, and the variable that skips
# slug discovery.
HOSTS = {
    "fly": ("fly.sh", "flyctl", "FLY_USER_SLUG"),
    "pi": ("pi.sh", "ssh", "PI_USER_SLUG"),
}

# Verbs that change the deployed graph and must be refused without --write.
MUTATING = ["create", "close", "update", "sql", "admin", "migrate", "dolt"]

# Verbs that only read, and must stay usable without ceremony.
READING = ["ready", "list", "show", "export"]


@pytest.fixture(params=sorted(HOSTS))
def host(request):
    return request.param


@pytest.fixture
def env(tmp_path, host):
    """A PATH where flyctl, ssh and curl are stubs that record being called.

    The recording is the point. "The guard refused" and "the guard refused
    before reaching the network" are different claims, and only the second one
    means a typo against production costs nothing.
    """
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    log = tmp_path / "calls.log"

    for name in ("flyctl", "ssh", "curl"):
        stub = bin_dir / name
        stub.write_text(f'#!/bin/sh\necho "{name} $*" >> "{log}"\nexit 0\n')
        stub.chmod(0o755)

    script, transport, slug_var = HOSTS[host]
    return {
        **os.environ,
        "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
        # Skip slug discovery, which would otherwise ask the stub where the
        # ledgers are and correctly conclude there are none.
        slug_var: "someone_example",
        "_CALL_LOG": str(log),
        "_SCRIPT": str(SCRIPTS / script),
        "_TRANSPORT": transport,
    }


def run(env, *args):
    return subprocess.run(
        [env["_SCRIPT"], *args],
        capture_output=True,
        text=True,
        env=env,
        cwd=REPO,
        timeout=60,
        # A refusal is the expected outcome of half these tests, so the exit
        # status is the assertion rather than an error.
        check=False,
    )


def calls(env) -> str:
    log = Path(env["_CALL_LOG"])
    return log.read_text() if log.exists() else ""


@pytest.mark.parametrize("verb", MUTATING)
def test_a_mutating_verb_is_refused_without_write(env, verb):
    result = run(env, "bd", verb, "whatever")

    assert result.returncode != 0, f"`bd {verb}` was allowed through: {result.stdout}"
    assert "--write" in result.stderr, result.stderr
    # Naming the verb matters: the message is the only thing telling the reader
    # which of several arguments tripped it.
    assert verb in result.stderr, result.stderr


@pytest.mark.parametrize("verb", MUTATING)
def test_the_refusal_never_reaches_the_network(env, verb):
    """A refused command must not wake a suspended machine, or even try."""
    run(env, "bd", verb, "whatever")

    assert calls(env) == "", f"`bd {verb}` was refused, but only after: {calls(env)}"


@pytest.mark.parametrize("verb", MUTATING)
def test_write_lets_a_mutating_verb_through(env, verb):
    """The flag is an override, not a second refusal."""
    result = run(env, "--write", "bd", verb, "whatever")

    assert result.returncode == 0, result.stderr
    assert env["_TRANSPORT"] in calls(env)


@pytest.mark.parametrize("verb", READING)
def test_a_reading_verb_needs_no_flag(env, verb):
    """The guard has to stay cheap to live with, or it gets worked around."""
    result = run(env, "bd", verb)

    assert result.returncode == 0, result.stderr
    assert env["_TRANSPORT"] in calls(env)


def test_sql_is_guarded_even_though_it_reads_like_a_query(env):
    """The specific hole these tests were written for.

    `bd sql` was absent from the list, so a DELETE against the deployed ledger
    needed no --write and got no confirmation.
    """
    result = run(env, "bd", "sql", "DELETE FROM issues")

    assert result.returncode != 0
    assert calls(env) == ""


@pytest.mark.parametrize(
    "args",
    [
        ("--json", "close", "kb-1"),
        ("-q", "update", "kb-1", "--status", "closed"),
        ("--db", "/work/x/.beads", "sql", "DELETE FROM issues"),
    ],
    ids=["long-flag", "short-flag", "flag-with-a-value"],
)
def test_a_flag_ahead_of_the_verb_does_not_hide_it(env, args):
    """bd takes global flags before its verb, and the guard read only word one.

    `bd --json close kb-1` was therefore checked as the verb `--json`, matched
    nothing in the list, and closed a bead on the deployed ledger with no
    --write. Found by review, on both hosts, and older than the second host.
    """
    result = run(env, "bd", *args)

    assert result.returncode != 0, f"`bd {' '.join(args)}` was allowed through"
    assert "--write" in result.stderr, result.stderr
    assert calls(env) == ""


def test_a_flag_ahead_of_a_reading_verb_still_needs_no_write(env):
    result = run(env, "bd", "--json", "ready")

    assert result.returncode == 0, result.stderr
    assert env["_TRANSPORT"] in calls(env)


def test_a_mutating_word_after_a_plain_verb_is_only_an_argument(env):
    """`bd show close` reads; only a leading flag makes every word suspect."""
    result = run(env, "bd", "show", "close")

    assert result.returncode == 0, result.stderr


def test_pi_slug_lookup_leaves_stdin_for_the_command(tmp_path):
    """`pi.sh --write bd import - < file` must deliver the file to bd.

    Slug discovery is a first ssh call, and ssh drains stdin unless told not
    to, so the lookup ate the input and the import ran on nothing.
    """
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    seen = tmp_path / "stdin"
    count = tmp_path / "count"
    stub = bin_dir / "ssh"
    stub.write_text(
        "#!/bin/sh\n"
        f'n=$(cat "{count}" 2>/dev/null || echo 0); n=$((n+1)); echo $n > "{count}"\n'
        f'cat > "{seen}.$n"\n'
        '[ "$n" = 1 ] && echo someone_example\n'
        "exit 0\n"
    )
    stub.chmod(0o755)
    env = {k: v for k, v in os.environ.items() if k != "PI_USER_SLUG"}
    env["PATH"] = f"{bin_dir}{os.pathsep}{env['PATH']}"

    result = subprocess.run(
        [str(SCRIPTS / "pi.sh"), "--write", "bd", "import", "-"],
        input="the ledger\n",
        capture_output=True,
        text=True,
        env=env,
        cwd=REPO,
        timeout=60,
        check=False,
    )

    assert result.returncode == 0, result.stderr
    assert Path(f"{seen}.1").read_text() == ""
    assert Path(f"{seen}.2").read_text() == "the ledger\n"


def test_the_refusal_names_the_script_that_was_run(env, host):
    """The message is a command to copy, so it has to be the right command."""
    result = run(env, "bd", "close", "kb-1")

    assert f"scripts/{HOSTS[host][0]} --write bd close" in result.stderr


def test_pi_sends_nothing_a_remote_shell_could_reinterpret(tmp_path):
    """ssh runs a shell on the far side; fly's transport does not.

    So a bead title with a quote, a `$(...)` or a semicolon in it must not
    reach that shell as text. The program travels as a list of byte values,
    and this asserts that is all the remote command line contains.
    """
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    log = tmp_path / "calls.log"
    stub = bin_dir / "ssh"
    stub.write_text(f'#!/bin/sh\nprintf "%s\\n" "$@" >> "{log}"\nexit 0\n')
    stub.chmod(0o755)
    env = {
        **os.environ,
        "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
        "PI_USER_SLUG": "someone_example",
        "PI_HOST": "the-pi",
    }

    hostile = "it's $(rm -rf /); `id`"
    result = subprocess.run(
        [str(SCRIPTS / "pi.sh"), "--write", "bd", "create", hostile],
        capture_output=True,
        text=True,
        env=env,
        cwd=REPO,
        timeout=60,
        check=False,
    )

    assert result.returncode == 0, result.stderr
    host_arg, remote = log.read_text().splitlines()
    assert host_arg == "the-pi"
    prefix = "docker exec -i memory-agent python3 -c 'exec(bytes(["
    suffix = "]).decode())'"
    assert remote.startswith(prefix), remote
    assert remote.endswith(suffix), remote
    encoded = remote[len(prefix) : -len(suffix)]
    assert set(encoded) <= set("0123456789,"), encoded
    # And it round-trips: what arrives is the argv that was typed.
    program = bytes(int(b) for b in encoded.split(",")).decode()
    assert repr(hostile) in program


# --- scripts/prod.sh ---------------------------------------------------------


def _prod(tmp_path, target: str | None, **extra):
    """Run a copy of prod.sh beside stub fly.sh/pi.sh and a deploy/target."""
    scripts = tmp_path / "scripts"
    scripts.mkdir()
    (scripts / "prod.sh").write_text((SCRIPTS / "prod.sh").read_text())
    (scripts / "prod.sh").chmod(0o755)
    for name in ("fly.sh", "pi.sh"):
        stub = scripts / name
        stub.write_text(f'#!/bin/sh\necho "{name} $*"\n')
        stub.chmod(0o755)
    (tmp_path / "deploy").mkdir()
    if target is not None:
        (tmp_path / "deploy" / "target").write_text(target)
    return subprocess.run(
        [str(scripts / "prod.sh"), "--write", "bd", "note", "kb-1", "two words"],
        capture_output=True,
        text=True,
        env={**os.environ, **extra},
        timeout=60,
        check=False,
    )


@pytest.mark.parametrize(("target", "script"), [("fly\n", "fly.sh"), ("pi\n", "pi.sh")])
def test_prod_hands_everything_to_the_host_the_target_names(tmp_path, target, script):
    result = _prod(tmp_path, target)

    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == f"{script} --write bd note kb-1 two words"


def test_prod_can_be_pointed_at_the_other_host_for_one_call(tmp_path):
    """How you look at the host you just moved away from."""
    result = _prod(tmp_path, "pi\n", PROD_TARGET="fly")

    assert result.stdout.startswith("fly.sh ")


@pytest.mark.parametrize("target", ["", "both\n", "Fly\n"])
def test_prod_refuses_a_target_it_does_not_know(tmp_path, target):
    """Guessing a host here means reading or writing the wrong ledger."""
    result = _prod(tmp_path, target)

    assert result.returncode != 0
    assert result.stdout == ""
    assert "expected fly or pi" in result.stderr


def test_the_committed_target_is_one_prod_understands():
    assert (REPO / "deploy" / "target").read_text().strip() in HOSTS
