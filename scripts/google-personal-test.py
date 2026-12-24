#!/usr/bin/env python3
"""Test Google's personal-mode OAuth client against its Calendar MCP server.

A throwaway experiment, not part of the app: it runs on a laptop, touches
neither the wiki nor Fly, and answers the four questions that decide whether
the weekly Google sign-in can go away (docs/decisions/0015, last amendment):

  1. Can the household account sign in without "This app is blocked"?
  2. Can Google's server read calendars *shared with* that account?
  3. Can it create and change an event on one?
  4. Does the sign-in still work after seven days?

  scripts/google-personal-test.py signin ~/Downloads/client_secret_XXXX.json
  scripts/google-personal-test.py check       # 2, and 4 when run on day 8
  scripts/google-personal-test.py write 2     # 3, on calendar 2 from `check`
  scripts/google-personal-test.py forget      # delete the saved sign-in

`check` only reads. `write` asks first, then creates one event per server and
renames it; you delete them by hand. Where Google wants a person's approval
for that, it shows Google's question and sends your answer, allowing that one
change and never a standing "always allow". Output names your calendars and
counts events, and never prints a token, the client secret or the contents of
an event other than the test one.

The sign-in is saved outside the repo, readable only by you, in
~/.config/memory-agent-google-test/. Stdlib only, so it needs no .venv.
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import http.server
import json
import os
import secrets
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import webbrowser
from collections.abc import Callable
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
TOKEN_URL = "https://oauth2.googleapis.com/token"  # noqa: S105 - an endpoint
SCOPE_PREFIX = "https://www.googleapis.com/auth/"
SCOPES = (
    "calendar.calendarlist.readonly",
    "calendar.events.freebusy",
    "calendar.events.readonly",
    "calendar.events",
)
MCP_BASE = "https://calendarmcp.googleapis.com/mcp/"
# The main server can answer "ask the person first"; the fallback is for apps
# that cannot show that question. Only the first is told we can.
SERVERS = {"v1": "main", "v1self": "fallback"}
PROTOCOL = "2026-07-28"
NEEDS_APPROVAL_CODE = -32021
# Google's own sample client gives up after this many questions for one call.
MAX_QUESTIONS = 3

STATE_FILE = Path.home() / ".config" / "memory-agent-google-test" / "signin.json"
SIGNIN_TIMEOUT = 300
DAY = 86400


class TestError(Exception):
    """A step failed, with a message meant for the person running this."""

    __test__ = False  # not a pytest class, despite the name


class NeedsApprovalError(TestError):
    """Google will not do this until a person approves it.

    `result` is Google's question, when it sent one that can be answered.
    """

    def __init__(self, message: str, result: dict[str, Any] | None = None) -> None:
        super().__init__(message)
        self.result = result


class DeniedError(TestError):
    """The person running this said no."""


# --- HTTP -------------------------------------------------------------------


def post(url: str, body: bytes, headers: dict[str, str]) -> tuple[int, str]:
    """POST and return (status, text), for error statuses too."""
    req = urllib.request.Request(url, data=body, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            return resp.status, resp.read().decode()
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode(errors="replace")
    except OSError as e:
        msg = f"could not reach {urllib.parse.urlsplit(url).netloc}: {e}"
        raise TestError(msg) from e


def token_request(fields: dict[str, str]) -> dict[str, Any]:
    status, text = post(
        TOKEN_URL,
        urllib.parse.urlencode(fields).encode(),
        {"Content-Type": "application/x-www-form-urlencoded"},
    )
    try:
        data = json.loads(text)
    except ValueError:
        data = {}
    if status != 200 or "access_token" not in data:
        code = data.get("error", f"HTTP {status}")
        detail = data.get("error_description", "")
        msg = f"Google refused the token request: {code} {detail}".strip()
        raise TestError(msg)
    return data


# --- Sign-in ----------------------------------------------------------------


def load_client(path: Path) -> dict[str, str]:
    try:
        raw = json.loads(path.read_text())
    except (OSError, ValueError) as e:
        msg = f"cannot read {path} as a client JSON file: {e}"
        raise TestError(msg) from e
    client = raw.get("installed") if isinstance(raw, dict) else None
    if not client or not client.get("client_id") or not client.get("client_secret"):
        msg = "that is not a Desktop client file; choose Desktop app in Google's setup"
        raise TestError(msg)
    return {"id": client["client_id"], "secret": client["client_secret"]}


def wait_for_code(server: http.server.HTTPServer, state: str) -> str:
    """Serve the loopback redirect until Google sends the browser back."""
    got: dict[str, str] = {}

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            query = dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(self.path).query))
            # Anything without our state is a favicon request or a stranger.
            ours = secrets.compare_digest(
                query.get("state", "").encode(), state.encode()
            )
            if ours:
                got.update(query)
            self.send_response(200 if ours else 404)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.end_headers()
            self.wfile.write(b"Done. Go back to the terminal." if ours else b"")

        def log_message(self, *_args: object) -> None:
            """Stay quiet: the default logs the URL, which holds the code."""

    server.RequestHandlerClass = Handler
    server.timeout = 1
    deadline = time.monotonic() + SIGNIN_TIMEOUT
    while not got:
        if time.monotonic() > deadline:
            msg = "no answer from the browser. If Google showed a block, that is a FAIL"
            raise TestError(msg)
        server.handle_request()
    if "code" not in got:
        msg = f"Google returned an error instead of a sign-in: {got.get('error', '?')}"
        raise TestError(msg)
    return got["code"]


def save_state(state: dict[str, Any]) -> None:
    STATE_FILE.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    STATE_FILE.unlink(missing_ok=True)
    fd = os.open(STATE_FILE, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump(state, f)


def load_state() -> dict[str, Any]:
    try:
        return json.loads(STATE_FILE.read_text())
    except FileNotFoundError as e:
        msg = "not signed in yet; run `signin` first"
        raise TestError(msg) from e


def lifetime_note(token: dict[str, Any]) -> str:
    """What Google itself says about how long the sign-in lasts, if anything."""
    seconds = token.get("refresh_token_expires_in")
    if seconds:
        return (
            f"Google says this sign-in expires in {int(seconds) / DAY:.1f} days. "
            "If that is about 7, question 4 is already a FAIL."
        )
    return "Google gave no expiry date for this sign-in. Day 8 is the real test."


def signin(client_file: Path, *, again: bool) -> None:
    if STATE_FILE.exists() and not again:
        msg = (
            "already signed in. Signing in again restarts the 8-day clock; "
            "add --again if you mean to"
        )
        raise TestError(msg)
    client = load_client(client_file)
    state, verifier = secrets.token_urlsafe(32), secrets.token_urlsafe(64)
    digest = hashlib.sha256(verifier.encode()).digest()
    with http.server.HTTPServer(
        ("127.0.0.1", 0), http.server.BaseHTTPRequestHandler
    ) as server:
        redirect = f"http://127.0.0.1:{server.server_port}"
        url = f"{AUTH_URL}?" + urllib.parse.urlencode(
            {
                "client_id": client["id"],
                "redirect_uri": redirect,
                "response_type": "code",
                "scope": " ".join(SCOPE_PREFIX + s for s in SCOPES),
                "access_type": "offline",
                "prompt": "consent",
                "state": state,
                "code_challenge": base64.urlsafe_b64encode(digest)
                .rstrip(b"=")
                .decode(),
                "code_challenge_method": "S256",
            }
        )
        print("Opening your browser. Choose the HOUSEHOLD account.")
        print(f"If nothing opens, visit:\n\n{url}\n")
        webbrowser.open(url)
        code = wait_for_code(server, state)
    token = token_request(
        {
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": redirect,
            "client_id": client["id"],
            "client_secret": client["secret"],
            "code_verifier": verifier,
        }
    )
    if "refresh_token" not in token:
        msg = "Google gave no refresh token, so this sign-in would last an hour. FAIL"
        raise TestError(msg)
    save_state(
        {
            "client": client,
            "refresh_token": token["refresh_token"],
            "signed_in_at": time.time(),
        }
    )
    print("PASS  1. Signed in without being blocked.")
    granted = token.get("scope", "").split()
    missing = [s for s in SCOPES if SCOPE_PREFIX + s not in granted]
    if missing:
        print(f"NOTE  Not granted: {', '.join(missing)}. Some steps may fail.")
    print(f"NOTE  {lifetime_note(token)}")
    print("\nNext: scripts/google-personal-test.py check")


def access_token(state: dict[str, Any]) -> str:
    """Always a fresh one, so every run exercises the long-lived sign-in."""
    return token_request(
        {
            "grant_type": "refresh_token",
            "refresh_token": state["refresh_token"],
            "client_id": state["client"]["id"],
            "client_secret": state["client"]["secret"],
        }
    )["access_token"]


# --- Google's MCP server ----------------------------------------------------


def parse_reply(status: int, text: str) -> dict[str, Any]:
    """The tool's data, from a plain JSON or an event-stream reply."""
    if not text.lstrip().startswith("{"):
        lines = [ln[5:] for ln in text.splitlines() if ln.startswith("data:")]
        text = lines[-1] if lines else ""
    try:
        reply = json.loads(text)
    except ValueError as e:
        msg = f"HTTP {status}, and not a reply this script understands"
        raise TestError(msg) from e
    error = reply.get("error")
    if error:
        if isinstance(error, dict) and error.get("code") == NEEDS_APPROVAL_CODE:
            msg = "Google needs a person's approval, which this server cannot ask for"
            raise NeedsApprovalError(msg)
        detail = error.get("message") if isinstance(error, dict) else error
        msg = f"HTTP {status}: {detail}"
        raise TestError(msg)
    result = reply.get("result", {})
    if result.get("resultType") == "input_required":
        msg = "Google asked for a person's approval first"
        raise NeedsApprovalError(msg, result)
    content = "\n".join(c.get("text", "") for c in result.get("content", []))
    if result.get("isError"):
        msg = f"HTTP {status}: {content}"
        raise TestError(msg)
    if "structuredContent" in result:
        return result["structuredContent"]
    try:
        data = json.loads(content)
    except ValueError as e:
        msg = "the tool answered, but not with data this script understands"
        raise TestError(msg) from e
    if not isinstance(data, dict):
        msg = "the tool answered with something other than an object"
        raise TestError(msg)
    return data


