"""tests/test_automate_relay.py: call automation through the relay (raptor/automate_relay.py). A phone provider's request is carried to the person's desktop over its relay
connection and the answer carried back. The desktop is played by a fake connection in the SAME event loop as the web requests (as in the real server); no network, no
real login.
"""
import asyncio
import base64
import json
import os
import time

for _name in ("EMAIL_TRACKING_SIGNING_SECRET", "UNSUBSCRIBE_SIGNING_SECRET"):
    os.environ.setdefault(_name, "x" * 40)

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from raptor import automate_relay as ar
from raptor import relay_router as rr

CLIENT = "acme_com"
CALL = "aaaaaaaaaaaa1111"
CLIP = "bbbbbbbbbbbb2222"
HANGUP = "<Hangup/>"
BASE = f"/api/raptor/automate/hook/{CLIENT}/{CALL}"
WAV = b"RIFF\x24\x00\x00\x00WAVEfmt " + b"\x00" * 40


class FakeDesktop:
    """A desktop connection: records what the relay sends it, and answers the way Raptor's desktop would (or does not answer)."""

    def __init__(self, answer=None):
        self.received, self.answer = [], answer

    async def send_text(self, text):
        msg = json.loads(text)
        self.received.append(msg)
        reply = self.answer(msg) if self.answer else None
        if reply is not None:
            payload = {"type": reply["type"], "req": msg["req"], **{k: v for k, v in reply.items() if k != "type"}}
            asyncio.get_running_loop().call_soon(ar.on_desktop_message, json.dumps(payload))


@pytest.fixture(autouse=True)
def fresh(monkeypatch):
    ar._clips.clear()
    ar._rate.clear()
    ar._pending.clear()
    monkeypatch.setattr(ar, "get_desktop", lambda client_id: None)
    yield


def run(desktop, scenario):
    """Runs `scenario(client)` against the relay's routes with `desktop` as the person's connected desktop (or None)."""
    ar.get_desktop = lambda client_id: desktop if client_id == CLIENT else None
    app = FastAPI()
    app.include_router(rr.router, prefix="/api/raptor")

    async def go():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://relay") as client:
            return await scenario(client)
    return asyncio.run(go())


def hook_answer(status=200, body="<Response><Play>x</Play></Response>"):
    return lambda msg: {"type": "automate_hook_response", "status": status, "body": body, "content_type": "text/xml"} if msg["type"] == "automate_hook" else None


def test_with_no_desktop_connected_the_provider_is_told_to_hang_up():
    async def s(c):
        return await c.post(f"{BASE}/voice?t=x", data={"CallSid": "CA1"})
    r = run(None, s)
    assert r.status_code == 200 and HANGUP in r.text and "xml" in r.headers["content-type"]


def test_a_providers_request_reaches_the_desktop_and_its_answer_comes_back():
    d = FakeDesktop(hook_answer())

    async def s(c):
        return await c.post(f"{BASE}/turn?t=secret123", data={"CallSid": "CA1", "SpeechResult": "who is this?"}, headers={"X-Twilio-Signature": "sig123"})
    r = run(d, s)
    msg = d.received[0]
    assert msg["type"] == "automate_hook" and msg["kind"] == "turn" and msg["call_id"] == CALL and msg["t"] == "secret123" and msg["signature"] == "sig123"
    assert msg["form"] == {"CallSid": "CA1", "SpeechResult": "who is this?"} and msg["req"]
    assert r.status_code == 200 and r.text == "<Response><Play>x</Play></Response>" and "xml" in r.headers["content-type"] and r.headers["cache-control"] == "no-store"
    assert not ar._pending                                                    # nothing is left waiting


def test_plivos_two_signature_headers_are_carried_as_one_text():
    d = FakeDesktop(hook_answer())

    async def s(c):
        await c.post(f"{BASE}/turn?t=x", data={"CallUUID": "u"}, headers={"X-Plivo-Signature-V3": "sig=", "X-Plivo-Signature-V3-Nonce": "n1"})
        await c.post(f"{BASE}/turn?t=x", data={"CallUUID": "u"}, headers={"X-Plivo-Signature-V3": "sig="})                   # no nonce: nothing usable
        await c.post(f"{BASE}/turn?t=x", data={"CallUUID": "u"}, headers={"X-Twilio-Signature": "tw=", "X-Plivo-Signature-V3": "sig=", "X-Plivo-Signature-V3-Nonce": "n1"})
    run(d, s)
    assert [m["signature"] for m in d.received] == ["sig=|n1", "", "tw="]


