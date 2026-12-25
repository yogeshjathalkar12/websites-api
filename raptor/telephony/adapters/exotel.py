"""Exotel (developer.exotel.com), written from its public documentation of 2026-12-21; NEVER run against a real account.

  Host              api.exotel.com (Singapore) or api.in.exotel.com (Mumbai, for India-based accounts): a setting
  Auth              HTTP Basic api_key:api_token; the account sid is in the address
  Click to call     POST /v1/Accounts/{sid}/Calls/connect (form): From (rung first: the agent), To (the customer), CallerId (an ExoPhone), Record, RecordingChannels,
                    RecordingFormat, StatusCallback, StatusCallbackEvents, StatusCallbackContentType, CustomField (max 128). Answer: JSON, Call.Sid
  Status callback   CallSid, Status (completed|failed|busy|no-answer), RecordingUrl, DateUpdated always; with StatusCallbackEvents also EventType, From, To, Direction
                    (inbound|outbound-dial|outbound-api), StartTime, EndTime, ConversationDuration, CustomField, Legs[]. Not signed. Fires only if a StatusCallback is set:
                    for INBOUND calls that is the Passthru applet in the call flow
  Call details      GET /v1/Accounts/{sid}/Calls/{CallSid}.json?details=true -> Call.RecordingUrl, Duration ...
  Recordings        RecordingUrl is an mp3. Public or authenticated and expiry are not documented (a pre-signed variant lasts 5 to 60 minutes): tried with the keys, then without
  Uncertain         the documentation shows both .../Calls/connect and .../Calls/connect.json
"""
from urllib.parse import urlparse

from raptor.telephony import common as c
from raptor.telephony.adapters.base import Adapter, ProviderError, field_spec, http, need


