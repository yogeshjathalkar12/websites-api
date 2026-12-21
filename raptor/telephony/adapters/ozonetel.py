"""Ozonetel CloudAgent (docs.ozonetel.com), post-call callback only, written from the pages read on 2026-12-21; NEVER run against a real account.

  Callback   CloudAgent POSTs the call summary as form data: one field named `data` holding JSON (an object, or a list for "advanced" callbacks). Set in Admin Settings >
             System Settings > Callback URL (or a campaign's "URL to push"). With "Send callback immediately" off it is sent 5 minutes later and carries the disposition.
  Fields     UCID, monitorUCID, CallID, AgentID, AgentName, AgentPhoneNumber, CallerID, DialedNumber, DID, Type (Inbound|Manual|Progressive|Predictive|Preview|...),
             Status (Answered|NotAnswered), DialStatus, CallDuration (HH:MM:SS), Duration, StartTime, EndTime ("YYYY-MM-DD HH:MM:SS"), AudioFile (the recording address), Disposition
  NOT FOUND  a click-to-call / manual-dial API reference (the docs index has no API section): calls cannot be started from Raptor with Ozonetel. No signature is documented.
  Unknown    whether AudioFile needs a login: it is tried without
"""
import json

from raptor.telephony import common as c
from raptor.telephony.adapters.base import Adapter, ProviderError


class Ozonetel(Adapter):
    name = 'ozonetel'
    label = 'Ozonetel (CloudAgent)'
    summary = 'Call log with recordings (from the post-call callback). Calls cannot be started from Raptor.'
    supports_recording = True
    credential_fields = []
    setup_steps = "CloudAgent Admin Settings > System Settings > Callback URL (or the campaign's \"URL to push\"): {url}. Switch \"Send callback immediately\" off to include the disposition."

    @staticmethod
    def _rows(hook) -> list:
        body = hook.body
        data = body.get('data') if isinstance(body, dict) else None
        if isinstance(data, str):
            try:
                data = json.loads(data)
            except ValueError:
                data = None
        if data is None:
            data = body
        if isinstance(data, dict):
            return [data]
        return [r for r in (data or []) if isinstance(r, dict)]

    def parse(self, hook) -> list:
        events = []
        for d in self._rows(hook):
            ids = [c.clean(c.first(d, 'UCID')), c.clean(c.first(d, 'monitorUCID')), c.clean(c.first(d, 'CallID'))]
            ids = list(dict.fromkeys(i for i in ids if i))
            if not ids:
                continue
            kind = c.clean(c.first(d, 'Type', 'CallType')).lower()
            inbound = 'inbound' in kind
            customer = c.first(d, 'CallerID') if inbound else (c.first(d, 'DialedNumber') or c.first(d, 'CallerID'))
            answered = c.clean(c.first(d, 'Status')).lower() == 'answered' or c.clean(c.first(d, 'DialStatus')).lower() == 'answered'
            talk = c.seconds(c.first(d, 'Duration', 'CallDuration'))
            total = c.seconds(c.first(d, 'CallDuration'))
            events.append(c.CallEvent(
                provider_call_id=ids[0], alt_ids=ids[1:], event='end', direction='inbound' if inbound else 'outbound', status=c.status_from_duration(answered, talk),
                customer_number=c.normalize_number(customer, hook.default_country) or None,
                agent_number=c.normalize_number(c.first(d, 'AgentPhoneNumber'), hook.default_country) or None, agent_name=c.clean(c.first(d, 'AgentName')) or None,
                started_at=c.parse_time(c.first(d, 'StartTime'), hook.timezone), ended_at=c.parse_time(c.first(d, 'EndTime'), hook.timezone),
                duration_seconds=total, talk_seconds=talk, recording_ref=c.clean(c.first(d, 'AudioFile')) or None,
                raw={k: v for k, v in d.items() if k not in ('Apikey',)}))
        return events

    def recording_requests(self, credentials, settings, call) -> list:
        url = c.clean(call.get('recording_ref'))
        return [{'url': url, 'auth': None, 'headers': {}, 'params': {}}] if url.startswith('http') else []

    def test(self, credentials, settings) -> dict:
        return {'ok': True, 'detail': 'Ozonetel has no API to check. Make a test call and look for it in the call list.'}