@pytest.mark.parametrize("status,expect", [(403, 403), (404, 404), (500, 200), (None, 200)])
def test_the_desktops_refusal_is_passed_on_and_odd_statuses_become_ok(status, expect):
    d = FakeDesktop(hook_answer(status=status))

    async def s(c):
        return await c.post(f"{BASE}/turn?t=x", data={"CallSid": "CA1"})
    assert run(d, s).status_code == expect


def test_the_take_over_request_is_carried_like_any_other():
    d = FakeDesktop(hook_answer(body="<Response><Dial/></Response>"))

    async def s(c):
        return await c.post(f"{BASE}/takeover?t=x", data={"CallSid": "CA1"})
    r = run(d, s)
    assert d.received[0]["kind"] == "takeover" and r.text == "<Response><Dial/></Response>"


def test_an_empty_answer_from_the_desktop_is_a_hang_up_never_silence():
    d = FakeDesktop(hook_answer(status=200, body=""))

    async def s(c):
        return await c.post(f"{BASE}/turn?t=x", data={"CallSid": "CA1"})
    assert HANGUP in run(d, s).text


def test_a_desktop_that_does_not_answer_in_time_gets_a_hang_up(monkeypatch):
    monkeypatch.setattr(ar, "HOOK_TIMEOUT", 0.2)
    d = FakeDesktop(None)

    async def s(c):
        return await c.post(f"{BASE}/turn?t=x", data={"CallSid": "CA1"})
    r = run(d, s)
    assert d.received and r.status_code == 200 and HANGUP in r.text and not ar._pending


def test_a_desktop_connection_that_fails_is_a_hang_up_too():
    class Broken:
        async def send_text(self, text):
            raise RuntimeError("socket closed")

    async def s(c):
        return await c.post(f"{BASE}/turn?t=x", data={"CallSid": "CA1"})
    assert HANGUP in run(Broken(), s).text


def clip_answer(status=200):
    def f(msg):
        if msg["type"] != "automate_clip":
            return None
        return {"type": "automate_clip_response", "status": status, "content_type": "audio/wav", "b64": base64.b64encode(WAV).decode() if status == 200 else ""}
    return f


def test_a_recording_is_fetched_from_the_desktop_once_and_then_served_from_memory(monkeypatch):
    monkeypatch.setattr(ar, "CLIP_TIMEOUT", 0.3)
    d = FakeDesktop(clip_answer())
    url = f"{BASE}/clip/{CLIP}?t=secret123"

    async def s(c):
        first = await c.get(url)
        d.answer = None                                                      # from now on the desktop would not answer: a second fetch must come from memory
        started = time.time()
        second = await c.get(url)
        elapsed = time.time() - started
        other = await c.get(f"{BASE}/clip/{CLIP}?t=another-secret")          # another call's secret is NOT served from this entry
        return first, second, elapsed, other
    first, second, elapsed, other = run(d, s)
    assert d.received[0]["type"] == "automate_clip" and d.received[0]["call_id"] == CALL and d.received[0]["clip_id"] == CLIP and d.received[0]["t"] == "secret123"
    assert first.status_code == 200 and first.content == WAV and first.headers["content-type"] == "audio/wav"
    assert second.status_code == 200 and second.content == WAV and elapsed < 1
    assert len(d.received) == 2 and d.received[1]["t"] == "another-secret"       # the other secret went to the desktop, which is the one that decides
    assert other.status_code == 404                                              # (no answer came: nothing served)


def test_a_recording_the_desktop_refuses_is_a_404_and_is_not_kept(monkeypatch):
    monkeypatch.setattr(ar, "CLIP_TIMEOUT", 0.5)
    d = FakeDesktop(clip_answer(status=404))

    async def s(c):
        return await c.get(f"{BASE}/clip/{CLIP}?t=wrong")
    assert run(d, s).status_code == 404 and not ar._clips


