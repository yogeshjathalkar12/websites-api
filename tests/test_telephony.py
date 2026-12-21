"""raptor/telephony: the phone provider adapters (written from each provider's public documentation; NEVER run against a real account), the call store, and the routes.
The providers are replaced by stand-in answers: these tests prove Raptor reads the documented messages and makes the documented requests, not that a provider accepts them."""
import json
import os
import sys
from datetime import datetime, timezone

import pytest
from cryptography.fernet import Fernet

os.environ['TELEPHONY_KEY_ENCRYPTION_SECRET'] = Fernet.generate_key().decode()
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from fastapi import FastAPI  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from raptor.telephony import adapters, common, store, vault  # noqa: E402
from raptor.telephony import router as telephony_router  # noqa: E402
from raptor.telephony.adapters import base, generic, twilio  # noqa: E402
from raptor.utility import raptor_auth  # noqa: E402
from telephony_fakes import FakeDB  # noqa: E402

ORG = 'org-1'
UTC = timezone.utc


def hook(body, **kw):
    return common.Hook(body=body, **kw)


class Reply:
    """A stand-in for the answer of a provider's web server."""
    def __init__(self, code=200, data=None):
        self.status_code, self._data = code, data if data is not None else {}
        self.headers = {}
        self.text = json.dumps(self._data)

    def json(self):
        return self._data


# ---- numbers, times, durations --------------------------------------------------------------------------------------------------------------

def test_numbers_are_read_in_the_connections_own_country_and_matched_by_their_last_ten_digits():
    assert common.normalize_number('98765 43210', 'IN') == '+919876543210'
    assert common.normalize_number('09876543210', 'IN') == '+919876543210'
    assert common.normalize_number('+44 20 7946 0958', 'IN') == '+442079460958'
    assert common.normalize_number('0091 98765 43210') == '+919876543210'
    assert common.normalize_number('919876543210') == '+919876543210'
    assert common.normalize_number('', 'IN') == '' and common.normalize_number('abc') == ''
    assert common.same_number('+91 98765-43210', '9876543210') and not common.same_number('9876543210', '9876543211')


def test_durations_and_times_are_read_from_the_forms_providers_use():
    assert [common.seconds(x) for x in ('93', 93, '00:01:33', '1:33', '', 'x')] == [93, 93, 93, 93, None, None]
    assert common.parse_time('2026-12-21 10:30:00', 'Asia/Kolkata') == datetime(2026, 12, 21, 5, 0, tzinfo=UTC)
    assert common.parse_time('2026-12-21T10:30:00Z') == datetime(2026, 12, 21, 10, 30, tzinfo=UTC)
    assert common.parse_time('2026-12-21T10:30:00+05:30') == datetime(2026, 12, 21, 5, 0, tzinfo=UTC)
    assert common.parse_time('1766313000') == datetime.fromtimestamp(1766313000, tz=UTC)
    assert common.parse_time('21-12-2026 10:30:00', 'Asia/Kolkata') == datetime(2026, 12, 21, 5, 0, tzinfo=UTC)
    assert common.parse_time('soon') is None


# ---- Tata Smartflo --------------------------------------------------------------------------------------------------------------------

TATA_END = {'call_id': '1715235734.129662', 'ref_id': 'C2C2408011234abc', 'uuid': 'u-1', 'direction': 'clicktocall', 'call_status': 'Answered', 'call_connected': '1',
            'customer_number': '9876543210', 'answered_agent_number': '+919000000001', 'answered_agent_name': 'Asha', 'start_stamp': '2026-12-21 10:00:00',
            'answer_stamp': '2026-12-21 10:00:09', 'end_stamp': '2026-12-21 10:03:09', 'billsec': '171', 'duration': '189',
            'recording_url': 'https://cloudphone.tatateleservices.com/file/recording?callId=1&token=t'}


def test_tata_reads_a_hangup_webhook_with_or_without_the_dollar_names():
    adapter = adapters.get('tata_smartflo')
    for body in (TATA_END, {'$' + k: v for k, v in TATA_END.items()}, {'data': TATA_END}):
        [event] = adapter.parse(hook(body))
        assert event.provider_call_id == 'C2C2408011234abc' and event.alt_ids == ['1715235734.129662', 'u-1']
        assert (event.direction, event.status, event.event) == ('outbound', 'completed', 'end')
        assert event.customer_number == '+919876543210' and event.agent_number == '+919000000001' and event.agent_name == 'Asha'
        assert event.started_at == datetime(2026, 12, 21, 4, 30, tzinfo=UTC) and event.ended_at == datetime(2026, 12, 21, 4, 33, 9, tzinfo=UTC)
        assert (event.duration_seconds, event.talk_seconds) == (189, 171) and event.recording_ref.startswith('https://cloudphone.')


