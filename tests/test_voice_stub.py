"""The wire contract the Voice tab is built against (`docs/decisions/0028`).

These run the stand-in service, not a speech model. What they pin is the part
of the contract a real service must also keep: nothing is counted twice,
nothing a person corrected is overwritten, and a gap is on the record even
when the page that caused it is gone.
"""

import struct

import pytest
from starlette.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from voice import stub_service

ORIGIN = "https://wiki.example"
CODE = "424242"


@pytest.fixture
def client():
    app = stub_service.create_app(
        origins=[ORIGIN], pairing_code=CODE, finalize_seconds=0
    )
    with TestClient(app) as c:
        yield c


@pytest.fixture
def auth(client):
    token = client.post("/pair", json={"code": CODE}).json()["token"]
    return {"Authorization": f"Bearer {token}", "token": token}


def new_session(client, auth, **extra):
    body = {"mode": "discussion", "conversation_id": "c1", "consent": True}
    res = client.post("/sessions", json={**body, **extra}, headers=auth)
    assert res.status_code == 201, res.text
    return res.json()["session_id"]


def chunk(seq, duration_ms=1000, payload=b"audio"):
    return struct.pack(">II", seq, duration_ms) + payload


def open_stream(client, auth, session_id, origin=ORIGIN):
    return client.websocket_connect(
        f"/sessions/{session_id}/stream", headers={"origin": origin}
    )


def drain_until_ack(ws, seq):
    seen = []
    while True:
        message = ws.receive_json()
        seen.append(message)
        if message["type"] == "ack" and message["seq"] == seq:
            return seen


def send_chunks(ws, start, count):
    events = []
    for seq in range(start, start + count):
        ws.send_bytes(chunk(seq))
        # The ack is the last thing a chunk produces, so nothing is left unread.
        events += drain_until_ack(ws, seq)
    return events


def test_pairing_needs_the_code_the_service_shows(client):
    assert client.post("/pair", json={"code": "000000"}).status_code == 403
    assert client.post("/sessions", json={}).status_code == 401
    bad = {"Authorization": "Bearer nope"}
    assert client.post("/sessions", json={}, headers=bad).status_code == 401


def test_a_session_is_not_created_without_consent(client, auth):
    body = {"mode": "discussion", "conversation_id": "c1"}
    res = client.post("/sessions", json=body, headers=auth)
    assert res.status_code == 400
    assert "agreement" in res.json()["detail"]


def test_another_origin_cannot_call_the_service(client, auth):
    res = client.options(
        "/sessions",
        headers={
            "Origin": "https://elsewhere.example",
            "Access-Control-Request-Method": "POST",
        },
    )
    assert "access-control-allow-origin" not in res.headers
    session_id = new_session(client, auth)
    with (
        pytest.raises(WebSocketDisconnect),
        open_stream(client, auth, session_id, origin="https://elsewhere.example"),
    ):
        pass


def test_the_stream_refuses_a_missing_token(client, auth):
    session_id = new_session(client, auth)
    with open_stream(client, auth, session_id) as ws:
        ws.send_json({"token": "nope"})
        with pytest.raises(WebSocketDisconnect) as closed:
            ws.receive_json()
    assert closed.value.code == stub_service.WS_UNAUTHORISED


def test_chunks_are_acknowledged_and_revise_segments(client, auth):
    session_id = new_session(client, auth)
    with open_stream(client, auth, session_id) as ws:
        ws.send_json({"token": auth["token"]})
        assert ws.receive_json() == {"type": "hello", "next_seq": 0, "recorded_ms": 0}
        send_chunks(ws, 0, 3)
    state = client.get(f"/sessions/{session_id}", headers=auth).json()
    assert state["recorded_ms"] == 3000
    assert state["next_seq"] == 3
    [segment] = state["segments"]
    assert segment["final"] is True
    assert segment["rev"] == 2  # one provisional revision, then the final one
    assert segment["text"] == stub_service.SCRIPT[0]["text"]
    assert state["speakers"]["s1"]["label"] == "Speaker 1"


def test_a_retransmitted_chunk_is_acknowledged_and_not_counted(client, auth):
    session_id = new_session(client, auth)
    with open_stream(client, auth, session_id) as ws:
        ws.send_json({"token": auth["token"]})
        ws.receive_json()
        send_chunks(ws, 0, 2)
        ws.send_bytes(chunk(1))
        assert ws.receive_json() == {"type": "ack", "seq": 1, "duplicate": True}
        ws.send_bytes(chunk(5))
        assert ws.receive_json() == {"type": "nack", "expected": 2}
    state = client.get(f"/sessions/{session_id}", headers=auth).json()
    assert state["recorded_ms"] == 2000


