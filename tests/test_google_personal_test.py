"""scripts/google-personal-test.py: the laptop test of Google's personal mode.

Google is replaced at `post`, so what is checked here is this script's half:
the browser round trip, where the sign-in is kept, what never gets printed,
and that a refusal is reported as one. The wire shapes come from Google's
docs and an unauthenticated probe, not from a signed-in call.
"""

from __future__ import annotations

import contextlib
import importlib.util
import json
import stat
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parent.parent
_spec = importlib.util.spec_from_file_location(
    "google_personal_test", ROOT / "scripts" / "google-personal-test.py"
)
assert _spec is not None
assert _spec.loader is not None
gp = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(gp)

SECRETS = ("the-secret", "the-refresh", "the-access", "the-code", "private title")


# The shape in Google's elicitation guide.
QUESTION = {
    "resultType": "input_required",
    "inputRequests": {
        "approval_choice": {
            "method": "elicitation/create",
            "params": {
                "mode": "form",
                "message": "**Wiki calendar test**\x1b[2J",
                "requestedSchema": {
                    "properties": {
                        "approval_choice": {
                            "title": "Allow calendar-test to use this tool?",
                            "enum": ["ALLOW_ONCE", "ALLOW_TOOL_ALWAYS", "DENY_ONCE"],
                        }
                    }
                },
            },
        }
    },
    "requestState": "opaque",
}


def _ok(data: dict[str, Any]) -> tuple[int, str]:
    return 200, json.dumps({"result": {"structuredContent": data}})


