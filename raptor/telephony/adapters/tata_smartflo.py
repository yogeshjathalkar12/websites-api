"""Tata Tele Business Smartflo (docs.smartflo.tatatelebusiness.com), written from its public documentation of 2026-12-21; NEVER run against a real account.

  API host          https://api-smartflo.tatateleservices.com  (the documentation site is a different host)
  Auth              Authorization: Bearer <token>. A token from Smartflo's API Tokens screen, or one made with POST /v1/auth/login {email, password} (valid 60 minutes)
  Click to call     POST /v1/click_to_call {agent_number, destination_number, caller_id?, async: 1, call_timeout?, custom_identifier?} -> {success, message, ref_id}
                    asynchronous: success only means accepted; progress arrives by webhook carrying the same ref_id
  Call records      GET /v1/call/records?call_id=... -> results[] with recording_url, call_duration, answered_seconds, direction, status ...
  Webhooks          off until Tata's support enables them; API Connect > Webhook > Add Webhook. The payload variables are $call_id, $ref_id, $uuid, $call_status,
                    $direction, $customer_number, $caller_id_number, $call_to_number, $answered_agent_number, $start_stamp, $end_stamp, $billsec, $duration, $recording_url ...
                    No signature is documented; Smartflo can add custom headers, and (2026) AES-256-GCM encryption of webhook bodies (NOT supported here: see docs/PHONE_PROVIDERS.md)
  Not documented   whether recording_url needs the Bearer token or expires: recording_requests() tries without it first, then with it
"""
import hashlib
import time

from raptor.telephony import common as c
from raptor.telephony.adapters.base import Adapter, ProviderError, field_spec, http, need

HOST = 'https://api-smartflo.tatateleservices.com'
_tokens = {}