def test_the_clip_memory_is_bounded(monkeypatch):
    monkeypatch.setattr(ar, "CLIP_CACHE_MAX", 3)
    d = FakeDesktop(clip_answer())

    async def s(c):
        for i in range(6):
            r = await c.get(f"{BASE}/clip/{i:012x}?t=t")
            assert r.status_code == 200
    run(d, s)
    assert len(ar._clips) <= 3


def test_bad_requests_are_refused_before_anything_is_forwarded(monkeypatch):
    d = FakeDesktop(hook_answer())

    async def s(c):
        out = [
            (await c.post(f"{BASE}/bogus?t=x", data={})).status_code,
            (await c.post(f"/api/raptor/automate/hook/bad%20client/{CALL}/voice?t=x", data={})).status_code,
            (await c.post(f"/api/raptor/automate/hook/{CLIENT}/NOTHEX/voice?t=x", data={})).status_code,
            (await c.post(f"{BASE}/voice?t=x", content=b"a=" + b"x" * (ar.MAX_FORM_BYTES + 1), headers={"Content-Type": "application/x-www-form-urlencoded"})).status_code,
            (await c.get(f"/api/raptor/automate/hook/{CLIENT}/{CALL}/clip/NOTHEX?t=x")).status_code,
        ]
        monkeypatch.setattr(ar, "MAX_PER_MINUTE", 2)
        ar._rate.clear()
        out.append([(await c.post(f"{BASE}/status?t=x", data={})).status_code for _ in range(4)])
        return out
    out = run(d, s)
    assert out[:5] == [404, 404, 404, 413, 404] and out[5][-1] == 429
    assert all(m["call_id"] == CALL and m["kind"] == "status" for m in d.received)       # only the valid, un-throttled requests got through


def test_answers_to_the_provider_never_reach_the_phone_but_other_messages_still_do(monkeypatch):
    monkeypatch.setattr(rr, "_verify_token", lambda token, client_id: {})
    rr._pairs.clear()
    api = TestClient(FastAPI())
    app = FastAPI()
    app.include_router(rr.router, prefix="/api/raptor")
    api = TestClient(app)
    with api.websocket_connect(f"/api/raptor/relay/{CLIENT}?role=desktop&token=t") as d, api.websocket_connect(f"/api/raptor/relay/{CLIENT}?role=mobile&token=t") as m:
        d.send_text(json.dumps({"type": "call_transcript", "text": "hello"}))             # the normal live-coaching traffic is unchanged
        assert json.loads(m.receive_text()) == {"type": "call_transcript", "text": "hello"}
        d.send_text(json.dumps({"type": "automate_hook_response", "req": "unknown", "status": 200}))   # a stray answer is swallowed, not forwarded
        d.send_text(json.dumps({"type": "after"}))
        assert json.loads(m.receive_text()) == {"type": "after"}
    assert ar.on_desktop_message('{"type": "automate_hook_response", "req": "nope"}') is True
    assert ar.on_desktop_message('{"type":"call_transcript"}') is False and ar.on_desktop_message("") is False and ar.on_desktop_message("not json") is False
    assert ar.on_desktop_message('{"type":"automate_garbage') is True                  # looks like ours but is unreadable: swallowed


# ---------------------------------------------------------------- watch mode: the call's audio, only while the owner is listening

from starlette.websockets import WebSocketDisconnect  # noqa: E402


class FakeStream:
    """The phone provider's audio stream: a list of messages, then it disconnects."""

    def __init__(self, messages):
        self.messages, self.accepted, self.closed, self.close_code = [json.dumps(m) if isinstance(m, dict) else m for m in messages], False, False, None

    async def accept(self):
        self.accepted = True

    async def receive_text(self):
        if not self.messages:
            raise WebSocketDisconnect()
        return self.messages.pop(0)

    async def close(self, code=1000):
        self.closed, self.close_code = True, code


def auth_answer(ok_token="good"):
    return lambda msg: ({"type": "automate_stream_auth_response", "status": 200 if msg["t"] == ok_token else 404} if msg["type"] == "automate_stream_auth" else None)


def start(token="good"):
    return {"event": "start", "start": {"streamSid": "MZ1", "customParameters": {"t": token}}}


def media(payload, track="inbound"):
    return {"event": "media", "media": {"track": track, "chunk": "1", "timestamp": "5", "payload": payload}}