def test_a_pause_is_a_gap_and_a_dropped_stream_is_one_too(client, auth):
    session_id = new_session(client, auth)
    with open_stream(client, auth, session_id) as ws:
        ws.send_json({"token": auth["token"]})
        ws.receive_json()
        send_chunks(ws, 0, 1)
        ws.send_json({"type": "pause"})
        opened = ws.receive_json()
        assert opened["gap"] == {"at_ms": 1000, "wall_ms": None, "reason": "paused"}
        ws.send_json({"type": "resume"})
        assert ws.receive_json()["gap"]["wall_ms"] is not None
        send_chunks(ws, 1, 1)
    # Left without a pause: the service records it, since the page may be gone.
    gaps = client.get(f"/sessions/{session_id}", headers=auth).json()["gaps"]
    assert [g["reason"] for g in gaps] == ["paused", "connection"]
    assert gaps[1]["at_ms"] == 2000
    # Reconnecting picks up where the service says, not where the page thinks.
    with open_stream(client, auth, session_id) as ws:
        ws.send_json({"token": auth["token"]})
        assert ws.receive_json()["next_seq"] == 2
        events = send_chunks(ws, 2, 1)
    assert events[0]["type"] == "gap"
    assert events[0]["gap"]["wall_ms"] is not None


def test_finish_is_idempotent_and_closes_the_stream(client, auth):
    session_id = new_session(client, auth)
    with open_stream(client, auth, session_id) as ws:
        ws.send_json({"token": auth["token"]})
        ws.receive_json()
        send_chunks(ws, 0, 2)  # leaves segment 0 provisional
    first = client.post(f"/sessions/{session_id}/finish", headers=auth).json()
    second = client.post(f"/sessions/{session_id}/finish", headers=auth).json()
    assert first["state"] == second["state"] == "ready"
    assert first["segments"] == second["segments"]
    assert all(s["final"] for s in second["segments"])
    with open_stream(client, auth, session_id) as ws:
        ws.send_json({"token": auth["token"]})
        with pytest.raises(WebSocketDisconnect) as closed:
            ws.receive_json()
    assert closed.value.code == stub_service.WS_NOT_OPEN


def test_a_correction_survives_reprocessing_and_can_be_taken_back(client, auth):
    session_id = new_session(client, auth)
    with open_stream(client, auth, session_id) as ws:
        ws.send_json({"token": auth["token"]})
        ws.receive_json()
        send_chunks(ws, 0, 2)
    url = f"/sessions/{session_id}/segments/seg-0000"
    edited = client.patch(
        url, json={"text": "We leave Thursday.", "speaker": "guest"}, headers=auth
    ).json()
    assert edited["edited"] == ["speaker", "text"]
    done = client.post(f"/sessions/{session_id}/finish", headers=auth).json()
    [segment] = done["segments"]
    assert segment["final"] is True
    assert segment["text"] == "We leave Thursday."
    assert segment["speaker"] == "guest"
    undone = client.patch(
        url, json={"text": None, "speaker": None}, headers=auth
    ).json()
    assert undone["edited"] == []
    assert undone["text"] == stub_service.SCRIPT[0]["text"]
    assert undone["speaker"] == "s1"


def test_a_segment_cannot_be_given_a_speaker_the_session_lacks(client, auth):
    session_id = new_session(client, auth)
    with open_stream(client, auth, session_id) as ws:
        ws.send_json({"token": auth["token"]})
        ws.receive_json()
        send_chunks(ws, 0, 3)
    url = f"/sessions/{session_id}/segments/seg-0000"
    assert client.patch(url, json={"speaker": "s9"}, headers=auth).status_code == 400
    added = client.post(
        f"/sessions/{session_id}/speakers", json={"name": "Laura"}, headers=auth
    ).json()
    assert (
        client.patch(url, json={"speaker": added["key"]}, headers=auth).json()[
            "speaker"
        ]
        == added["key"]
    )


def test_renaming_a_speaker_is_one_change_and_builtins_are_fixed(client, auth):
    session_id = new_session(client, auth)
    with open_stream(client, auth, session_id) as ws:
        ws.send_json({"token": auth["token"]})
        ws.receive_json()
        send_chunks(ws, 0, 9)
    base = f"/sessions/{session_id}/speakers"
    renamed = client.patch(f"{base}/s1", json={"name": "Brian"}, headers=auth)
    assert renamed.json()["name"] == "Brian"
    assert (
        client.patch(f"{base}/guest", json={"name": "x"}, headers=auth).status_code
        == 400
    )
    state = client.get(f"/sessions/{session_id}", headers=auth).json()
    assert state["speakers"]["s1"]["name"] == "Brian"
    # The segments still point at the session speaker, not at a name.
    assert {s["speaker"] for s in state["segments"]} == {"s1", "s2"}
    cleared = client.patch(f"{base}/s1", json={"name": None}, headers=auth)
    assert cleared.json()["name"] is None


def test_discard_purges_the_session(client, auth):
    session_id = new_session(client, auth)
    assert client.delete(f"/sessions/{session_id}", headers=auth).status_code == 204
    assert client.get(f"/sessions/{session_id}", headers=auth).status_code == 404
    assert (
        client.post(f"/sessions/{session_id}/finish", headers=auth).status_code == 404
    )