def test_tata_inbound_missed_call_uses_the_caller_and_is_marked_missed():
    [event] = adapters.get('tata_smartflo').parse(hook({'call_id': 'c9', 'direction': 'inbound', 'call_status': 'Missed', 'call_connected': '0', 'caller_id_number': '9811122233',
                                                       'call_to_number': '8069651170', 'start_stamp': '2026-12-21 11:00:00', 'end_stamp': '2026-12-21 11:00:20', 'billsec': '0'}))
    assert (event.direction, event.status, event.customer_number) == ('inbound', 'missed', '+919811122233') and event.recording_ref is None


def test_tata_start_and_answer_triggers_are_not_final():
    adapter = adapters.get('tata_smartflo')
    [started] = adapter.parse(hook({'call_id': 'c1', 'direction': 'inbound', 'caller_id_number': '9811122233', 'call_connected': '0'}))
    [answered] = adapter.parse(hook({'call_id': 'c1', 'direction': 'inbound', 'caller_id_number': '9811122233', 'call_status': 'Answered', 'call_connected': '1'}))
    assert (started.status, started.event, answered.status, answered.event) == ('ringing', 'start', 'answered', 'answer')
    assert adapter.parse(hook({'nothing': 'useful'})) == []


def test_tata_click_to_call_posts_the_documented_request(monkeypatch):
    seen = {}

    def fake(method, url, **kw):
        seen.update(method=method, url=url, **kw)
        return Reply(200, {'success': True, 'message': 'Call originated successfully.', 'ref_id': 'C2C1'})
    monkeypatch.setattr(adapters.tata_smartflo, 'http', fake)
    out = adapters.get('tata_smartflo').click_to_call({'api_token': 'tok'}, {}, '+919000000001', '+919876543210', '+918069651170', 'abc123', 'https://x/hook')
    assert out == {'provider_call_id': 'C2C1'}
    assert (seen['method'], seen['url']) == ('POST', 'https://api-smartflo.tatateleservices.com/v1/click_to_call')
    assert seen['headers']['Authorization'] == 'Bearer tok'
    body = seen['json']
    assert body['agent_number'] == '+919000000001' and body['destination_number'] == '+919876543210' and body['async'] == 1 and body['caller_id'] == '+918069651170'
    assert 'abc123' in json.dumps(body['custom_identifier'])


def test_tata_signs_in_for_a_token_when_there_is_no_api_token_and_reports_a_refusal(monkeypatch):
    calls = []

    def fake(method, url, **kw):
        calls.append(url)
        if url.endswith('/v1/auth/login'):
            return Reply(200, {'success': True, 'access_token': 'T1', 'expires_in': 3600})
        return Reply(400, {'success': False, 'message': 'Invalid destination number.'})
    monkeypatch.setattr(adapters.tata_smartflo, 'http', fake)
    adapters.tata_smartflo._tokens.clear()
    with pytest.raises(base.ProviderError, match='Invalid destination number'):
        adapters.get('tata_smartflo').click_to_call({'email': 'a@b.com', 'password': 'p'}, {}, '+919000000001', '+9198', '', 'r', 'u')
    assert calls[0].endswith('/v1/auth/login') and calls[1].endswith('/v1/click_to_call')


def test_tata_recording_is_tried_without_the_token_first_and_can_be_looked_up(monkeypatch):
    adapter = adapters.get('tata_smartflo')
    specs = adapter.recording_requests({'api_token': 't'}, {}, {'recording_ref': 'https://cloudphone.x/rec?token=1'})
    assert specs[0]['headers'] == {} and specs[1]['headers']['Authorization'] == 'Bearer t'
    monkeypatch.setattr(adapters.tata_smartflo, 'http', lambda *a, **k: Reply(200, {'results': [{'recording_url': 'https://cloudphone.x/r2'}]}))
    assert adapter.lookup_recording({'api_token': 't'}, {}, {'provider_call_id': 'c1', 'alt_ids': []}) == 'https://cloudphone.x/r2'


# ---- Exotel -------------------------------------------------------------------------------------------------------------------------

def test_exotel_reads_the_status_callback_of_a_click_to_call():
    [event] = adapters.get('exotel').parse(hook({'CallSid': 'ex-1', 'Status': 'completed', 'From': '+919000000001', 'To': '+919876543210', 'Direction': 'outbound-api',
                                                  'StartTime': '2026-12-21 10:00:00', 'EndTime': '2026-12-21 10:02:00', 'ConversationDuration': '95', 'Duration': '120',
                                                  'RecordingUrl': 'https://recordings.exotel.com/x.mp3', 'CustomField': 'raptor:abc123', 'EventType': 'terminal'}))
    assert (event.direction, event.status, event.ref, event.event) == ('outbound', 'completed', 'abc123', 'end')
    assert event.customer_number == '+919876543210' and event.agent_number == '+919000000001' and (event.talk_seconds, event.duration_seconds) == (95, 120)
    assert event.recording_ref == 'https://recordings.exotel.com/x.mp3'


