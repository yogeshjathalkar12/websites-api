"""raptor/telephony/router.py: connect the organization's own phone provider (db/migrations/2026-12-21_phone_provider_calls.sql).

  GET    /providers                          the providers, what each needs from the person, and how to set up its webhook
  GET    /connections   POST   PUT/DELETE    manage connections (owner or admin); the provider keys are encrypted and never returned
  POST   /connections/{id}/test              check the keys against the provider
  POST|GET /hook/{connection_id}/{token}     PUBLIC: the provider reports a call here. The secret in the address (and the provider's signature where it has one) is the check
  POST   /click-to-call                      the provider rings the agent, then the customer
  GET    /calls                              recent calls of the organization (optionally one contact's)
  GET    /calls/{id}/audio                   the recording, fetched with the keys and passed through (never stored here): used by the desktop app that transcribes it
  POST   /calls/{id}/lookup-recording        ask the provider for a recording the webhook did not carry
Everything signed-in is the Core plan and up (calls belong to the sales engine). TELEPHONY_KEY_ENCRYPTION_SECRET must be set or the feature says it is not set up."""
import asyncio
import hashlib
import json
import logging
import os
import uuid
from datetime import datetime, timezone
from typing import Optional
from urllib.parse import parse_qs

from fastapi import APIRouter, Depends, HTTPException, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import StreamingResponse
from pydantic import BaseModel

from raptor import relay_router
from raptor.telephony import adapters, common, live, store, vault
from raptor.telephony.adapters import generic
from raptor.telephony.adapters.base import ProviderError, http, live_on
from raptor.utility import raptor_auth
from raptor.utility.raptor_auth import get_current_user

log = logging.getLogger(__name__)
router = APIRouter()

MAX_BODY_BYTES = 1024 * 1024
MAX_AUDIO_BYTES = 150 * 1024 * 1024
NEEDS_CORE = "Phone provider calls are part of Raptor Core and above. See https://shoonyaorigins.com/ventures/raptor/pricing/"


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------

def _db():
    client = raptor_auth.get_service_client()
    if not client:
        raise HTTPException(status_code=503, detail="The database is not reachable right now.")
    return client


def _ready():
    if not vault.configured():
        raise HTTPException(status_code=503, detail="Phone provider connections are not set up on this server yet (TELEPHONY_KEY_ENCRYPTION_SECRET).")


def _org(user_id: str) -> str:
    return raptor_auth._billing_user_id(user_id)


def _member(user_id: str, db) -> dict:
    """{'org', 'admin': bool}: the caller's organization and whether they may manage connections (owner, admin or a solo account)."""
    org = _org(user_id)
    try:
        rows = db.table('org_members').select('is_owner,is_admin').eq('user_id', user_id).limit(1).execute().data or []
    except Exception:
        rows = []
    admin = (not rows) or bool(rows[0].get('is_owner') or rows[0].get('is_admin'))
    return {'org': org, 'admin': admin}


def _core(user_id: str):
    raptor_auth.require_feature(user_id, 'desktop_engine', NEEDS_CORE)


def public_base(request: Optional[Request] = None) -> str:
    explicit = os.environ.get('TELEPHONY_PUBLIC_URL', '').strip().rstrip('/')
    if explicit:
        return explicit
    app_base = os.environ.get('APP_BASE_URL', '').strip().rstrip('/')
    if '/api/' in app_base:
        return app_base.split('/api/')[0]
    return str(request.base_url).rstrip('/') if request is not None else ''


def hook_url(connection_id: str, request: Optional[Request] = None) -> str:
    return f"{public_base(request)}/api/raptor/telephony/hook/{connection_id}/{vault.hook_token(connection_id)}"


def stream_url(connection_id: str, request: Optional[Request] = None) -> str:
    return hook_url(connection_id, request).replace('https://', 'wss://').replace('http://', 'ws://').replace('/hook/', '/stream/')