def run_stream(desktop, stream, client=CLIENT, call=CALL):
    ar.get_desktop = lambda client_id: desktop if client_id == CLIENT else None
    asyncio.run(ar.provider_stream(stream, client, call))


def audio_frames(d):
    return [m for m in d.received if m["type"] == "automate_audio"]


def test_audio_is_forwarded_to_the_desktop_only_while_it_is_listening():
    d = FakeDesktop(auth_answer())
    ar._listeners[(CLIENT, CALL)] = time.time()
    s = FakeStream([media("EARLY"), start(), media("AAAA", "inbound"), media("BBBB", "outbound"), {"event": "stop"}])
    run_stream(d, s)
    assert s.accepted and s.closed
    assert [m["type"] for m in d.received][0] == "automate_stream_auth" and d.received[0]["t"] == "good" and d.received[0]["call_id"] == CALL
    frames = audio_frames(d)
    assert [(f["track"], f["b64"]) for f in frames] == [("inbound", "AAAA"), ("outbound", "BBBB")] and all(f["call_id"] == CALL for f in frames)      # the frame before `start` was ignored
    assert (CLIENT, CALL) not in ar._listeners                                                      # the stream ending ends the listening


def test_without_a_listener_nothing_is_forwarded():
    d = FakeDesktop(auth_answer())
    run_stream(d, FakeStream([start(), media("AAAA"), media("BBBB", "outbound")]))
    assert audio_frames(d) == []


def test_a_stream_whose_secret_the_desktop_refuses_is_dropped():
    d = FakeDesktop(auth_answer())
    ar._listeners[(CLIENT, CALL)] = time.time()
    s = FakeStream([start("wrong"), media("AAAA")])
    run_stream(d, s)
    assert audio_frames(d) == [] and s.closed


def test_a_stream_for_a_desktop_that_is_not_connected_or_does_not_answer_is_dropped(monkeypatch):
    s = FakeStream([start(), media("AAAA")])
    run_stream(None, s)                                                                              # no desktop connected
    assert s.closed
    monkeypatch.setattr(ar, "STREAM_AUTH_TIMEOUT", 0.2)
    d = FakeDesktop(None)                                                                            # connected, but never answers
    ar._listeners[(CLIENT, CALL)] = time.time()
    s2 = FakeStream([start(), media("AAAA")])
    run_stream(d, s2)
    assert audio_frames(d) == [] and s2.closed


def test_bad_ids_and_oversized_messages_stop_the_stream():
    d = FakeDesktop(auth_answer())
    s = FakeStream([start()])
    run_stream(d, s, call="NOTHEX")
    assert not s.accepted and s.close_code == 4404 and d.received == []
    ar._listeners[(CLIENT, CALL)] = time.time()
    s = FakeStream([start(), "x" * (ar.MAX_STREAM_MESSAGE + 1), media("AAAA")])
    run_stream(d, s)
    assert audio_frames(d) == []                                                                    # the oversized message ended it before the next frame


def test_a_listen_request_expires_and_can_be_withdrawn():
    d = FakeDesktop(auth_answer())
    ar._listeners[(CLIENT, CALL)] = time.time() - ar.LISTEN_SECONDS - 5
    run_stream(d, FakeStream([start(), media("AAAA")]))
    assert audio_frames(d) == []
    assert ar.on_desktop_message(json.dumps({"type": "automate_listen", "call_id": CALL, "on": True}), CLIENT) is True
    assert (CLIENT, CALL) in ar._listeners
    assert ar.on_desktop_message(json.dumps({"type": "automate_listen", "call_id": CALL, "on": False}), CLIENT) is True
    assert (CLIENT, CALL) not in ar._listeners
    ar.on_desktop_message(json.dumps({"type": "automate_listen", "call_id": "NOTHEX", "on": True}), CLIENT)
    ar.on_desktop_message(json.dumps({"type": "automate_listen", "call_id": CALL, "on": True}), "")
    assert not ar._listeners                                                                          # a bad call id or no company id is ignored


def test_listening_ends_when_the_desktop_disconnects():
    ar._listeners[(CLIENT, CALL)] = time.time()
    ar._listeners[("other_co", CALL)] = time.time()
    ar.forget_client(CLIENT)
    assert (CLIENT, CALL) not in ar._listeners and ("other_co", CALL) in ar._listeners