def test_exotel_inbound_passthru_and_unanswered_statuses():
    adapter = adapters.get('exotel')
    [inbound] = adapter.parse(hook({'CallSid': 'in-1', 'Status': 'completed', 'From': '09811122233', 'To': '08069651170', 'Direction': 'inbound', 'ConversationDuration': '0'}))
    assert (inbound.direction, inbound.customer_number, inbound.status) == ('inbound', '+919811122233', 'missed')
    for word, expected in (('no-answer', 'missed'), ('busy', 'busy'), ('failed', 'failed')):
        [event] = adapter.parse(hook({'CallSid': 'x', 'Status': word, 'From': '1', 'To': '2', 'Direction': 'outbound-api'}))
        assert event.status == expected


def test_exotel_click_to_call_posts_the_documented_form(monkeypatch):
    seen = {}

    def fake(method, url, **kw):
        seen.update(method=method, url=url, **kw)
        return Reply(200, {'Call': {'Sid': 'ex-77'}})
    monkeypatch.setattr(adapters.exotel, 'http', fake)
    creds = {'account_sid': 'acme', 'api_key': 'k', 'api_token': 't'}
    out = adapters.get('exotel').click_to_call(creds, {'host': 'api.in.exotel.com'}, '+919000000001', '+919876543210', '08069651170', 'abc123', 'https://x/hook')
    assert out == {'provider_call_id': 'ex-77'}
    assert seen['url'].startswith('https://api.in.exotel.com/v1/Accounts/acme/Calls/connect') and seen['auth'] == ('k', 't')
    form = seen['data']
    assert form['From'] == '+919000000001' and form['To'] == '+919876543210' and form['CallerId'] == '08069651170'
    assert form['Record'] == 'true' and form['RecordingChannels'] == 'dual' and form['CustomField'] == 'raptor:abc123' and form['StatusCallback'] == 'https://x/hook'
    with pytest.raises(base.ProviderError, match='ExoPhone'):
        adapters.get('exotel').click_to_call(creds, {}, '1', '2', '', 'r', 'u')


# ---- Twilio -------------------------------------------------------------------------------------------------------------------------

def test_twilio_signature_follows_the_documented_algorithm_and_rejects_changes():
    import base64
    import hashlib
    import hmac
    url, params, token = 'https://h.example/api/raptor/telephony/hook/c1/tok?ref=abc', {'CallSid': 'CA1', 'From': '+1415', 'CallStatus': 'completed'}, 'secret-token'
    independent = base64.b64encode(hmac.new(token.encode(), (url + 'CallSidCA1CallStatuscompletedFrom+1415').encode(), hashlib.sha1).digest()).decode()
    assert twilio.signature(url, params, token) == independent
    adapter = adapters.get('twilio')
    assert adapter.verify(hook(params, headers={'X-Twilio-Signature': independent}), {'auth_token': token}, url) is True
    assert adapter.verify(hook({**params, 'CallStatus': 'failed'}, headers={'X-Twilio-Signature': independent}), {'auth_token': token}, url) is False
    assert adapter.verify(hook(params), {'auth_token': token}, url) is False


def test_twilio_status_and_recording_callbacks():
    adapter = adapters.get('twilio')
    [status] = adapter.parse(hook({'CallSid': 'CA1', 'CallStatus': 'completed', 'Direction': 'outbound-api', 'From': '+918069651170', 'To': '+919000000001', 'CallDuration': '150',
                                   'Timestamp': 'Mon, 21 Dec 2026 04:33:09 +0000'}, query={'ref': 'abc123'}))
    assert (status.ref, status.event, status.status, status.duration_seconds) == ('abc123', 'end', 'completed', 150)
    assert status.agent_number == '+919000000001' and status.customer_number is None
    [recording] = adapter.parse(hook({'CallSid': 'CA1', 'RecordingSid': 'RE9', 'RecordingUrl': 'https://api.twilio.com/x', 'RecordingStatus': 'completed', 'RecordingDuration': '140',
                                      'Direction': 'outbound-api'}, query={'ref': 'abc123'}))
    assert (recording.event, recording.recording_ref, recording.talk_seconds, recording.status) == ('recording', 'RE9', 140, None)
    [inbound] = adapter.parse(hook({'CallSid': 'CA2', 'CallStatus': 'no-answer', 'Direction': 'inbound', 'From': '+919811122233', 'To': '+918069651170'}))
    assert (inbound.direction, inbound.customer_number, inbound.status) == ('inbound', '+919811122233', 'missed')