def _public(connection: dict, request=None, secrets_saved: bool = False) -> dict:
    live_capable = getattr(adapters.ADAPTERS.get(connection.get('provider')), 'supports_live', False)
    return {**{k: connection.get(k) for k in ('id', 'provider', 'label', 'default_country', 'timezone', 'agent_number', 'caller_id', 'settings', 'active', 'created_at', 'last_event_at')},
            'hook_url': hook_url(connection['id'], request), 'stream_url': stream_url(connection['id'], request) if live_capable else None, 'has_credentials': secrets_saved}


def _credentials(db, connection_id: str) -> dict:
    rows = db.table('phone_connection_secrets').select('credentials_enc').eq('connection_id', connection_id).limit(1).execute().data or []
    return vault.decrypt(rows[0]['credentials_enc']) if rows else {}


def _clean_credentials(adapter, given: dict, old: Optional[dict] = None) -> dict:
    out = {}
    for spec in adapter.credential_fields:
        value = str((given or {}).get(spec['name']) or '').strip()
        if not value and old:
            value = str(old.get(spec['name']) or '')            # a blank secret field keeps what was saved
        if value:
            out[spec['name']] = value[:500]
    return out


def _validate(adapter, credentials: dict, settings: dict):
    if adapter.name == 'tata_smartflo' and not (credentials.get('api_token') or (credentials.get('email') and credentials.get('password'))):
        raise HTTPException(status_code=400, detail="Enter the Smartflo API token, or the Smartflo login email and password.")
    missing = [s['label'] for s in adapter.credential_fields if s['required'] and not credentials.get(s['name'])]
    if missing:
        raise HTTPException(status_code=400, detail="Missing: " + ', '.join(missing) + ".")
    if adapter.name == 'generic':
        try:
            generic.validate_settings(settings)
        except ProviderError as err:
            raise HTTPException(status_code=400, detail=str(err))


def _connection_for(db, org: str, connection_id: str) -> dict:
    rows = db.table('phone_connections').select('*').eq('id', connection_id).eq('owner_id', org).limit(1).execute().data or []
    if not rows:
        raise HTTPException(status_code=404, detail="That connection was not found.")
    return rows[0]


# ---------------------------------------------------------------------------
# the providers and the connections
# ---------------------------------------------------------------------------

@router.get("/providers")
def list_providers(user_id: str = Depends(get_current_user)):
    return {'ready': vault.configured(), 'providers': [
        {'name': a.name, 'label': a.label, 'summary': a.summary, 'credential_fields': a.credential_fields, 'setting_fields': a.setting_fields,
         'click_to_call': a.supports_click_to_call, 'recordings': a.supports_recording, 'live_audio': a.supports_live, 'setup_steps': a.setup_steps, 'verified_against': a.verified_against}
        for a in adapters.ADAPTERS.values()]}


@router.get("/connections")
def list_connections(request: Request, user_id: str = Depends(get_current_user)):
    _core(user_id)
    db = _db()
    member = _member(user_id, db)
    rows = db.table('phone_connections').select('*').eq('owner_id', member['org']).execute().data or []
    secrets = {r['connection_id'] for r in (db.table('phone_connection_secrets').select('connection_id').in_('connection_id', [r['id'] for r in rows]).execute().data or [])} if rows else set()
    return {'can_manage': member['admin'], 'connections': [_public(r, request, r['id'] in secrets) for r in rows]}


class ConnectionBody(BaseModel):
    provider: Optional[str] = None
    label: str = ''
    credentials: dict = {}
    settings: dict = {}
    default_country: str = 'IN'
    timezone: str = 'Asia/Kolkata'
    agent_number: Optional[str] = None
    caller_id: Optional[str] = None
    active: bool = True


def _fields(body: ConnectionBody) -> dict:
    return {'label': body.label.strip()[:80], 'default_country': (body.default_country or 'IN').upper()[:2], 'timezone': (body.timezone or 'Asia/Kolkata')[:60],
            'agent_number': common.normalize_number(body.agent_number, body.default_country) or None, 'caller_id': (body.caller_id or '').strip()[:30] or None,
            'settings': body.settings or {}, 'active': bool(body.active)}


def _live_settings(settings: dict, user_id: str, existing: dict = None) -> dict:
    """Who live coaching sends customers' own calls to can only be the person saving the form (or whoever it already was): nobody can point a company's calls
    at somebody else's computer."""
    out = dict(settings or {})
    if not out.get('live_coaching'):
        out.pop('live_user_id', None)
        return out
    before = (existing or {}).get('live_user_id')
    if not before or out.get('live_user_id') != before:
        out['live_user_id'] = str(user_id)
    return out