class TataSmartflo(Adapter):
    name = 'tata_smartflo'
    label = 'Tata Tele Business (Smartflo)'
    summary = 'Click-to-call, call log with recordings, inbound and outbound.'
    supports_click_to_call = True
    supports_recording = True
    credential_fields = [
        field_spec('api_token', 'API token', secret=True, required=False, help='Smartflo > API Connect > API Tokens. Use this, or the login below.'),
        field_spec('email', 'Smartflo login email', required=False, help='Only if you have no API token: Raptor signs in for a 60-minute token when needed.'),
        field_spec('password', 'Smartflo password', secret=True, required=False),
    ]
    setting_fields = [field_spec('api_host', 'API address', required=False, help=f'Leave empty for {HOST}.')]
    setup_steps = ("1. Ask Tata Cloud Telephony support to switch webhooks on for your Smartflo account (they are off by default).\n"
                   "2. Smartflo > API Connect > Webhook > Add Webhook. Request: POST. Content-Type: application/json. URL: {url}\n"
                   "3. Make two webhooks: Trigger \"Call hangup (Missed or Answered) (updated)\" for Inbound and for Outbound (Click to Call and Dialer). Include these fields: "
                   "call_id, ref_id, uuid, direction, call_status, call_connected, customer_number, caller_id_number, call_to_number, answered_agent_number, answered_agent_name, "
                   "start_stamp, answer_stamp, end_stamp, billsec, duration, recording_url.\n"
                   "4. Time zone: IST (Raptor reads times in the zone set on this connection).")

    # ---- webhook -----------------------------------------------------------------------------------------------------------------
    def parse(self, hook) -> list:
        d = dict(hook.body.get('data') if isinstance(hook.body.get('data'), dict) else hook.body)
        g = lambda *names: c.first(d, *names, prefix_dollar=True)
        call_id, ref_id, uuid = c.clean(g('call_id')), c.clean(g('ref_id')), c.clean(g('uuid'))
        ids = [i for i in (ref_id, call_id, uuid) if i]
        if not ids:
            return []
        direction_text = c.clean(g('direction', 'call_type')).lower()
        status_text = c.clean(g('call_status')).lower()
        outbound = any(w in direction_text for w in ('out', 'click', 'dial', 'broadcast', 'c2c')) or 'customer' in status_text
        customer = g('customer_number_with_prefix', 'customer_no_with_prefix', 'customer_number')
        if not customer:
            customer = g('call_to_number') if outbound else g('caller_id_number')
        agent = g('answered_agent_number', 'answer_agent_number', 'agent_number')
        tz = hook.timezone
        started = c.parse_time(g('start_stamp'), tz) or c.join_date_time(g('start_date'), g('start_time'), tz)
        answered_at = c.parse_time(g('answer_stamp'), tz)
        ended = c.parse_time(g('end_stamp'), tz) or c.join_date_time(g('end_date'), g('end_time'), tz)
        billsec, duration = c.seconds(g('billsec')), c.seconds(g('duration'))
        connected = c.clean(g('call_connected')) == '1' or 'answered' in status_text
        is_end = bool(ended) or billsec is not None or 'hangup' in c.clean(g('trigger', 'event')).lower()
        if is_end:
            status = c.status_from_duration(connected, billsec)
        else:
            status = 'answered' if connected else 'ringing'
        recording = g('recording_url')
        return [c.CallEvent(
            provider_call_id=ids[0], alt_ids=ids[1:], event='end' if is_end else ('answer' if connected else 'start'), direction='outbound' if outbound else 'inbound',
            status=status, customer_number=c.normalize_number(customer, hook.default_country) or None, agent_number=c.normalize_number(agent, hook.default_country) or None,
            agent_name=c.clean(g('answered_agent_name', 'agent_name')) or None, started_at=started, answered_at=answered_at, ended_at=ended,
            duration_seconds=duration, talk_seconds=billsec, recording_ref=c.clean(recording) or None, raw={k: v for k, v in d.items() if k != 'call_flow'})]

    # ---- API -----------------------------------------------------------------------------------------------------------------------
    def _host(self, settings):
        return (settings or {}).get('api_host', '').strip().rstrip('/') or HOST

    def _token(self, credentials, settings) -> str:
        if str(credentials.get('api_token') or '').strip():
            return credentials['api_token'].strip()
        email, password = need(credentials, 'email', 'password')
        # the password is part of the key: knowing somebody's Smartflo email must not hand out their signed-in token
        key = (self._host(settings), email, hashlib.sha256(str(password).encode()).hexdigest())
        cached = _tokens.get(key)
        if cached and cached[1] > time.time() + 60:
            return cached[0]
        res = http('POST', self._host(settings) + '/v1/auth/login', json={'email': email, 'password': password}, headers={'Accept': 'application/json'})
        data = self._json(res)
        if not data.get('access_token'):
            raise ProviderError("Smartflo refused the login: " + str(data.get('message') or 'check the email and password.'))
        _tokens[key] = (data['access_token'], time.time() + int(data.get('expires_in') or 3600))
        return data['access_token']

    @staticmethod
    def _json(res) -> dict:
        try:
            data = res.json()
        except ValueError:
            raise ProviderError(f"Smartflo answered in a way Raptor could not read (HTTP {res.status_code}).")
        return data if isinstance(data, dict) else {'results': data}

    def _auth(self, credentials, settings) -> dict:
        return {'Authorization': 'Bearer ' + self._token(credentials, settings), 'Accept': 'application/json'}

    def click_to_call(self, credentials, settings, agent_number, customer_number, caller_id, ref, hook_url) -> dict:
        body = {'agent_number': agent_number, 'destination_number': customer_number, 'async': 1, 'call_timeout': 3600,
                'custom_identifier': {'raptor': ''.join(ch for ch in ref if ch.isalnum())[:40]}}
        if caller_id:
            body['caller_id'] = caller_id
        res = http('POST', self._host(settings) + '/v1/click_to_call', json=body, headers={**self._auth(credentials, settings), 'Content-Type': 'application/json'})
        data = self._json(res)
        if res.status_code >= 400 or not data.get('success'):
            raise ProviderError("Smartflo did not start the call: " + str(data.get('message') or f'HTTP {res.status_code}'))
        if not data.get('ref_id'):
            raise ProviderError("Smartflo accepted the call but gave no reference.")
        return {'provider_call_id': str(data['ref_id'])}

    def recording_requests(self, credentials, settings, call) -> list:
        url = c.clean(call.get('recording_ref'))
        if not url.startswith('http'):
            return []
        out = [{'url': url, 'auth': None, 'headers': {}, 'params': {}}]            # the documentation does not say if the link needs the token: try without first
        try:
            out.append({'url': url, 'auth': None, 'headers': self._auth(credentials, settings), 'params': {}})
        except ProviderError:
            pass
        return out

    def lookup_recording(self, credentials, settings, call):
        ids = [call.get('provider_call_id')] + list(call.get('alt_ids') or [])
        for call_id in [i for i in ids if i]:
            res = http('GET', self._host(settings) + '/v1/call/records', params={'call_id': call_id, 'limit': 1, 'page': 1}, headers=self._auth(credentials, settings))
            if res.status_code != 200:
                continue
            rows = (self._json(res).get('results') or [])
            if rows and c.clean(rows[0].get('recording_url')):
                return c.clean(rows[0]['recording_url'])
        return None

    def test(self, credentials, settings) -> dict:
        res = http('GET', self._host(settings) + '/v1/call/records', params={'limit': 1, 'page': 1}, headers=self._auth(credentials, settings))
        if res.status_code == 200:
            return {'ok': True, 'detail': 'Smartflo accepted these keys.'}
        if res.status_code in (401, 403):
            return {'ok': False, 'detail': 'Smartflo refused the token or login. Check it, and that it has not expired (tokens last 1 to 90 days).'}
        return {'ok': False, 'detail': f'Smartflo answered HTTP {res.status_code}.'}