def test_twilio_click_to_call_and_recording_download_requests(monkeypatch):
    seen = {}

    def fake(method, url, **kw):
        seen.update(method=method, url=url, **kw)
        return Reply(201, {'sid': 'CAnew'})
    monkeypatch.setattr(adapters.twilio, 'http', fake)
    creds = {'account_sid': 'ACx', 'auth_token': 'tok', 'api_key_sid': 'SKy', 'api_key_secret': 'sec'}
    assert adapters.get('twilio').click_to_call(creds, {}, '+919000000001', '+919876543210', '+918069651170', 'abc123', 'https://x/hook') == {'provider_call_id': 'CAnew'}
    form = dict(seen['data'])
    assert seen['url'].startswith('https://api.twilio.com/2010-04-01/Accounts/ACx/Calls') and seen['auth'] == ('ACx', 'tok')
    assert form['To'] == '+919000000001' and form['From'] == '+918069651170' and form['Record'] == 'true' and form['RecordingChannels'] == 'dual'
    assert '<Number>+919876543210</Number>' in form['Twiml'] and form['StatusCallback'] == 'https://x/hook?ref=abc123'
    specs = adapters.get('twilio').recording_requests(creds, {}, {'recording_ref': 'RE9'})
    assert specs[0]['url'] == 'https://api.twilio.com/2010-04-01/Accounts/ACx/Recordings/RE9.mp3' and specs[0]['params'] == {'RequestedChannels': 2} and specs[0]['auth'] == ('SKy', 'sec')
    assert [s['params']['RequestedChannels'] for s in specs] == [2, 2, 1, 1]


# ---- MyOperator, Ozonetel, generic -------------------------------------------------------------------------------------------------------

def test_myoperator_events_build_one_call_but_have_no_audio_to_fetch():
    adapter = adapters.get('myoperator')
    envelope = {'event_id': 'e1', 'session_id': 'S1', 'direction': 'incoming', 'customer_identifier': '9811122233', 'system_identifier': '8069651170'}
    [started] = adapter.parse(hook({**envelope, 'event_type': 'call.initiated', 'timestamp': '2026-12-21T10:00:00Z', 'payload': {}}))
    [answered] = adapter.parse(hook({**envelope, 'event_type': 'call.answered', 'timestamp': '2026-12-21T10:00:08Z', 'payload': {}}))
    [ended] = adapter.parse(hook({**envelope, 'event_type': 'call.end', 'timestamp': '2026-12-21T10:02:00Z',
                                  'payload': {'id': 'P1', 'duration': 112, 'billable': 100, 'recording_filename': 'rec.mp3', 'hangup': {'initiated_by': 'x', 'cause': 'Normal clearing', 'cause_code': '16'}}}))
    assert (started.status, answered.status, ended.status) == ('ringing', 'answered', 'completed') and started.direction == 'inbound'
    assert ended.provider_call_id == 'S1' and ended.alt_ids == ['P1'] and ended.talk_seconds == 100 and ended.recording_ref is None
    assert ended.raw['recording_filename'] == 'rec.mp3'
    [missed] = adapter.parse(hook({**envelope, 'event_type': 'call.end', 'timestamp': '2026-12-21T10:01:00Z', 'payload': {'id': 'P2', 'duration': 30, 'billable': 0}}))
    assert missed.status == 'missed'
    assert adapter.parse(hook({'event_type': 'conversation.started', 'payload': {}})) == [] and adapter.recording_requests({}, {}, {'recording_ref': None}) == []


def test_ozonetel_reads_the_data_field_and_picks_the_customer_by_direction():
    adapter = adapters.get('ozonetel')
    inbound = {'UCID': '1001', 'monitorUCID': 'm1', 'Type': 'Inbound', 'CallerID': '9811122233', 'DialedNumber': '8069651170', 'AgentName': 'Asha', 'AgentPhoneNumber': '9000000001',
               'Status': 'Answered', 'CallDuration': '00:03:10', 'Duration': '00:02:50', 'StartTime': '2026-12-21 10:00:00', 'EndTime': '2026-12-21 10:03:10', 'AudioFile': 'https://rec.example/1.mp3'}
    [event] = adapter.parse(hook({'data': json.dumps(inbound)}))
    assert (event.direction, event.customer_number, event.status, event.talk_seconds, event.duration_seconds) == ('inbound', '+919811122233', 'completed', 170, 190)
    assert event.alt_ids == ['m1'] and event.recording_ref == 'https://rec.example/1.mp3' and event.agent_name == 'Asha'
    [outbound] = adapter.parse(hook({'data': json.dumps({**inbound, 'UCID': '1002', 'Type': 'Manual', 'Status': 'NotAnswered', 'Duration': '00:00:00'})}))
    assert (outbound.direction, outbound.customer_number, outbound.status) == ('outbound', '+918069651170', 'missed')
    assert len(adapter.parse(hook({'data': json.dumps([inbound, {**inbound, 'UCID': '1003'}])}))) == 2