def send(
    server: str,
    token: str,
    tool: str,
    arguments: dict[str, Any],
    answer: dict[str, Any],
) -> dict[str, Any]:
    capabilities = {"elicitation": {"form": {}}} if server == "v1" else {}
    meta = "io.modelcontextprotocol/"
    body = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "tools/call",
        "params": {
            "name": tool,
            "arguments": arguments,
            **answer,
            "_meta": {
                meta + "protocolVersion": PROTOCOL,
                meta + "clientInfo": {"name": "calendar-test", "version": "1"},
                meta + "clientCapabilities": capabilities,
            },
        },
    }
    status, text = post(
        MCP_BASE + server,
        json.dumps(body).encode(),
        {
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
            "MCP-Protocol-Version": PROTOCOL,
            "Mcp-Method": "tools/call",
            "Mcp-Name": tool,
        },
    )
    return parse_reply(status, text)


def call(
    server: str,
    token: str,
    tool: str,
    arguments: dict[str, Any],
    ask: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Call a tool. With `ask`, put Google's approval question to a person.

    The answer goes back as the same call, unchanged, plus Google's opaque
    `requestState`; it refuses an answer whose arguments differ.
    """
    answer: dict[str, Any] = {}
    for _ in range(MAX_QUESTIONS):
        try:
            return send(server, token, tool, arguments, answer)
        except NeedsApprovalError as e:
            if ask is None or e.result is None:
                raise
            answer = ask(e.result)
    msg = f"Google was still asking for approval after {MAX_QUESTIONS} tries"
    raise NeedsApprovalError(msg)


def printable(text: object) -> str:
    """Google's text without anything that could redraw the terminal."""
    return "".join(c for c in str(text) if c.isprintable() or c == "\n")


def ask_person(result: dict[str, Any]) -> dict[str, Any]:
    """Show Google's question; return the fields that answer it."""
    key = "approval_choice"
    request = result.get("inputRequests", {}).get(key, {}).get("params", {})
    field = request.get("requestedSchema", {}).get("properties", {}).get(key, {})
    choices = field.get("enum", [])
    if "ALLOW_ONCE" not in choices or "requestState" not in result:
        msg = "Google asked for approval in a form this script does not know"
        raise NeedsApprovalError(msg)
    print("\n--- Google asks ---")
    print(printable(request.get("message", "")))
    print(printable(field.get("title", "")))
    print(f"(Choices Google offers: {printable(', '.join(map(str, choices)))})")
    if input("Type yes to allow this once: ").strip().lower() != "yes":
        msg = "you did not approve it"
        raise DeniedError(msg)
    return {
        "requestState": result["requestState"],
        "inputResponses": {key: {"action": "accept", "content": {key: "ALLOW_ONCE"}}},
    }


def list_calendars(server: str, token: str) -> list[dict[str, Any]]:
    found: list[dict[str, Any]] = []
    arguments: dict[str, Any] = {"pageSize": 250}
    while True:
        page = call(server, token, "list_calendars", arguments)
        found += page.get("calendars", [])
        if not page.get("nextPageToken"):
            # Sorted, so a number from `check` means the same thing to `write`.
            return sorted(found, key=lambda c: c.get("id", ""))
        arguments["pageToken"] = page["nextPageToken"]


# --- Steps ------------------------------------------------------------------


def check_age(state: dict[str, Any]) -> str:
    """Refresh the sign-in and say what its age proves."""
    days = (time.time() - state["signed_in_at"]) / DAY
    try:
        token = access_token(state)
    except TestError as e:
        if "invalid_grant" in str(e):
            msg = f"FAIL  4. The sign-in stopped working by day {days:.1f}. ({e})"
            raise TestError(msg) from e
        raise
    if days > 7:
        print(f"PASS  4. The sign-in still works after {days:.1f} days.")
    else:
        due = datetime.fromtimestamp(state["signed_in_at"]) + timedelta(days=8)
        print(f"WAIT  4. Works at {days:.1f} days. Check again on {due:%A %d %B}.")
    return token


def check(state: dict[str, Any]) -> bool:
    token = check_age(state)
    ok = True
    for server, label in SERVERS.items():
        print(f"\nGoogle's {label} server:")
        try:
            calendars = list_calendars(server, token)
        except TestError as e:
            print(f"FAIL  2. Could not list calendars: {e}")
            ok = False
            continue
        if not calendars:
            print("FAIL  2. It listed no calendars.")
            ok = False
        for number, cal in enumerate(calendars, 1):
            name = cal.get("summary") or cal.get("id", "?")
            try:
                page = call(
                    server,
                    token,
                    "list_events",
                    {"calendarId": cal["id"], "pageSize": 250},
                )
                more = "+" if page.get("nextPageToken") else ""
                count = len(page.get("events", []))
                print(f"  {number}. {name}: {count}{more} events in the next 7 days")
            except TestError as e:
                print(f"  {number}. {name}: FAIL, {e}")
                ok = False
    print(
        "\nQuestion 2 passes if your own shared calendar is listed with about the"
        "\nright number of events. Missing entirely? Open the sharing email in the"
        "\nhousehold account and add the calendar first."
    )
    return ok


def write(state: dict[str, Any], number: int) -> bool:
    token = check_age(state)
    calendars = list_calendars("v1", token)
    if not 1 <= number <= len(calendars):
        msg = f"there is no calendar {number}; `check` lists 1 to {len(calendars)}"
        raise TestError(msg)
    cal = calendars[number - 1]
    print(f"\nThis adds up to two test events to: {cal.get('summary') or cal['id']}")
    print("They are for tomorrow at 03:00, invite nobody, and you delete them after.")
    if input("Type yes to go ahead: ").strip().lower() != "yes":
        print("Nothing was changed.")
        return False
    start = (datetime.now() + timedelta(days=1)).replace(
        hour=3, minute=0, second=0, microsecond=0
    )
    ok = True
    for server, label in SERVERS.items():
        title = f"Wiki calendar test ({label})"
        step = "create"
        approved: list[str] = []

        def ask(result: dict[str, Any], done: list[str] = approved) -> dict[str, Any]:
            answer = ask_person(result)
            done.append("asked")
            return answer

        try:
            event = call(
                server,
                token,
                "create_event",
                {
                    "calendarId": cal["id"],
                    "summary": title,
                    "startTime": start.isoformat(),
                    "endTime": (start + timedelta(minutes=15)).isoformat(),
                },
                ask,
            )
            step = "change"
            call(
                server,
                token,
                "update_event",
                {
                    "calendarId": cal["id"],
                    "eventId": event["id"],
                    "summary": title + " - changed",
                },
                ask,
            )
            how = f"with {len(approved)} approval(s)" if approved else "without asking"
            print(f"PASS  3. The {label} server created and changed an event, {how}.")
        except DeniedError as e:
            print(f"STOP  3. The {label} server did not {step} the event: {e}.")
            ok = False
        except NeedsApprovalError as e:
            print(f"ASK   3. The {label} server would not {step} the event: {e}.")
            ok = False
        except (TestError, KeyError) as e:
            print(f"FAIL  3. The {label} server could not {step} the event: {e}")
            ok = False
    print("\nNow delete any 'Wiki calendar test' events in Google Calendar.")
    return ok


def forget() -> None:
    STATE_FILE.unlink(missing_ok=True)
    print("Deleted the saved sign-in from this laptop.")
    print("To revoke it at Google too: https://myaccount.google.com/connections")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    sub = parser.add_subparsers(dest="command", required=True)
    p = sub.add_parser("signin", help="sign in with the household account")
    p.add_argument("client_file", type=Path)
    p.add_argument("--again", action="store_true", help="restart the 8-day clock")
    sub.add_parser("check", help="read calendars, and test the sign-in's age")
    p = sub.add_parser("write", help="create and change a test event")
    p.add_argument("number", type=int, help="calendar number from `check`")
    sub.add_parser("forget", help="delete the saved sign-in")
    args = parser.parse_args(argv)
    try:
        if args.command == "signin":
            signin(args.client_file, again=args.again)
        elif args.command == "check":
            return 0 if check(load_state()) else 1
        elif args.command == "write":
            return 0 if write(load_state(), args.number) else 1
        else:
            forget()
    except TestError as e:
        print(e, file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("\nStopped.", file=sys.stderr)
        return 130
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
