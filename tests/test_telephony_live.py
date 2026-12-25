"""Live audio from a phone provider to one person's desktop (raptor/telephony/live.py, the stream socket, the relay pairing). Stand-in messages in the providers' published
formats; never run against a real stream."""
import base64
import json
import os
import sys

import pytest
from cryptography.fernet import Fernet

os.environ['TELEPHONY_KEY_ENCRYPTION_SECRET'] = Fernet.generate_key().decode()
for _name in ('EMAIL_TRACKING_SIGNING_SECRET', 'UNSUBSCRIBE_SIGNING_SECRET'):
    os.environ.setdefault(_name, 'x' * 40)
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from fastapi import FastAPI  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from starlette.websockets import WebSocketDisconnect  # noqa: E402

from raptor import relay_router  # noqa: E402
from raptor.telephony import adapters, live, vault  # noqa: E402
from raptor.telephony import router as telephony_router  # noqa: E402
from raptor.utility import raptor_auth  # noqa: E402
from telephony_fakes import FakeDB  # noqa: E402

ORG = 'org-1'


def b64(data: bytes) -> str:
    return base64.b64encode(data).decode()


# ---- the messages ------------------------------------------------------------------------------------------------------------------

def test_twilio_messages_are_read_as_published_and_everything_else_is_ignored():
    start = live.parse('twilio', {'event': 'start', 'start': {'callSid': 'CA1', 'tracks': ['inbound', 'outbound'], 'customParameters': {'ref': 'abc'}}})
    assert start == {'type': 'start', 'codec': 'mulaw', 'rate': 8000, 'params': {'ref': 'abc'}, 'from': '', 'to': ''}
    media = live.parse('twilio', {'event': 'media', 'media': {'track': 'outbound', 'payload': b64(b'\x7f' * 160)}})
    assert media == {'type': 'media', 'track': 'outbound', 'data': b'\x7f' * 160}
    assert live.parse('twilio', {'event': 'stop'}) == {'type': 'stop'}
    for other in ({'event': 'connected'}, {'event': 'mark'}, {'event': 'dtmf'}, {}, None, 'text', {'event': 'media', 'media': {'payload': '!!not base64!!'}}, {'event': 'media', 'media': {}}):
        assert live.parse('twilio', other) is None
    assert live.parse('twilio', {'event': 'media', 'media': {'track': 'inbound', 'payload': b64(b'x' * (live.MAX_FRAME_BYTES + 1))}}) is None


def test_exotel_messages_are_read_as_published():
    start = live.parse('exotel', {'event': 'start', 'start': {'from': '+919811122233', 'to': '+918069651170', 'media_format': {'sample_rate': '16000'}, 'custom_parameters': {'x': '1'}}})
    assert start == {'type': 'start', 'codec': 'pcm16', 'rate': 16000, 'params': {'x': '1'}, 'from': '+919811122233', 'to': '+918069651170'}
    assert live.parse('exotel', {'event': 'start', 'start': {'media_format': {'sample_rate': 'junk'}}})['rate'] == 8000
    assert live.parse('exotel', {'event': 'start', 'start': {}})['rate'] == 8000
    assert live.parse('exotel', {'event': 'media', 'media': {'payload': b64(b'\x01\x02' * 160)}})['track'] == 'mixed'


def test_whose_voice_each_track_is_depends_on_who_was_rung_first():
    assert live.who('twilio', 'outbound', 'inbound') == 'rep' and live.who('twilio', 'outbound', 'outbound') == 'prospect'       # click-to-call: the agent is the streamed leg
    assert live.who('twilio', 'inbound', 'inbound') == 'prospect' and live.who('twilio', 'inbound', 'outbound') == 'rep'         # the customer called in: theirs is the leg
    assert live.who('exotel', 'outbound', 'mixed') == 'mixed' and live.who('twilio', 'outbound', 'mixed') == 'mixed'


def test_tiny_frames_are_gathered_into_pieces_of_about_two_tenths_of_a_second_per_voice():
    batch = live.Batcher('mulaw', 8000)                                       # 1600 bytes make 0.2 s
    out = [p for _ in range(9) for p in batch.add('rep', b'a' * 160)]
    assert out == []
    assert batch.add('prospect', b'b' * 160) == []
    assert batch.add('rep', b'a' * 160) == [('rep', b'a' * 1600)]
    assert sorted(batch.flush()) == [('prospect', b'b' * 160)] and batch.flush() == []
    assert live.Batcher('pcm16', 8000).size == 3200


# ---- twilio's instruction to stream -------------------------------------------------------------------------------------------------------