def test_generic_maps_the_persons_own_fields_and_rejects_an_unusable_mapping():
    settings = {'mapping': {'provider_call_id': 'call.uuid', 'direction': 'call.type', 'status': 'call.result', 'customer_number': ['call.client', 'call.phone'],
                            'started_at': 'call.start', 'duration_seconds': 'call.length', 'recording_url': 'files.0.url'},
                'direction_map': {'incoming': 'inbound'}, 'status_map': {'picked up': 'completed'}}
    body = {'call': {'uuid': 'g-1', 'type': 'Incoming', 'result': 'Picked up', 'phone': '09811122233', 'start': '2026-12-21 10:00:00', 'length': '00:02:00'}, 'files': [{'url': 'https://r/1.mp3'}]}
    [event] = adapters.get('generic').parse(hook(body, settings=settings))
    assert (event.provider_call_id, event.direction, event.status, event.customer_number, event.duration_seconds) == ('g-1', 'inbound', 'completed', '+919811122233', 120)
    assert event.recording_ref == 'https://r/1.mp3' and event.started_at == datetime(2026, 12, 21, 4, 30, tzinfo=UTC)
    assert adapters.get('generic').parse(hook({}, settings=settings)) == []
    with pytest.raises(base.ProviderError):
        generic.validate_settings({'mapping': {'status': 'x'}})
    with pytest.raises(base.ProviderError, match='Unknown'):
        generic.validate_settings({'mapping': {'provider_call_id': 'id', 'bogus': 'x'}})


# ---- the store ----------------------------------------------------------------------------------------------------------------------

def connection_row(**kw):
    return {'id': 'conn-1', 'owner_id': ORG, 'provider': 'exotel', 'label': 'Exotel', 'timezone': 'Asia/Kolkata', 'default_country': 'IN', **kw}


def fresh_db(**extra):
    return FakeDB(phone_connections=[connection_row()], phone_calls=[],
                  contacts=[{'id': 'ct-1', 'owner_id': ORG, 'phone': '+91 98765 43210'}, {'id': 'ct-2', 'owner_id': ORG, 'phone': '98111-22233'},
                            {'id': 'ct-3', 'owner_id': 'other-org', 'phone': '+91 98765 43210'}], interactions=[], **extra)


def event(**kw):
    return common.CallEvent(provider_call_id=kw.pop('provider_call_id', 'p-1'), **kw)


def test_pieces_of_one_call_merge_find_the_contact_and_log_one_timeline_line():
    db, conn = fresh_db(), connection_row()
    store.apply_event(db, conn, event(event='start', status='ringing', direction='inbound', customer_number='+919876543210', started_at=datetime(2026, 12, 21, 4, 30, tzinfo=UTC)))
    store.apply_event(db, conn, event(event='answer', status='answered', answered_at=datetime(2026, 12, 21, 4, 30, 9, tzinfo=UTC)))
    store.apply_event(db, conn, event(event='end', status='completed', ended_at=datetime(2026, 12, 21, 4, 33, tzinfo=UTC), duration_seconds=180, talk_seconds=171,
                                      recording_ref='https://r/1.mp3'))
    store.apply_event(db, conn, event(event='end', status='completed', ended_at=datetime(2026, 12, 21, 4, 33, tzinfo=UTC), duration_seconds=180, talk_seconds=171))
    assert len(db.tables['phone_calls']) == 1
    stored = db.tables['phone_calls'][0]
    assert stored['contact_id'] == 'ct-1' and stored['status'] == 'completed' and stored['talk_seconds'] == 171
    assert (stored['recording_state'], stored['transcript_state']) == ('available', 'waiting')
    assert [i['content'] for i in db.tables['interactions']] == ['Incoming call, answered, 2 min 51 s (Exotel)']
    assert db.tables['interactions'][0]['contact_id'] == 'ct-1' and db.tables['interactions'][0]['type'] == 'call'


def test_a_late_ringing_event_never_undoes_an_ended_call():
    db, conn = fresh_db(), connection_row()
    store.apply_event(db, conn, event(status='completed', ended_at=datetime(2026, 12, 21, 4, 33, tzinfo=UTC)))
    store.apply_event(db, conn, event(status='ringing', event='start'))
    assert db.tables['phone_calls'][0]['status'] == 'completed'