@router.post("/connections")
def create_connection(body: ConnectionBody, request: Request, user_id: str = Depends(get_current_user)):
    _ready()
    _core(user_id)
    db = _db()
    member = _member(user_id, db)
    if not member['admin']:
        raise HTTPException(status_code=403, detail="Only an owner or admin can connect a phone provider.")
    try:
        adapter = adapters.get(body.provider or '')
    except ValueError as err:
        raise HTTPException(status_code=400, detail=str(err))
    credentials = _clean_credentials(adapter, body.credentials)
    _validate(adapter, credentials, body.settings)
    cid = str(uuid.uuid4())
    row = {'id': cid, 'owner_id': member['org'], 'provider': adapter.name, 'hook_token_hash': hashlib.sha256(vault.hook_token(cid).encode()).hexdigest(), 'created_by': user_id, **_fields(body)}
    row['settings'] = _live_settings(row['settings'], user_id)
    db.table('phone_connections').insert(row).execute()
    db.table('phone_connection_secrets').insert({'connection_id': cid, 'credentials_enc': vault.encrypt(credentials)}).execute()
    return _public(row, request, True)


@router.put("/connections/{connection_id}")
def update_connection(connection_id: str, body: ConnectionBody, request: Request, user_id: str = Depends(get_current_user)):
    _ready()
    _core(user_id)
    db = _db()
    member = _member(user_id, db)
    if not member['admin']:
        raise HTTPException(status_code=403, detail="Only an owner or admin can change a phone provider connection.")
    current = _connection_for(db, member['org'], connection_id)
    adapter = adapters.get(current['provider'])
    credentials = _clean_credentials(adapter, body.credentials, _credentials(db, connection_id))
    _validate(adapter, credentials, body.settings)
    fields = _fields(body)
    fields['settings'] = _live_settings(fields['settings'], user_id, current.get('settings'))
    db.table('phone_connections').update(fields).eq('id', connection_id).execute()
    existing = db.table('phone_connection_secrets').select('connection_id').eq('connection_id', connection_id).limit(1).execute().data
    if existing:
        db.table('phone_connection_secrets').update({'credentials_enc': vault.encrypt(credentials)}).eq('connection_id', connection_id).execute()
    else:
        db.table('phone_connection_secrets').insert({'connection_id': connection_id, 'credentials_enc': vault.encrypt(credentials)}).execute()
    return _public({**current, **fields}, request, True)


@router.delete("/connections/{connection_id}")
def delete_connection(connection_id: str, user_id: str = Depends(get_current_user)):
    db = _db()
    member = _member(user_id, db)
    if not member['admin']:
        raise HTTPException(status_code=403, detail="Only an owner or admin can remove a phone provider connection.")
    _connection_for(db, member['org'], connection_id)
    db.table('phone_connections').delete().eq('id', connection_id).execute()          # the keys and the call rows go with it (on delete cascade)
    return {'removed': True}


@router.post("/connections/{connection_id}/test")
def test_connection(connection_id: str, user_id: str = Depends(get_current_user)):
    _ready()
    _core(user_id)
    db = _db()
    member = _member(user_id, db)
    current = _connection_for(db, member['org'], connection_id)
    try:
        return adapters.get(current['provider']).test(_credentials(db, connection_id), current.get('settings') or {})
    except ProviderError as err:
        return {'ok': False, 'detail': str(err)}


# ---------------------------------------------------------------------------
# the provider's webhook (public)
# ---------------------------------------------------------------------------