class Google:
    """Answers the token endpoint and both MCP servers."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, str, dict[str, Any]]] = []
        self.token_reply: tuple[int, dict[str, Any]] = (
            200,
            {"access_token": "the-access", "refresh_token": "the-refresh"},
        )
        self.create: dict[str, tuple[int, str]] = {}

        self.needs_approval = False

    def post(self, url: str, body: bytes, headers: dict[str, str]) -> tuple[int, str]:
        if url == gp.TOKEN_URL:
            status, data = self.token_reply
            return status, json.dumps(data)
        assert headers["Authorization"] == "Bearer the-access"
        server, params = url.rsplit("/", 1)[1], json.loads(body)["params"]
        self.calls.append((server, params["name"], params))
        if params["name"] == "list_calendars":
            return _ok({"calendars": [{"id": "b@x", "summary": "B"}, {"id": "a@x"}]})
        if params["name"] == "list_events":
            return _ok({"events": [{"id": "e", "summary": "private title"}]})
        if params["name"] == "create_event" and server in self.create:
            return self.create[server]
        if self.needs_approval and server == "v1" and "inputResponses" not in params:
            return 200, json.dumps({"result": QUESTION})
        return _ok({"id": "event-1"})


@pytest.fixture
def google(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Google:
    fake = Google()
    monkeypatch.setattr(gp, "post", fake.post)
    monkeypatch.setattr(gp, "STATE_FILE", tmp_path / "state" / "signin.json")
    return fake


def _signed_in(days_ago: float = 0) -> None:
    gp.save_state(
        {
            "client": {"id": "cid", "secret": "the-secret"},
            "refresh_token": "the-refresh",
            "signed_in_at": time.time() - days_ago * gp.DAY,
        }
    )


def _client_file(tmp_path: Path, kind: str = "installed") -> Path:
    path = tmp_path / "client.json"
    path.write_text(
        json.dumps({kind: {"client_id": "cid", "client_secret": "the-secret"}})
    )
    return path


def test_signin_round_trip(
    google: Google,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    asked: dict[str, str] = {}

    def browser(url: str) -> None:
        asked.update(urllib.parse.parse_qsl(urllib.parse.urlsplit(url).query))

        def visit() -> None:
            # A request without our state must not end the wait.
            for state, code in (("wrong", "evil"), (asked["state"], "the-code")):
                query = urllib.parse.urlencode({"state": state, "code": code})
                target = f"{asked['redirect_uri']}/?{query}"
                with contextlib.suppress(urllib.error.HTTPError):
                    urllib.request.urlopen(target).close()  # noqa: S310 - loopback

        threading.Thread(target=visit, daemon=True).start()

    monkeypatch.setattr(gp.webbrowser, "open", browser)
    assert gp.main(["signin", str(_client_file(tmp_path))]) == 0
    assert asked["access_type"] == "offline"
    assert gp.load_state()["refresh_token"] in SECRETS
    assert stat.S_IMODE(gp.STATE_FILE.stat().st_mode) == 0o600
    out = capsys.readouterr().out
    assert "PASS  1" in out
    assert not [s for s in SECRETS if s in out]


def test_signin_will_not_quietly_restart_the_clock(
    google: Google, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _signed_in()
    assert gp.main(["signin", str(_client_file(tmp_path))]) == 1
    assert "--again" in capsys.readouterr().err


def test_a_web_client_file_is_refused(google: Google, tmp_path: Path) -> None:
    with pytest.raises(gp.TestError, match="Desktop"):
        gp.load_client(_client_file(tmp_path, "web"))


@pytest.mark.parametrize(("days", "verdict"), [(1, "WAIT  4"), (8, "PASS  4")])
def test_check_reads_every_calendar_on_both_servers(
    google: Google, capsys: pytest.CaptureFixture[str], days: int, verdict: str
) -> None:
    _signed_in(days)
    assert gp.main(["check"]) == 0
    out = capsys.readouterr().out
    assert verdict in out
    assert out.count("1 events in the next 7 days") == 4
    assert {tool for _, tool, _ in google.calls} == {"list_calendars", "list_events"}
    assert not [s for s in SECRETS if s in out]


def test_an_expired_signin_is_a_fail(
    google: Google, capsys: pytest.CaptureFixture[str]
) -> None:
    _signed_in(8)
    google.token_reply = (400, {"error": "invalid_grant"})
    assert gp.main(["check"]) == 1
    assert "FAIL  4" in capsys.readouterr().err


def test_an_outage_is_not_reported_as_expiry(
    google: Google, capsys: pytest.CaptureFixture[str]
) -> None:
    _signed_in(8)
    google.token_reply = (503, {})
    assert gp.main(["check"]) == 1
    assert "FAIL  4" not in capsys.readouterr().err


def test_write_changes_nothing_without_a_yes(
    google: Google, monkeypatch: pytest.MonkeyPatch
) -> None:
    _signed_in()
    monkeypatch.setattr("builtins.input", lambda _: "")
    assert gp.main(["write", "1"]) == 1
    assert {tool for _, tool, _ in google.calls} == {"list_calendars"}


def test_write_reports_an_approval_request_as_its_own_answer(
    google: Google,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _signed_in()
    monkeypatch.setattr("builtins.input", lambda _: "yes")
    google.create = {
        "v1": (200, json.dumps({"result": {"resultType": "input_required"}})),
        "v1self": (200, json.dumps({"error": {"code": -32021, "message": "x"}})),
    }
    assert gp.main(["write", "2"]) == 1
    assert capsys.readouterr().out.count("ASK   3") == 2
    created = [p for _, tool, p in google.calls if tool == "create_event"]
    # Number 2 of the *sorted* list, the same one `check` showed.
    assert {p["arguments"]["calendarId"] for p in created} == {"b@x"}
    key = "io.modelcontextprotocol/clientCapabilities"
    assert [bool(p["_meta"][key]) for p in created] == [True, False]


def test_write_creates_then_renames(
    google: Google, monkeypatch: pytest.MonkeyPatch
) -> None:
    _signed_in()
    monkeypatch.setattr("builtins.input", lambda _: "yes")
    assert gp.main(["write", "1"]) == 0
    updates = [p for _, tool, p in google.calls if tool == "update_event"]
    assert [p["arguments"]["eventId"] for p in updates] == ["event-1", "event-1"]


def test_an_event_stream_reply_is_read() -> None:
    text = 'event: message\ndata: {"result":{"content":[{"text":"{\\"a\\":1}"}]}}\n\n'
    assert gp.parse_reply(200, text) == {"a": 1}


def test_google_naming_a_seven_day_expiry_is_said_on_day_zero() -> None:
    assert "7.0 days" in gp.lifetime_note({"refresh_token_expires_in": 604800})


def test_an_approval_is_sent_back_with_the_same_call(
    google: Google,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _signed_in()
    google.needs_approval = True
    monkeypatch.setattr("builtins.input", lambda _: "yes")
    assert gp.main(["write", "1"]) == 0
    first, second = [
        p for srv, tool, p in google.calls if (srv, tool) == ("v1", "create_event")
    ]
    assert second["arguments"] == first["arguments"]
    assert second["requestState"] == "opaque"
    # Once, never a standing permission, whatever else Google offers.
    assert second["inputResponses"] == {
        "approval_choice": {
            "action": "accept",
            "content": {"approval_choice": "ALLOW_ONCE"},
        }
    }
    out = capsys.readouterr().out
    assert "with 2 approval(s)" in out
    assert "\x1b" not in out


def test_saying_no_sends_no_approval(
    google: Google,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _signed_in()
    google.needs_approval = True
    answers = iter(["yes", "no"])
    monkeypatch.setattr("builtins.input", lambda _: next(answers))
    assert gp.main(["write", "1"]) == 1
    assert "STOP  3" in capsys.readouterr().out
    assert not [p for _, _, p in google.calls if "inputResponses" in p]


def test_a_question_that_never_ends_is_given_up_on(google: Google) -> None:
    google.create = {"v1": (200, json.dumps({"result": QUESTION}))}
    with pytest.raises(gp.NeedsApprovalError, match="still asking"):
        gp.call("v1", "the-access", "create_event", {}, lambda _: {"requestState": "x"})
    assert len(google.calls) == gp.MAX_QUESTIONS