def test_a_click_to_call_row_is_found_by_its_reference_and_by_the_providers_other_ids():
    db, conn = fresh_db(), connection_row()
    db.table('phone_calls').insert({'owner_id': ORG, 'connection_id': 'conn-1', 'provider_call_id': 'REF-1', 'ref': 'abc', 'direction': 'outbound', 'customer_number': '+919811122233',
                                    'contact_id': 'ct-2', 'status': 'ringing'}).execute()
    store.apply_event(db, conn, event(provider_call_id='sid-9', ref='abc', status='completed', talk_seconds=90, ended_at=datetime(2026, 12, 21, 4, 33, tzinfo=UTC)))
    assert len(db.tables['phone_calls']) == 1 and 'sid-9' in db.tables['phone_calls'][0]['alt_ids'] and db.tables['phone_calls'][0]['status'] == 'completed'
    store.apply_event(db, conn, event(provider_call_id='sid-9', recording_ref='https://r/2.mp3'))
    assert len(db.tables['phone_calls']) == 1 and db.tables['phone_calls'][0]['recording_state'] == 'available'


def test_short_calls_are_not_transcribed_and_provider_recordings_without_a_link_are_marked_unavailable():
    db, conn = fresh_db(), connection_row()
    store.apply_event(db, conn, event(provider_call_id='short', status='completed', talk_seconds=6, recording_ref='https://r/s.mp3'))
    store.apply_event(db, conn, event(provider_call_id='nolink', status='completed', talk_seconds=100, raw={'recording_filename': 'x.mp3'}))
    by_id = {r['provider_call_id']: r for r in db.tables['phone_calls']}
    assert by_id['short']['transcript_state'] == 'skipped' and by_id['nolink']['recording_state'] == 'unavailable' and by_id['nolink']['transcript_state'] == 'none'


def test_a_number_that_matches_two_contacts_is_not_guessed():
    db = fresh_db()
    db.table('contacts').insert({'owner_id': ORG, 'phone': '09811122233'}).execute()
    assert store.find_contact(db, ORG, '+919811122233') is None
    assert store.find_contact(db, ORG, '+919876543210') == 'ct-1' and store.find_contact(db, ORG, '123') is None


# ---- the routes ---------------------------------------------------------------------------------------------------------------------

@pytest.fixture
def api(monkeypatch):
    db = fresh_db()
    db.tables['org_members'] = []
    monkeypatch.setattr(raptor_auth, 'get_service_client', lambda: db)
    monkeypatch.setattr(raptor_auth, '_billing_user_id', lambda user_id, require_owner=False: ORG)
    monkeypatch.setattr(raptor_auth, 'require_feature', lambda user_id, feature, message='': None)
    monkeypatch.setenv('TELEPHONY_PUBLIC_URL', 'https://srv.example')
    app = FastAPI()
    app.include_router(telephony_router.router, prefix='/api/raptor/telephony')
    app.dependency_overrides[telephony_router.get_current_user] = lambda: 'user-1'
    return TestClient(app), db


def connect(client, provider='exotel', **kw):
    body = {'provider': provider, 'label': 'Main', 'credentials': {'account_sid': 'acme', 'api_key': 'k', 'api_token': 't'}, 'caller_id': '08069651170', 'agent_number': '9000000001', **kw}
    res = client.post('/api/raptor/telephony/connections', json=body)
    assert res.status_code == 200, res.text
    return res.json()


def test_the_provider_list_says_what_each_needs_and_what_it_can_do(api):
    client, _ = api
    data = client.get('/api/raptor/telephony/providers').json()
    names = {p['name']: p for p in data['providers']}
    assert data['ready'] is True and set(names) == {'tata_smartflo', 'exotel', 'twilio', 'myoperator', 'ozonetel', 'generic'}
    assert names['exotel']['click_to_call'] and names['tata_smartflo']['click_to_call'] and names['twilio']['click_to_call']
    assert not names['myoperator']['click_to_call'] and not names['myoperator']['recordings'] and names['ozonetel']['recordings'] and not names['ozonetel']['click_to_call']
    assert '{url}' in names['exotel']['setup_steps'] and all(p['verified_against'] == 'documentation only' for p in names.values())


def test_a_connection_is_saved_encrypted_and_its_keys_are_never_returned(api):
    client, db = api
    made = connect(client)
    assert made['hook_url'] == f"https://srv.example/api/raptor/telephony/hook/{made['id']}/{vault.hook_token(made['id'])}" and made['agent_number'] == '+919000000001'
    assert 'credentials' not in made and 'api_token' not in json.dumps(made)
    stored = db.tables['phone_connection_secrets'][0]['credentials_enc']
    assert 'acme' not in stored and vault.decrypt(stored)['api_token'] == 't'
    listed = client.get('/api/raptor/telephony/connections').json()
    mine = next(c for c in listed['connections'] if c['id'] == made['id'])
    assert listed['can_manage'] and mine['has_credentials'] and 'api_token' not in json.dumps(listed)
    updated = client.put(f"/api/raptor/telephony/connections/{made['id']}", json={'label': 'Renamed', 'credentials': {'account_sid': 'acme', 'api_key': 'k2'}}).json()
    assert updated['label'] == 'Renamed'
    assert vault.decrypt(db.tables['phone_connection_secrets'][0]['credentials_enc']) == {'account_sid': 'acme', 'api_key': 'k2', 'api_token': 't'}
    assert client.delete(f"/api/raptor/telephony/connections/{made['id']}").json() == {'removed': True} and db.tables['phone_connection_secrets'] == []


