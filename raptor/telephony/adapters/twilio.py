"""Twilio (twilio.com/docs/voice), written from its public documentation of 2026-12-21; NEVER run against a real account. (raptor/automation has a separate Twilio
adapter for scripted automated calls; this one files ordinary calls.)

  Click to call     POST https://api.twilio.com/2010-04-01/Accounts/{sid}/Calls.json (form, Basic sid:token): To = the agent, From = your Twilio number, Twiml with a <Dial>
                    to the customer, Record=true, RecordingChannels=dual (first channel = the parent call, second = the child), StatusCallback, RecordingStatusCallback
  Status callback   CallSid, CallStatus, Direction, From, To, CallDuration, Timestamp ... ; recording callback: CallSid, RecordingSid, RecordingUrl, RecordingStatus, RecordingDuration
  Signature         X-Twilio-Signature = base64(HMAC-SHA1(auth token, full URL + each form parameter sorted by name, name+value, no separators))
  Recordings        GET .../Recordings/{RecordingSid}.mp3 with Basic auth (the documentation says an API key sid and secret; the account sid and token are tried too);
                    ?RequestedChannels=2 for the two-channel file, retried with 1 when Twilio answers 400
"""
import base64
import hashlib
import hmac
from xml.sax.saxutils import escape

from raptor.telephony import common as c
from raptor.telephony.adapters.base import Adapter, ProviderError, field_spec, http, need, live_on

API = 'https://api.twilio.com/2010-04-01'


def signature(url: str, params: dict, auth_token: str) -> str:
    """Twilio's request signature for a form POST (also used by tests)."""
    signed = url + ''.join(f"{k}{params[k]}" for k in sorted(params))
    return base64.b64encode(hmac.new(auth_token.encode(), signed.encode(), hashlib.sha1).digest()).decode()