def test_a_click_to_call_streams_only_when_live_coaching_is_on_by_a_person_and_callers_are_told(monkeypatch):
    seen = {}

    def fake(method, url, **kw):
        seen.update(kw)
        return type('R', (), {'status_code': 201, 'json': lambda self: {'sid': 'CAx'}})()
    monkeypatch.setattr(adapters.twilio, 'http', fake)
    creds = {'account_sid': 'ACx', 'auth_token': 't'}
    call = lambda settings: adapters.get('twilio').click_to_call(creds, settings, '+919000000001', '+919876543210', '+918069651170', 'ref1', 'https://srv/api/raptor/telephony/hook/c1/tok')
    call({'live_coaching': True, 'live_user_id': 'u1', 'recording_consent': True})
    twiml = dict(seen['data'])['Twiml']
    assert '<Start><Stream url="wss://srv/api/raptor/telephony/stream/c1/tok" track="both_tracks">' in twiml and '<Parameter name="ref" value="ref1"/>' in twiml
    for partial in ({}, {'live_coaching': True}, {'live_coaching': True, 'live_user_id': 'u1'}, {'live_user_id': 'u1', 'recording_consent': True}):
        call(partial)
        assert '<Stream' not in dict(seen['data'])['Twiml']


# ---- the socket ----------------------------------------------------------------------------------------------------------------------

class Desktop:
    def __init__(self):
        self.messages = []

    async def send_text(self, text):
        self.messages.append(json.loads(text))


@pytest.fixture
def world(monkeypatch):
    connection = {'id': 'c1', 'owner_id': ORG, 'provider': 'twilio', 'active': True, 'default_country': 'IN', 'timezone': 'Asia/Kolkata', 'label': 'T',
                  'settings': {'live_coaching': True, 'live_user_id': 'u1', 'recording_consent': True}}
    db = FakeDB(phone_connections=[connection], phone_calls=[{'id': 'p1', 'connection_id': 'c1', 'ref': 'ref1', 'direction': 'outbound', 'customer_number': '+919876543210', 'contact_id': 'ct-1'}],
                contacts=[{'id': 'ct-9', 'owner_id': ORG, 'phone': '+91 98111 22233'}])
    monkeypatch.setattr(raptor_auth, 'get_service_client', lambda: db)
    desktop = Desktop()
    monkeypatch.setattr(relay_router, 'desktop_of', lambda scope, user: desktop if (scope, user) == (ORG, 'u1') else None)
    app = FastAPI()
    app.include_router(telephony_router.router, prefix='/t')
    return type('W', (), {'client': TestClient(app), 'db': db, 'desktop': desktop, 'connection': connection, 'url': f"/t/stream/c1/{vault.hook_token('c1')}"})()


def send(ws, **message):
    ws.send_text(json.dumps(message))


def test_the_audio_of_a_call_goes_to_that_persons_desktop_and_nowhere_else(world):
    with world.client.websocket_connect(world.url) as ws:
        send(ws, event='connected')
        send(ws, event='start', start={'customParameters': {'ref': 'ref1', 'direction': 'outbound'}})
        for _ in range(10):
            send(ws, event='media', media={'track': 'inbound', 'payload': b64(b'\x01' * 160)})
        send(ws, event='media', media={'track': 'outbound', 'payload': b64(b'\x02' * 160)})
        send(ws, event='stop')
        with pytest.raises(WebSocketDisconnect):
            ws.receive_text()
    start, full, rest, stop = world.desktop.messages
    assert start['type'] == 'phone_audio_start' and start['codec'] == 'mulaw' and start['rate'] == 8000 and start['direction'] == 'outbound' and start['contact_id'] == 'ct-1' and start['number'] == '+919876543210'
    assert full == {'type': 'phone_audio', 'call': start['call'], 'who': 'rep', 'data': b64(b'\x01' * 1600)}
    assert rest['who'] == 'prospect' and base64.b64decode(rest['data']) == b'\x02' * 160
    assert stop == {'type': 'phone_audio_stop', 'call': start['call']}


def test_a_call_the_provider_did_not_start_from_raptor_is_matched_by_the_number(world):
    world.connection['provider'] = 'exotel'
    world.db.tables['phone_connections'][0]['provider'] = 'exotel'
    with world.client.websocket_connect(world.url) as ws:
        send(ws, event='start', start={'from': '9811122233', 'to': '8069651170', 'media_format': {'sample_rate': '8000'}})
        send(ws, event='media', media={'payload': b64(b'\x00' * 3200)})
        send(ws, event='stop')
        with pytest.raises(WebSocketDisconnect):
            ws.receive_text()
    start, audio, stop = world.desktop.messages
    assert (start['codec'], start['direction'], start['number'], start['contact_id']) == ('pcm16', 'inbound', '+919811122233', 'ct-9')
    assert audio['who'] == 'mixed'


def test_a_wrong_secret_or_a_connection_without_live_coaching_is_closed(world):
    with pytest.raises(WebSocketDisconnect) as caught:
        with world.client.websocket_connect('/t/stream/c1/nonsense'):
            pass
    assert caught.value.code == 4404
    for bad in ({'live_coaching': False}, {'live_user_id': ''}, {'recording_consent': False}):
        world.db.tables['phone_connections'][0]['settings'] = {'live_coaching': True, 'live_user_id': 'u1', 'recording_consent': True, **bad}
        with pytest.raises(WebSocketDisconnect) as caught:
            with world.client.websocket_connect(world.url):
                pass
        assert caught.value.code == 4403
    world.db.tables['phone_connections'][0]['settings'] = {'live_coaching': True, 'live_user_id': 'u1', 'recording_consent': True}
    world.db.tables['phone_connections'][0]['active'] = False
    with pytest.raises(WebSocketDisconnect):
        with world.client.websocket_connect(world.url):
            pass