async def _read_hook(request: Request, connection: dict) -> common.Hook:
    raw = await request.body()
    if len(raw) > MAX_BODY_BYTES:
        raise HTTPException(status_code=413, detail="Too large.")
    query = dict(request.query_params)
    content_type = request.headers.get('content-type', '').lower()
    body = {}
    if request.method == 'GET':
        body = dict(query)
    elif raw:
        if 'json' in content_type:
            try:
                parsed = json.loads(raw.decode('utf-8', 'replace'))
                body = parsed if isinstance(parsed, (dict, list)) else {}
            except ValueError:
                body = {}
        elif 'multipart' in content_type:
            try:
                body = {k: v for k, v in (await request.form()).items() if isinstance(v, str)}
            except Exception:
                body = {}
        else:
            text = raw.decode('utf-8', 'replace')
            if text.lstrip().startswith(('{', '[')):
                try:
                    body = json.loads(text)
                except ValueError:
                    body = {}
            if not body:
                body = {k: v[0] for k, v in parse_qs(text, keep_blank_values=True).items()}
    if isinstance(body, list):
        body = {'data': body}
    return common.Hook(method=request.method, url=str(request.url), headers=dict(request.headers), query=query, body=body, raw=raw,
                       timezone=connection.get('timezone') or 'Asia/Kolkata', default_country=connection.get('default_country') or 'IN', settings=connection.get('settings') or {})


async def _receive(connection_id: str, token: str, request: Request):
    _ready()
    if not vault.check_hook_token(connection_id, token):
        raise HTTPException(status_code=404, detail="Not found.")
    db = _db()
    rows = db.table('phone_connections').select('*').eq('id', connection_id).limit(1).execute().data or []
    if not rows or not rows[0].get('active'):
        raise HTTPException(status_code=404, detail="Not found.")
    connection = rows[0]
    adapter = adapters.get(connection['provider'])
    hook = await _read_hook(request, connection)
    if adapter.name == 'twilio':
        query = ('?' + request.url.query) if request.url.query else ''
        if not adapter.verify(hook, _credentials(db, connection_id), f"{public_base(request)}/api/raptor/telephony/hook/{connection_id}/{token}{query}"):
            raise HTTPException(status_code=401, detail="The signature does not match.")
    try:
        events = adapter.parse(hook)
    except Exception:
        log.exception("A phone provider message could not be read (connection %s)", connection_id)
        return {'ok': False, 'filed': 0}             # a normal answer: the provider would only send the same message again
    filed = 0
    for event in events:
        try:
            store.apply_event(db, connection, event)
            filed += 1
        except Exception:
            log.exception("A call event could not be filed (connection %s)", connection_id)
    return {'ok': True, 'filed': filed}


@router.post("/hook/{connection_id}/{token}")
async def receive_post(connection_id: str, token: str, request: Request):
    return await _receive(connection_id, token, request)


@router.get("/hook/{connection_id}/{token}")
async def receive_get(connection_id: str, token: str, request: Request):
    return await _receive(connection_id, token, request)


# ---------------------------------------------------------------------------
# click to call, the call list, recordings
# ---------------------------------------------------------------------------

class ClickToCall(BaseModel):
    connection_id: Optional[str] = None
    contact_id: Optional[str] = None
    number: Optional[str] = None
    agent_number: Optional[str] = None


@router.post("/click-to-call")
def click_to_call(body: ClickToCall, request: Request, user_id: str = Depends(get_current_user)):
    _ready()
    _core(user_id)
    db = _db()
    member = _member(user_id, db)
    query = db.table('phone_connections').select('*').eq('owner_id', member['org']).eq('active', True)
    connections = [r for r in (query.execute().data or []) if adapters.get(r['provider']).supports_click_to_call and (not body.connection_id or r['id'] == body.connection_id)]
    if not connections:
        raise HTTPException(status_code=400, detail="Connect a phone provider that can start calls (Tata Smartflo, Exotel or Twilio) first.")
    connection = connections[0]
    contact_id, number = body.contact_id, body.number
    if contact_id:
        rows = db.table('contacts').select('id,phone').eq('id', contact_id).eq('owner_id', member['org']).limit(1).execute().data or []
        if not rows:
            raise HTTPException(status_code=404, detail="That contact was not found.")
        number = rows[0].get('phone') or number
    customer = common.normalize_number(number, connection.get('default_country') or 'IN')
    if len(common.digits(customer)) < 8:
        raise HTTPException(status_code=400, detail="There is no valid phone number to call.")
    agent = common.normalize_number(body.agent_number or connection.get('agent_number'), connection.get('default_country') or 'IN')
    if not agent:
        raise HTTPException(status_code=400, detail="Enter the number of YOUR phone (the provider rings it first), here or on the connection.")
    ref = uuid.uuid4().hex
    adapter = adapters.get(connection['provider'])
    try:
        started = adapter.click_to_call(_credentials(db, connection['id']), connection.get('settings') or {}, agent, customer, connection.get('caller_id') or '', ref,
                                        hook_url(connection['id'], request))
    except ProviderError as err:
        raise HTTPException(status_code=502, detail=str(err))
    row = {'owner_id': member['org'], 'connection_id': connection['id'], 'provider_call_id': started['provider_call_id'], 'ref': ref, 'direction': 'outbound', 'status': 'ringing',
           'customer_number': customer, 'agent_number': agent, 'contact_id': contact_id, 'started_at': datetime.now(timezone.utc).isoformat(), 'raw': {'started_by': 'raptor', 'started_by_user': str(user_id)}}
    inserted = db.table('phone_calls').insert(row).execute().data or [row]
    return {'call': inserted[0], 'message': 'Your phone will ring first; answer it and the customer is connected.'}


