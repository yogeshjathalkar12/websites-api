"""Call automation through the Raptor relay: carries a phone provider's web requests to the person's desktop and the desktop's answer back.

WHY: a phone provider (Twilio and the like) places the call and then asks a web address what to do at every turn of the conversation, and it WAITS for the
answer. The person's Raptor runs on their own PC, which the internet cannot reach. The desktop already keeps one outbound connection open to this relay (see
relay_router.py), so this module turns each provider request into a message on that connection, waits for the desktop's reply, and returns it to the provider:

    provider --POST /automate/hook/{client}/{call}/{voice|turn|status}--> relay --{"type":"automate_hook",...}--> desktop
    provider <-------------------- TwiML (the instructions) -------------- relay <--{"type":"automate_hook_response",...}-- desktop
    provider --GET  /automate/hook/{client}/{call}/clip/{clip}----------> relay --{"type":"automate_clip",...}----> desktop (a phone-ready recording)
    provider --WebSocket /automate/stream/{client}/{call} (the call's audio, watch mode) --> relay --{"type":"automate_audio",...}--> desktop,
             and ONLY while the desktop has said it is listening ({"type":"automate_listen","call_id":...,"on":true}); the relay asks the desktop to confirm the call's
             own secret before it accepts the stream, and nothing is recorded or kept.

THE RELAY DECIDES NOTHING AND KEEPS NOTHING: the desktop checks the call's secret and the provider's signature, decides what to say, and holds the person's voice
recordings. Here a recording is held in memory for a few minutes only so one call's repeated fetches do not each cross the connection; nothing is written to disk.
If the desktop is not connected, or does not answer in time, the provider is told to hang up (never left in silence).

Public routes: everything is checked by the desktop; this side only bounds size and rate.
"""
import asyncio
import json
import logging
import re
import time
import uuid
from urllib.parse import parse_qs

from fastapi import APIRouter, Request, Response, WebSocket, WebSocketDisconnect

log = logging.getLogger("raptor-automate-relay")

router = APIRouter()

HOOK_TIMEOUT = 8.0          # the provider gives up after about 15 s; leave room to answer "hang up" ourselves
CLIP_TIMEOUT = 10.0
MAX_FORM_BYTES = 20_000
MAX_PER_MINUTE = 240        # per company id: a busy call is a handful of requests every few seconds
CLIP_CACHE_MAX = 64
CLIP_CACHE_SECONDS = 600
KINDS = ("voice", "turn", "status", "takeover")
HANGUP = '<?xml version="1.0" encoding="UTF-8"?><Response><Hangup/></Response>'

_CLIENT = re.compile(r"^[A-Za-z0-9_-]{1,80}$")
_ID = re.compile(r"^[a-f0-9]{8,32}$")

get_desktop = lambda client_id: None        # noqa: E731  set by relay_router: client id -> the desktop's WebSocket (or None)
_pending: dict = {}                         # request id -> Future the desktop's answer resolves
_clips: dict = {}                           # (client, call, clip) -> (time, bytes)
_rate: dict = {}                            # client id -> [request times]
_listeners: dict = {}                       # (client, call) -> when the desktop started listening; audio is forwarded only for these
LISTEN_SECONDS = 2 * 3600                   # a listen request expires by itself
MAX_STREAM_MESSAGE = 20_000
STREAM_AUTH_TIMEOUT = 5.0


def _allowed(client_id: str) -> bool:
    now = time.time()
    recent = [t for t in _rate.get(client_id, []) if now - t < 60]
    if len(recent) >= MAX_PER_MINUTE:
        _rate[client_id] = recent
        return False
    recent.append(now)
    _rate[client_id] = recent
    if len(_rate) > 2000:                                   # never grow without bound
        for k in [k for k, v in _rate.items() if not v or now - v[-1] > 60]:
            _rate.pop(k, None)
    return True


async def _ask(client_id: str, payload: dict, timeout: float):
    """Send one request to the person's desktop and wait for its answer. None when the desktop is not connected or does not answer in time."""
    ws = get_desktop(client_id)
    if ws is None:
        return None
    req = uuid.uuid4().hex
    fut = asyncio.get_running_loop().create_future()
    _pending[req] = fut
    try:
        await ws.send_text(json.dumps({**payload, "req": req}))
        return await asyncio.wait_for(fut, timeout)
    except (asyncio.TimeoutError, Exception):
        return None
    finally:
        _pending.pop(req, None)


def forget_client(client_id: str) -> None:
    """The desktop disconnected: nobody is listening for it any more."""
    for key in [k for k in _listeners if k[0] == client_id]:
        _listeners.pop(key, None)


def on_desktop_message(text: str, client_id: str = "") -> bool:
    """Called by the relay for every text frame from a desktop. True when it was ours (an answer to a pending request, or "I am listening") and so must not be forwarded to the phone."""
    if not text or not (text.startswith('{"type":"automate_') or text.startswith('{"type": "automate_')):
        return False
    try:
        msg = json.loads(text)
    except ValueError:
        return True
    if msg.get("type") == "automate_listen":
        key = (client_id, str(msg.get("call_id") or ""))
        if msg.get("on") and client_id and _clean(key[1], _ID):
            _listeners[key] = time.time()
        else:
            _listeners.pop(key, None)
        return True
    if msg.get("type") in ("automate_hook_response", "automate_clip_response", "automate_stream_auth_response"):
        fut = _pending.get(msg.get("req"))
        if fut is not None and not fut.done():
            fut.get_loop().call_soon_threadsafe(lambda: None if fut.done() else fut.set_result(msg))      # safe from whichever thread handled the socket
    return True