def test_when_that_computer_is_not_connected_nothing_is_sent_to_anyone(world):
    world.db.tables['phone_connections'][0]['settings']['live_user_id'] = 'somebody-offline'
    with world.client.websocket_connect(world.url) as ws:
        send(ws, event='start', start={'customParameters': {'ref': 'ref1'}})
        with pytest.raises(WebSocketDisconnect):
            ws.receive_text()
    assert world.desktop.messages == []


# ---- the relay pairing: one company's computer is never paired with another's ------------------------------------------------------------

@pytest.fixture
def relay(monkeypatch):
    """The relay socket with logins faked: the token says who and which organization."""
    def verify(token, client_id):
        user, _, org = token.partition(':')
        return {'sub': user, 'relay_scope': org or user}
    monkeypatch.setattr(relay_router, '_verify_token', verify)
    relay_router._pairs.clear()
    relay_router._desktops.clear()
    app = FastAPI()
    app.include_router(relay_router.router, prefix='/r')
    return TestClient(app)


def url(role, token, client='default'):
    return f'/r/relay/{client}?role={role}&token={token}'


def test_two_accounts_using_the_placeholder_company_id_are_never_paired(relay):
    with relay.websocket_connect(url('desktop', 'alice')) as alices_desktop:
        with relay.websocket_connect(url('mobile', 'mallory')) as mallorys_phone:
            mallorys_phone.send_text('{"type":"start_call","contact_id":"x"}')
            assert json.loads(mallorys_phone.receive_text()) == {'type': 'error', 'detail': 'Desktop not connected.'}      # not Alice's computer
        with relay.websocket_connect(url('mobile', 'alice')) as alices_phone:
            alices_phone.send_text('{"type":"start_call"}')
            assert json.loads(alices_desktop.receive_text()) == {'type': 'start_call'}                                      # her own phone reaches it
            alices_desktop.send_text('{"type":"call_started"}')
            assert json.loads(alices_phone.receive_text()) == {'type': 'call_started'}


def test_a_teammates_phone_never_reaches_another_persons_computer(relay):
    with relay.websocket_connect(url('desktop', 'owner:acme', 'acme_com')) as desktop:
        with relay.websocket_connect(url('mobile', 'rep:acme', 'acme_com')) as phone:
            phone.send_text('{"type":"ping","token":"theirs"}')
            assert json.loads(phone.receive_text()) == {'type': 'error', 'detail': 'Desktop not connected.'}
        assert relay_router.desktop_of('acme', 'owner') is not None and relay_router.desktop_of('acme', 'rep') is None


def test_a_providers_request_naming_only_a_company_id_goes_nowhere_when_two_computers_could_be_meant(relay):
    with relay.websocket_connect(url('desktop', 'alice')):
        assert relay_router._only_desktop('default') is not None
        with relay.websocket_connect(url('desktop', 'bob')):
            assert relay_router._only_desktop('default') is None                                                            # fail closed
        assert relay_router._only_desktop('nobody') is None
    assert relay_router.desktop_of('alice', 'alice') is None                                                                   # forgotten on disconnect


# ---- whose computer -------------------------------------------------------------------------------------------------------------------------

def test_a_call_a_rep_placed_is_heard_on_that_reps_computer_not_the_admins(world, monkeypatch):
    rep = Desktop()
    monkeypatch.setattr(relay_router, 'desktop_of', lambda scope, user: {(ORG, 'u1'): world.desktop, (ORG, 'rep-7'): rep}.get((scope, user)))
    world.db.tables['phone_calls'][0]['raw'] = {'started_by': 'raptor', 'started_by_user': 'rep-7'}
    with world.client.websocket_connect(world.url) as ws:
        send(ws, event='start', start={'customParameters': {'ref': 'ref1'}})
        send(ws, event='stop')
        with pytest.raises(WebSocketDisconnect):
            ws.receive_text()
    assert [m['type'] for m in rep.messages] == ['phone_audio_start', 'phone_audio_stop'] and world.desktop.messages == []
    assert 'listener' not in rep.messages[0]


def test_nobody_can_send_customers_calls_to_somebody_elses_computer():
    fix = telephony_router._live_settings
    assert fix({'live_coaching': True, 'live_user_id': 'somebody-else'}, 'me')['live_user_id'] == 'me'
    assert fix({'live_coaching': True}, 'me', {'live_user_id': 'them'})['live_user_id'] == 'me'                 # ticked afresh
    assert fix({'live_coaching': True, 'live_user_id': 'them'}, 'me', {'live_user_id': 'them'})['live_user_id'] == 'them'   # another admin saves the form: unchanged
    assert fix({'live_coaching': True, 'live_user_id': 'x'}, 'me', {'live_user_id': 'them'})['live_user_id'] == 'me'
    assert 'live_user_id' not in fix({'live_coaching': False, 'live_user_id': 'them'}, 'me')
