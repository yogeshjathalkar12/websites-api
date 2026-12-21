"""MyOperator (myoperator.com), webhook v2 only, written from the Help Center articles read on 2026-12-21; NEVER run against a real account.

  Webhooks   Admin Panel > APIs & Webhooks > Webhooks (v2 tab): HTTPS POST, auth None / Basic / API key (a header or query value) and custom headers. Failed deliveries are
             retried for 24 hours. Events (event_type): call.initiated, call.dial_begin, call.answered, call.end, call.summary, call.disposition.
             Envelope: event_id, company_id, event_type, event_sequence, event_version, timestamp, channel, direction (incoming|outgoing), session_id, system_identifier,
             customer_identifier, payload. call.end payload: id, category, status, duration, billable, recording_filename, ref_id, client_ref_id, obd_campaign, legs[],
             and, when the call was answered, hangup {initiated_by, cause, cause_code}
  NOT FOUND  a click-to-call API, a call-log API and a recording download address: the Help Center names only recording_filename. So calls are filed, but their audio
             cannot be fetched and nothing is transcribed. If MyOperator gives you a recording link, use the generic connector and map it.
"""
from raptor.telephony import common as c
from raptor.telephony.adapters.base import Adapter, ProviderError, field_spec, http


class MyOperator(Adapter):
    name = 'myoperator'
    label = 'MyOperator'
    summary = 'Calls are filed on contacts (who, when, how long, answered or missed). No recording download is documented, so nothing is transcribed.'
    credential_fields = []
    setup_steps = ("MyOperator Admin Panel > APIs & Webhooks > Webhooks (v2) > Add: URL {url}, Authentication: None (the address itself is secret), "
                   "and tick the call events: call.initiated, call.answered, call.end.")

    def parse(self, hook) -> list:
        d = hook.body if isinstance(hook.body, dict) else {}
        kind = c.clean(d.get('event_type')).lower()
        if not kind.startswith('call.'):
            return []
        payload = d.get('payload') if isinstance(d.get('payload'), dict) else {}
        session = c.clean(d.get('session_id'))
        call_id = c.clean(payload.get('id'))
        ids = [i for i in (session, call_id) if i]
        if not ids:
            return []
        when = c.parse_time(d.get('timestamp'), hook.timezone)
        direction = 'outbound' if c.clean(d.get('direction')).lower().startswith('out') else 'inbound'
        customer = c.normalize_number(d.get('customer_identifier'), hook.default_country) or None
        event, status = 'update', None
        started = answered_at = ended = None
        duration = talk = None
        if kind == 'call.initiated':
            event, status, started = 'start', 'ringing', when
        elif kind in ('call.answered', 'call.dial_begin'):
            event, status = ('answer', 'answered') if kind == 'call.answered' else ('start', 'ringing')
            answered_at = when if kind == 'call.answered' else None
        elif kind == 'call.end':
            event, ended = 'end', when
            duration = c.seconds(payload.get('duration'))
            talk = c.seconds(payload.get('billable'))
            answered = isinstance(payload.get('hangup'), dict) or (talk or 0) > 0
            status = c.status_from_duration(answered, talk if talk is not None else (duration if answered else 0))
        else:
            return []
        return [c.CallEvent(provider_call_id=ids[0], alt_ids=ids[1:], event=event, direction=direction, status=status, customer_number=customer,
                            started_at=started, answered_at=answered_at, ended_at=ended, duration_seconds=duration, talk_seconds=talk,
                            raw={'event_type': kind, 'category': payload.get('category'), 'recording_filename': payload.get('recording_filename'), 'status': payload.get('status')})]

    def test(self, credentials, settings) -> dict:
        return {'ok': True, 'detail': 'MyOperator has no API to check. Make a test call and look for it in the call list.'}