class Twilio(Adapter):
    name = 'twilio'
    supports_live = True
    label = 'Twilio'
    summary = 'Click-to-call with two-channel recordings, inbound and outbound call log.'
    supports_click_to_call = True
    supports_recording = True
    credential_fields = [
        field_spec('account_sid', 'Account SID', help='Twilio console > Account info.'),
        field_spec('auth_token', 'Auth token', secret=True, help='Used to start calls and to check that webhooks really come from Twilio.'),
        field_spec('api_key_sid', 'API key SID', required=False, help='Optional. Twilio asks for an API key to download recordings; the account SID and token are tried otherwise.'),
        field_spec('api_key_secret', 'API key secret', secret=True, required=False),
    ]
    setup_steps = ("Outgoing calls started from Raptor report themselves; nothing to set up.\n"
                   "Incoming calls: Twilio console > Phone Numbers > your number > Voice Configuration > Status callback URL: {url} (HTTP POST), "
                   "and turn on recording for the number or flow.\nPut the Twilio number you call from in \"Caller ID\" on this connection.")

    def _auth(self, credentials):
        sid, token = need(credentials, 'account_sid', 'auth_token')
        return (sid, token)

    def _media_auth(self, credentials):
        if str(credentials.get('api_key_sid') or '').strip() and str(credentials.get('api_key_secret') or '').strip():
            return (credentials['api_key_sid'].strip(), credentials['api_key_secret'].strip())
        return self._auth(credentials)

    # ---- webhook -----------------------------------------------------------------------------------------------------------------
    def verify(self, hook, credentials, public_url: str):
        given = hook.header('X-Twilio-Signature')
        token = str((credentials or {}).get('auth_token') or '')
        if not given or not token:
            return False
        return hmac.compare_digest(signature(public_url, {k: str(v) for k, v in hook.body.items()}, token), given)     # public_url is the full address as Twilio called it

    def parse(self, hook) -> list:
        d = hook.body
        sid = c.clean(c.first(d, 'CallSid'))
        if not sid:
            return []
        ref = c.clean(hook.query.get('ref')) or None
        direction_text = c.clean(c.first(d, 'Direction')).lower()
        outbound = direction_text.startswith('outbound')
        from_n, to_n = c.first(d, 'From', 'Caller'), c.first(d, 'To', 'Called')
        customer = to_n if outbound else from_n
        recording_sid = c.clean(c.first(d, 'RecordingSid'))
        recording_status = c.clean(c.first(d, 'RecordingStatus')).lower()
        call_status = c.clean(c.first(d, 'CallStatus')).lower()
        duration = c.seconds(c.first(d, 'CallDuration', 'Duration'))
        talk = c.seconds(c.first(d, 'RecordingDuration')) if recording_sid else duration
        status = {'queued': 'ringing', 'initiated': 'ringing', 'ringing': 'ringing', 'in-progress': 'answered', 'busy': 'busy', 'failed': 'failed',
                  'no-answer': 'missed', 'canceled': 'missed'}.get(call_status)
        if call_status == 'completed':
            status = c.status_from_duration(False, duration)
        event = 'recording' if recording_sid else ('end' if status in ('completed', 'missed', 'busy', 'failed') else 'start')
        return [c.CallEvent(
            provider_call_id=sid, ref=ref, event=event, direction='outbound' if outbound else 'inbound', status=None if event == 'recording' else status,
            customer_number=None if (outbound and ref) else (c.normalize_number(customer, hook.default_country) or None),    # the parent leg of a click-to-call is the agent's
            agent_number=c.normalize_number(to_n if (outbound and ref) else None, hook.default_country) or None,
            started_at=c.parse_time(c.first(d, 'StartTime'), hook.timezone), ended_at=c.parse_time(c.first(d, 'Timestamp'), 'UTC') if event == 'end' else None,
            duration_seconds=duration, talk_seconds=talk,
            recording_ref=recording_sid if (recording_sid and recording_status in ('', 'completed')) else None, raw=dict(d))]

    # ---- API -----------------------------------------------------------------------------------------------------------------------
    def click_to_call(self, credentials, settings, agent_number, customer_number, caller_id, ref, hook_url) -> dict:
        sid, token = self._auth(credentials)
        if not caller_id:
            raise ProviderError("Enter your Twilio number as the Caller ID of this connection first.")
        callback = f"{hook_url}?ref={ref}"
        stream = ''
        if live_on(settings):                       # the desktop of the person who switched live coaching on hears the call while it happens
            address = hook_url.replace('https://', 'wss://').replace('http://', 'ws://').replace('/hook/', '/stream/')
            stream = (f'<Start><Stream url="{escape(address)}" track="both_tracks"><Parameter name="direction" value="outbound"/>'
                      f'<Parameter name="ref" value="{escape(ref)}"/></Stream></Start>')
        twiml = f'<Response>{stream}<Dial answerOnBridge="true" callerId="{escape(caller_id)}"><Number>{escape(customer_number)}</Number></Dial></Response>'
        form = [('To', agent_number), ('From', caller_id), ('Twiml', twiml), ('Record', 'true'), ('RecordingChannels', 'dual'),
                ('RecordingStatusCallback', callback), ('RecordingStatusCallbackEvent', 'completed'), ('StatusCallback', callback), ('StatusCallbackEvent', 'completed')]
        res = http('POST', f"{API}/Accounts/{sid}/Calls.json", data=form, auth=(sid, token))
        try:
            data = res.json()
        except ValueError:
            raise ProviderError(f"Twilio answered in a way Raptor could not read (HTTP {res.status_code}).")
        if res.status_code >= 400 or not data.get('sid'):
            raise ProviderError("Twilio did not start the call: " + str(data.get('message') or f'HTTP {res.status_code}'))
        return {'provider_call_id': str(data['sid'])}

    def recording_requests(self, credentials, settings, call) -> list:
        recording_sid = c.clean(call.get('recording_ref'))
        if not recording_sid.startswith('RE'):
            return []
        sid = self._auth(credentials)[0]
        url = f"{API}/Accounts/{sid}/Recordings/{recording_sid}.mp3"
        auths = [self._media_auth(credentials)]
        if auths[0] != self._auth(credentials):
            auths.append(self._auth(credentials))
        return [{'url': url, 'auth': a, 'headers': {}, 'params': {'RequestedChannels': channels}} for channels in (2, 1) for a in auths]

    def test(self, credentials, settings) -> dict:
        sid, token = self._auth(credentials)
        res = http('GET', f"{API}/Accounts/{sid}.json", auth=(sid, token))
        if res.status_code == 200:
            return {'ok': True, 'detail': 'Twilio accepted these keys.'}
        if res.status_code in (401, 403):
            return {'ok': False, 'detail': 'Twilio refused the account SID or auth token.'}
        return {'ok': False, 'detail': f'Twilio answered HTTP {res.status_code}.'}