def _clean(value: str, pattern) -> bool:
    return isinstance(value, str) and bool(pattern.match(value))


def _signature(headers) -> str:
    """The provider's signature as one text: Twilio's header as it is, or Plivo's signature and nonce joined with "|" (the desktop's engine splits them again)."""
    tw = headers.get("x-twilio-signature", "")
    if tw:
        return tw
    sig, nonce = headers.get("x-plivo-signature-v3", ""), headers.get("x-plivo-signature-v3-nonce", "")
    return f"{sig}|{nonce}" if sig and nonce else ""


@router.post("/automate/hook/{client_id}/{call_id}/{kind}")
async def provider_request(client_id: str, call_id: str, kind: str, request: Request):
    if kind not in KINDS or not _clean(client_id, _CLIENT) or not _clean(call_id, _ID):
        return Response(status_code=404)
    if not _allowed(client_id):
        return Response(status_code=429)
    raw = await request.body()
    if len(raw) > MAX_FORM_BYTES:
        return Response(status_code=413)
    form = {k: v[0] for k, v in parse_qs(raw.decode("utf-8", "replace"), keep_blank_values=True).items()}
    answer = await _ask(client_id, {"type": "automate_hook", "call_id": call_id, "kind": kind, "t": request.query_params.get("t", ""),
                                    "signature": _signature(request.headers), "form": form}, HOOK_TIMEOUT)
    if answer is None:
        log.warning("[%s] a call request could not reach the desktop (call %s)", client_id, call_id)
        return Response(content=HANGUP, media_type="text/xml", headers={"Cache-Control": "no-store"})
    status = int(answer.get("status") or 200)
    refused = status in (403, 404)
    return Response(content=(answer.get("body") or "") if refused else (answer.get("body") or HANGUP), status_code=status if refused else 200,
                    media_type=answer.get("content_type") or "text/xml", headers={"Cache-Control": "no-store"})            # an empty answer is a hang-up, never silence


@router.get("/automate/hook/{client_id}/{call_id}/clip/{clip_id}")
async def provider_clip(client_id: str, call_id: str, clip_id: str, request: Request):
    if not (_clean(client_id, _CLIENT) and _clean(call_id, _ID) and _clean(clip_id, _ID)):
        return Response(status_code=404)
    if not _allowed(client_id):
        return Response(status_code=429)
    token = request.query_params.get("t", "")
    key = (client_id, call_id, clip_id, token)
    now = time.time()
    hit = _clips.get(key)
    if hit and now - hit[0] < CLIP_CACHE_SECONDS:
        return Response(content=hit[1], media_type="audio/wav", headers={"Cache-Control": "no-store"})
    answer = await _ask(client_id, {"type": "automate_clip", "call_id": call_id, "clip_id": clip_id, "t": token}, CLIP_TIMEOUT)
    if not answer or int(answer.get("status") or 0) != 200 or not answer.get("b64"):
        return Response(status_code=404)
    import base64
    data = base64.b64decode(answer["b64"])
    for k in [k for k, v in _clips.items() if now - v[0] >= CLIP_CACHE_SECONDS]:
        _clips.pop(k, None)
    while len(_clips) >= CLIP_CACHE_MAX:
        _clips.pop(next(iter(_clips)))
    _clips[key] = (now, data)
    return Response(content=data, media_type="audio/wav", headers={"Cache-Control": "no-store"})


@router.websocket("/automate/stream/{client_id}/{call_id}")
async def provider_stream(websocket: WebSocket, client_id: str, call_id: str):
    """The phone provider's copy of a call's audio (both sides). Accepted only after the desktop confirms the call's own secret (sent in the stream's `start` message);
    forwarded to the desktop only while it has said it is listening; never stored."""
    if not (_clean(client_id, _CLIENT) and _clean(call_id, _ID)):
        await websocket.close(code=4404)
        return
    await websocket.accept()
    authed = False
    try:
        while True:
            raw = await websocket.receive_text()
            if len(raw) > MAX_STREAM_MESSAGE:
                break
            try:
                msg = json.loads(raw)
            except ValueError:
                continue
            event = msg.get("event")
            if event == "start" and not authed:
                token = (((msg.get("start") or {}).get("customParameters")) or {}).get("t", "")
                answer = await _ask(client_id, {"type": "automate_stream_auth", "call_id": call_id, "t": token}, STREAM_AUTH_TIMEOUT)
                if not answer or int(answer.get("status") or 0) != 200:
                    break
                authed = True
            elif event == "media" and authed:
                if (client_id, call_id) not in _listeners or time.time() - _listeners[(client_id, call_id)] > LISTEN_SECONDS:
                    continue
                media = msg.get("media") or {}
                ws = get_desktop(client_id)
                if ws is None or not isinstance(media.get("payload"), str):
                    continue
                try:
                    await ws.send_text(json.dumps({"type": "automate_audio", "call_id": call_id, "track": str(media.get("track") or "")[:20], "b64": media["payload"]}))
                except Exception:
                    break
            elif event == "stop":
                break
    except (WebSocketDisconnect, RuntimeError):
        pass
    finally:
        _listeners.pop((client_id, call_id), None)
        try:
            await websocket.close()
        except Exception:
            pass