def test_missing_keys_and_unknown_providers_are_refused(api):
    client, db = api
    assert client.post('/api/raptor/telephony/connections', json={'provider': 'exotel', 'credentials': {'account_sid': 'a'}}).status_code == 400
    assert client.post('/api/raptor/telephony/connections', json={'provider': 'nonsense', 'credentials': {}}).status_code == 400
    assert client.post('/api/raptor/telephony/connections', json={'provider': 'tata_smartflo', 'credentials': {'email': 'a@b.com'}}).status_code == 400
    assert client.post('/api/raptor/telephony/connections', json={'provider': 'generic', 'settings': {'mapping': {}}}).status_code == 400
    assert db.tables['phone_connections'] == [connection_row()]


def test_only_an_owner_or_admin_manages_connections(api):
    client, db = api
    db.tables['org_members'] = [{'user_id': 'user-1', 'is_owner': False, 'is_admin': False}]
    assert client.post('/api/raptor/telephony/connections', json={'provider': 'exotel', 'credentials': {'account_sid': 'a', 'api_key': 'k', 'api_token': 't'}}).status_code == 403
    assert client.get('/api/raptor/telephony/connections').json()['can_manage'] is False


def test_the_webhook_needs_the_secret_in_the_address_and_files_the_call(api):
    client, db = api
    made = connect(client)
    base_url = f"/api/raptor/telephony/hook/{made['id']}"
    assert client.post(f"{base_url}/wrong-token", json={'CallSid': 'x'}).status_code == 404
    token = vault.hook_token(made['id'])
    res = client.post(f"{base_url}/{token}", json={'CallSid': 'ex-5', 'Status': 'completed', 'From': '+919811122233', 'To': '+918069651170', 'Direction': 'inbound',
                                                   'ConversationDuration': '60', 'Duration': '75', 'RecordingUrl': 'https://rec/5.mp3', 'EventType': 'terminal'})
    assert res.json() == {'ok': True, 'filed': 1}
    call = next(r for r in db.tables['phone_calls'] if r['provider_call_id'] == 'ex-5')
    assert call['contact_id'] == 'ct-2' and call['transcript_state'] == 'waiting'
    assert next(r for r in db.tables['phone_connections'] if r['id'] == made['id'])['last_event_at'] is not None
    assert client.post(f"{base_url}/{token}", data={'CallSid': 'ex-6', 'Status': 'no-answer', 'From': '9811122233', 'To': '8069651170', 'Direction': 'inbound'}).json()['filed'] == 1
    assert client.get(f"{base_url}/{token}?CallSid=ex-7&Status=busy&From=9811122233&To=1&Direction=inbound").json()['filed'] == 1
    assert client.post(f"{base_url}/{token}", content=b'\x00\x01 not a message', headers={'content-type': 'text/plain'}).json() == {'ok': True, 'filed': 0}


def test_a_twilio_webhook_must_carry_a_valid_signature(api):
    client, db = api
    made = connect(client, 'twilio', credentials={'account_sid': 'ACx', 'auth_token': 'tok'}, caller_id='+918069651170')
    token = vault.hook_token(made['id'])
    path = f"/api/raptor/telephony/hook/{made['id']}/{token}"
    params = {'CallSid': 'CA7', 'CallStatus': 'completed', 'Direction': 'inbound', 'From': '+919811122233', 'To': '+918069651170', 'CallDuration': '90'}
    assert client.post(path, data=params).status_code == 401
    good = twilio.signature(f"https://srv.example{path}", params, 'tok')
    assert client.post(path, data=params, headers={'X-Twilio-Signature': good}).json()['filed'] == 1
    assert client.post(path, data={**params, 'CallDuration': '1'}, headers={'X-Twilio-Signature': good}).status_code == 401


def test_click_to_call_starts_the_call_and_files_a_ringing_row_tied_to_the_contact(api, monkeypatch):
    client, db = api
    made = connect(client)
    monkeypatch.setattr(adapters.exotel, 'http', lambda *a, **k: Reply(200, {'Call': {'Sid': 'ex-new'}}))
    res = client.post('/api/raptor/telephony/click-to-call', json={'contact_id': 'ct-1'})
    assert res.status_code == 200, res.text
    call = res.json()['call']
    assert (call['provider_call_id'], call['status'], call['direction'], call['customer_number'], call['contact_id']) == ('ex-new', 'ringing', 'outbound', '+919876543210', 'ct-1')
    assert call['agent_number'] == '+919000000001' and call['ref']
    token = vault.hook_token(made['id'])
    client.post(f"/api/raptor/telephony/hook/{made['id']}/{token}", json={'CallSid': 'ex-new', 'Status': 'completed', 'From': '+919000000001', 'To': '+919876543210', 'Direction': 'outbound-api',
                                                                          'ConversationDuration': '120', 'Duration': '140', 'CustomField': f"raptor:{call['ref']}", 'EventType': 'terminal'})
    assert len(db.tables['phone_calls']) == 1 and db.tables['phone_calls'][0]['status'] == 'completed'
    assert db.tables['interactions'][-1]['content'].startswith('Outgoing call, answered, 2 min 00 s')