@router.get("/calls")
def list_calls(contact_id: Optional[str] = None, limit: int = 100, user_id: str = Depends(get_current_user)):
    _core(user_id)
    db = _db()
    org = _org(user_id)
    query = db.table('phone_calls').select('*').eq('owner_id', org)
    if contact_id:
        query = query.eq('contact_id', contact_id)
    rows = query.order('started_at', desc=True).limit(max(1, min(int(limit), 300))).execute().data or []
    return {'calls': [{k: v for k, v in r.items() if k not in ('raw', 'recording_ref', 'alt_ids')} for r in rows]}


def _call_and_connection(db, org: str, call_id: str):
    rows = db.table('phone_calls').select('*').eq('id', call_id).eq('owner_id', org).limit(1).execute().data or []
    if not rows:
        raise HTTPException(status_code=404, detail="That call was not found.")
    connection = _connection_for(db, org, rows[0]['connection_id'])
    return rows[0], connection


@router.get("/calls/{call_id}/audio")
def call_audio(call_id: str, user_id: str = Depends(get_current_user)):
    _ready()
    _core(user_id)
    db = _db()
    call, connection = _call_and_connection(db, _org(user_id), call_id)
    if call.get('recording_state') != 'available':
        raise HTTPException(status_code=404, detail="This call has no recording.")
    adapter = adapters.get(connection['provider'])
    try:
        specs = adapter.recording_requests(_credentials(db, connection['id']), connection.get('settings') or {}, call)
    except ProviderError as err:
        raise HTTPException(status_code=502, detail=str(err))
    for spec in specs:
        try:
            res = http('GET', spec['url'], auth=spec.get('auth'), headers=spec.get('headers') or {}, params=spec.get('params') or {}, stream=True)
        except ProviderError:
            continue
        size = int(res.headers.get('Content-Length') or 0)
        if res.status_code == 200 and 0 <= size <= MAX_AUDIO_BYTES:
            kind = res.headers.get('Content-Type', 'audio/mpeg')
            return StreamingResponse(res.iter_content(65536), media_type=kind if kind.startswith(('audio/', 'application/octet-stream')) else 'audio/mpeg',
                                     headers={'Cache-Control': 'no-store'})
        res.close()
    raise HTTPException(status_code=502, detail="The provider did not give the recording (it may have expired, or its keys no longer work).")


@router.post("/calls/{call_id}/lookup-recording")
def lookup_recording(call_id: str, user_id: str = Depends(get_current_user)):
    _ready()
    _core(user_id)
    db = _db()
    call, connection = _call_and_connection(db, _org(user_id), call_id)
    if call.get('recording_state') == 'available':
        return {'found': True}
    try:
        ref = adapters.get(connection['provider']).lookup_recording(_credentials(db, connection['id']), connection.get('settings') or {}, call)
    except ProviderError as err:
        raise HTTPException(status_code=502, detail=str(err))
    if not ref:
        return {'found': False}
    row = store.build_row(call, common.CallEvent(provider_call_id=call['provider_call_id'], recording_ref=ref), connection)
    db.table('phone_calls').update(row).eq('id', call['id']).execute()
    return {'found': True}