class Exotel(Adapter):
    name = 'exotel'
    supports_live = True           # the Stream applet, added by the person to their own call flow
    label = 'Exotel'
    summary = 'Click-to-call (rings the agent, then the customer), call log with dual-channel recordings.'
    supports_click_to_call = True
    supports_recording = True
    credential_fields = [
        field_spec('account_sid', 'Account SID', help='Exotel dashboard > API settings.'),
        field_spec('api_key', 'API key'),
        field_spec('api_token', 'API token', secret=True),
    ]
    setting_fields = [field_spec('host', 'API host', required=False, help='api.exotel.com, or api.in.exotel.com for an India-based account. Empty = api.exotel.com.')]
    setup_steps = ("Outgoing calls started from Raptor already tell Raptor how they went; nothing to set up.\n"
                   "Incoming calls (and calls your agents dial themselves): in your Exotel call flow add a Passthru applet at the END of the flow and set its URL to: {url}\n"
                   "(Exotel sends the call details to that address when the call ends.) Turn on call recording in the flow.\n"
                   "Put your ExoPhone (the number Exotel gave you) in \"Caller ID\" on this connection: it is the number the customer sees on outgoing calls.")

    def _base(self, credentials, settings) -> str:
        sid, = need(credentials, 'account_sid')
        host = ((settings or {}).get('host') or 'api.exotel.com').strip().replace('https://', '').rstrip('/')
        return f"https://{host}/v1/Accounts/{sid}"

    def _auth(self, credentials):
        key, token = need(credentials, 'api_key', 'api_token')
        return (key, token)

    # ---- webhook -----------------------------------------------------------------------------------------------------------------
    def parse(self, hook) -> list:
        d = hook.body
        sid = c.clean(c.first(d, 'CallSid', 'Sid'))
        if not sid:
            return []
        direction_text = c.clean(c.first(d, 'Direction')).lower()
        outbound = direction_text.startswith('outbound')
        from_n, to_n = c.first(d, 'From'), c.first(d, 'To')
        customer = to_n if outbound else from_n
        agent = from_n if outbound else None
        status_text = c.clean(c.first(d, 'Status', 'CallStatus')).lower()
        event_type = c.clean(c.first(d, 'EventType')).lower()
        talk = c.seconds(c.first(d, 'ConversationDuration'))
        duration = c.seconds(c.first(d, 'Duration'))
        tz = hook.timezone
        started, ended = c.parse_time(c.first(d, 'StartTime'), tz), c.parse_time(c.first(d, 'EndTime'), tz)
        if started and ended and duration is None:
            duration = max(int((ended - started).total_seconds()), 0)
        if status_text == 'completed':
            status = c.status_from_duration(False, talk if talk is not None else duration)
        else:
            status = {'no-answer': 'missed', 'busy': 'busy', 'failed': 'failed', 'canceled': 'missed', 'queued': 'ringing',
                      'ringing': 'ringing', 'in-progress': 'answered'}.get(status_text, 'answered' if event_type == 'answered' else None)
        custom = c.clean(c.first(d, 'CustomField'))
        ref = custom.split('raptor:', 1)[1] if custom.startswith('raptor:') else None
        is_end = status in ('completed', 'missed', 'busy', 'failed') or event_type == 'terminal'
        return [c.CallEvent(
            provider_call_id=sid, ref=ref, event='end' if is_end else ('answer' if status == 'answered' else 'start'), direction='outbound' if outbound else 'inbound',
            status=status, customer_number=c.normalize_number(customer, hook.default_country) or None,
            agent_number=c.normalize_number(agent, hook.default_country) or None, started_at=started, ended_at=ended if is_end else None,
            duration_seconds=duration, talk_seconds=talk, recording_ref=c.clean(c.first(d, 'RecordingUrl')) or None, raw=dict(d))]

    # ---- API -----------------------------------------------------------------------------------------------------------------------
    def click_to_call(self, credentials, settings, agent_number, customer_number, caller_id, ref, hook_url) -> dict:
        if not caller_id:
            raise ProviderError("Enter your ExoPhone as the Caller ID of this connection first.")
        form = {'From': agent_number, 'To': customer_number, 'CallerId': caller_id, 'Record': 'true', 'RecordingChannels': 'dual', 'RecordingFormat': 'mp3',
                'StatusCallback': hook_url, 'StatusCallbackEvents[0]': 'terminal', 'StatusCallbackEvents[1]': 'answered',
                'StatusCallbackContentType': 'application/json', 'CustomField': f"raptor:{ref}"[:128]}
        res = http('POST', self._base(credentials, settings) + '/Calls/connect.json', data=form, auth=self._auth(credentials))
        try:
            data = res.json()
        except ValueError:
            raise ProviderError(f"Exotel answered in a way Raptor could not read (HTTP {res.status_code}).")
        call = (data or {}).get('Call') or {}
        if res.status_code >= 400 or not call.get('Sid'):
            message = ((data or {}).get('RestException') or {}).get('Message') or f'HTTP {res.status_code}'
            raise ProviderError("Exotel did not start the call: " + str(message))
        return {'provider_call_id': str(call['Sid'])}

    def recording_requests(self, credentials, settings, call) -> list:
        url = c.clean(call.get('recording_ref'))
        if not url.startswith('http'):
            return []
        plain = {'url': url, 'auth': None, 'headers': {}, 'params': {}}
        host = (urlparse(url).hostname or '').lower()
        if not (host.endswith('.exotel.com') or host.endswith('.exotel.in')):
            return [plain]                          # the keys are only ever sent to Exotel itself
        return [{'url': url, 'auth': self._auth(credentials), 'headers': {}, 'params': {}}, plain]

    def lookup_recording(self, credentials, settings, call):
        res = http('GET', f"{self._base(credentials, settings)}/Calls/{call.get('provider_call_id')}.json", params={'details': 'true'}, auth=self._auth(credentials))
        if res.status_code != 200:
            return None
        try:
            return c.clean(((res.json() or {}).get('Call') or {}).get('RecordingUrl')) or None
        except ValueError:
            return None

    def test(self, credentials, settings) -> dict:
        res = http('GET', self._base(credentials, settings) + '/Calls.json', params={'PageSize': 1}, auth=self._auth(credentials))
        if res.status_code == 200:
            return {'ok': True, 'detail': 'Exotel accepted these keys.'}
        if res.status_code in (401, 403):
            return {'ok': False, 'detail': 'Exotel refused the keys. Check the account SID, API key and token, and the API host (api.exotel.com or api.in.exotel.com).'}
        return {'ok': False, 'detail': f'Exotel answered HTTP {res.status_code}.'}