def test_click_to_call_explains_what_is_missing(api, monkeypatch):
    client, _ = api
    assert client.post('/api/raptor/telephony/click-to-call', json={'number': '9811122233'}).status_code == 400
    connect(client, 'ozonetel', credentials={})
    assert 'Tata Smartflo, Exotel or Twilio' in client.post('/api/raptor/telephony/click-to-call', json={'number': '9811122233'}).json()['detail']
    connect(client, 'exotel', agent_number=None)
    assert 'YOUR phone' in client.post('/api/raptor/telephony/click-to-call', json={'number': '9811122233'}).json()['detail']
    assert client.post('/api/raptor/telephony/click-to-call', json={'number': '12', 'agent_number': '9000000001'}).status_code == 400
    monkeypatch.setattr(adapters.exotel, 'http', lambda *a, **k: Reply(400, {'RestException': {'Message': 'Invalid number'}}))
    res = client.post('/api/raptor/telephony/click-to-call', json={'number': '9811122233', 'agent_number': '9000000001'})
    assert res.status_code == 502 and 'Invalid number' in res.json()['detail']


def test_the_recording_is_fetched_with_the_keys_passed_through_and_never_stored(api, monkeypatch):
    client, db = api
    made = connect(client)
    token = vault.hook_token(made['id'])
    client.post(f"/api/raptor/telephony/hook/{made['id']}/{token}", json={'CallSid': 'ex-a', 'Status': 'completed', 'From': '9811122233', 'To': '1', 'Direction': 'inbound',
                                                                          'ConversationDuration': '60', 'RecordingUrl': 'https://rec.exotel.com/a.mp3', 'EventType': 'terminal'})
    call_id = db.tables['phone_calls'][0]['id']
    asked = []

    class Audio:
        def __init__(self, code): self.status_code, self.headers = code, {'Content-Type': 'audio/mpeg', 'Content-Length': '10'}
        def iter_content(self, n): return iter([b'ID3-audio!!'[:10]])
        def close(self): pass

    def fake(method, url, **kw):
        asked.append((url, kw.get('auth')))
        return Audio(200 if kw.get('auth') else 403)
    monkeypatch.setattr(telephony_router, 'http', fake)
    res = client.get(f"/api/raptor/telephony/calls/{call_id}/audio")
    assert res.status_code == 200 and res.content == b'ID3-audio!' and asked[0][0] == 'https://rec.exotel.com/a.mp3'
    assert any(auth == ('k', 't') for _, auth in asked)
    monkeypatch.setattr(telephony_router, 'http', lambda *a, **k: Audio(404))
    assert client.get(f"/api/raptor/telephony/calls/{call_id}/audio").status_code == 502
    db.tables['phone_calls'][0]['owner_id'] = 'someone-else'
    assert client.get(f"/api/raptor/telephony/calls/{call_id}/audio").status_code == 404


def test_the_call_list_hides_provider_internals_and_can_filter_by_contact(api):
    client, db = api
    made = connect(client)
    token = vault.hook_token(made['id'])
    for sid, number in (('c1', '9876543210'), ('c2', '9811122233')):
        client.post(f"/api/raptor/telephony/hook/{made['id']}/{token}", json={'CallSid': sid, 'Status': 'completed', 'From': number, 'To': '1', 'Direction': 'inbound',
                                                                              'ConversationDuration': '60', 'RecordingUrl': 'https://rec/x.mp3', 'EventType': 'terminal'})
    everything = client.get('/api/raptor/telephony/calls').json()['calls']
    assert len(everything) == 2 and all('recording_ref' not in c and 'raw' not in c for c in everything)
    assert [c['provider_call_id'] for c in client.get('/api/raptor/telephony/calls?contact_id=ct-2').json()['calls']] == ['c2']


def test_without_the_server_secret_the_feature_says_it_is_not_set_up(api, monkeypatch):
    client, _ = api
    monkeypatch.delenv('TELEPHONY_KEY_ENCRYPTION_SECRET')
    assert client.get('/api/raptor/telephony/providers').json()['ready'] is False
    assert client.post('/api/raptor/telephony/connections', json={'provider': 'exotel', 'credentials': {}}).status_code == 503