# ---------------------------------------------------------------------------
# live audio of a call, to one person's desktop (raptor/telephony/live.py)
# ---------------------------------------------------------------------------

def _live_context(db, connection_id: str) -> Optional[dict]:
    rows = db.table('phone_connections').select('*').eq('id', connection_id).limit(1).execute().data or []
    connection = rows[0] if rows else None
    if not connection or not connection.get('active') or connection.get('provider') not in live.SUPPORTED or not live_on(connection.get('settings') or {}):
        return None
    return connection


def _call_details(db, connection: dict, params: dict, start: dict) -> dict:
    """Who the call is with: the row click-to-call made (by its reference), else the numbers the provider named."""
    ref = str(params.get('ref') or '')[:64]
    row = None
    if ref:
        rows = db.table('phone_calls').select('direction, customer_number, contact_id, raw').eq('connection_id', connection['id']).eq('ref', ref).limit(1).execute().data or []
        row = rows[0] if rows else None
    direction = (row or {}).get('direction') or ('inbound' if str(params.get('direction') or '') == 'inbound' else str(params.get('direction') or 'inbound'))
    number = (row or {}).get('customer_number') or common.normalize_number(start.get('from') if direction == 'inbound' else start.get('to'), connection.get('default_country') or 'IN') or None
    contact = (row or {}).get('contact_id') or (store.find_contact(db, connection['owner_id'], number) if number else None)
    listener = str(((row or {}).get('raw') or {}).get('started_by_user') or '') or str((connection.get('settings') or {}).get('live_user_id') or '')
    return {'direction': 'outbound' if direction == 'outbound' else 'inbound', 'number': number, 'contact_id': contact, 'listener': listener}


@router.websocket("/stream/{connection_id}/{token}")
async def stream_audio(websocket: WebSocket, connection_id: str, token: str):
    if not vault.configured() or not vault.check_hook_token(connection_id, token):
        await websocket.close(code=4404)
        return
    db = _db()
    connection = await asyncio.to_thread(_live_context, db, connection_id)
    if connection is None:
        await websocket.close(code=4403)
        return
    owner, listener = str(connection['owner_id']), ''
    await websocket.accept()
    call, voices, batch, direction = uuid.uuid4().hex, connection['provider'], None, 'outbound'

    async def tell(message: dict) -> bool:          # `listener` is known once the provider's "start" has named the call
        desktop = relay_router.desktop_of(owner, listener)
        if desktop is None:
            return False
        try:
            await desktop.send_text(json.dumps(message))
            return True
        except Exception:
            return False

    started = False
    try:
        while True:
            try:
                raw = await websocket.receive_text()
            except (KeyError, TypeError):
                continue                                            # a binary message is not part of these protocols
            if len(raw) > live.MAX_FRAME_BYTES * 2:
                continue
            try:
                event = live.parse(voices, json.loads(raw))
            except ValueError:
                continue
            if not event:
                continue
            if event['type'] == 'start' and not started:
                details = await asyncio.to_thread(_call_details, db, connection, event['params'], event)
                listener = details.pop('listener')
                direction, batch = details['direction'], live.Batcher(event['codec'], event['rate'])
                started = await tell({'type': 'phone_audio_start', 'call': call, 'codec': event['codec'], 'rate': event['rate'], **details})
                if not started:
                    break                                           # the person's computer is not connected: nothing to do with the audio
            elif event['type'] == 'media' and started:
                for voice, data in batch.add(live.who(voices, direction, event['track']), event['data']):
                    if not await tell(live.audio_message(call, voice, data)):
                        started = False
                        break
                if not started:
                    break
            elif event['type'] == 'stop':
                break
    except WebSocketDisconnect:
        pass
    except Exception:
        log.exception("A call's audio stream stopped unexpectedly (connection %s)", connection_id)
    finally:
        if started:
            for voice, data in (batch.flush() if batch else []):
                await tell(live.audio_message(call, voice, data))
            await tell({'type': 'phone_audio_stop', 'call': call})
    try:
        await websocket.close()
    except Exception:
        pass
