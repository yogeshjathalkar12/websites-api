"""Generic connector: any provider that can POST call details (JSON or form) to a web address. The person says which field of THEIR provider's message means what;
nothing else is guessed. For providers whose API documentation could not be read (Knowlarity, Servetel, Telecmi, Zoho Voice, Zadarma ...) or that have no fixed format.

settings = {
  "mapping": {                         each value is a field name, or a dotted path into JSON ("call.customer.number"); a list tries each in turn
     "provider_call_id": "call_id",    REQUIRED
     "direction": "type", "status": "result", "customer_number": "client", "agent_number": "agent",
     "agent_name": "agent_name", "started_at": "start", "ended_at": "end", "duration_seconds": "duration", "talk_seconds": "talk_time", "recording_url": "recording"},
  "direction_map": {"incoming": "inbound", "outgoing": "outbound"},       provider word -> inbound | outbound (words containing "in" / "out" are guessed if not listed)
  "status_map": {"answered": "completed", "no answer": "missed"}          provider word -> completed | missed | answered | ringing | busy | failed
}
Times: ISO 8601, 'YYYY-MM-DD HH:MM:SS', 'DD-MM-YYYY HH:MM:SS' or epoch, read in the connection's time zone. Durations: seconds or HH:MM:SS.
"""
from raptor.telephony import common as c
from raptor.telephony.adapters.base import Adapter, ProviderError, field_spec

FIELDS = ('provider_call_id', 'direction', 'status', 'customer_number', 'agent_number', 'agent_name', 'started_at', 'ended_at', 'duration_seconds', 'talk_seconds', 'recording_url')


def dig(data, path):
    """Value at a dotted path (a.b.0.c) in nested dicts and lists, or None."""
    current = data
    for part in str(path).split('.'):
        if isinstance(current, dict):
            lowered = {str(k).lower(): v for k, v in current.items()}
            current = lowered.get(part.lower())
        elif isinstance(current, list) and part.isdigit() and int(part) < len(current):
            current = current[int(part)]
        else:
            return None
        if current is None:
            return None
    return current


def validate_settings(settings: dict) -> dict:
    mapping = (settings or {}).get('mapping')
    if not isinstance(mapping, dict) or not c.clean(mapping.get('provider_call_id')):
        raise ProviderError("Say which field of your provider's message holds the call's id (mapping.provider_call_id).")
    unknown = [k for k in mapping if k not in FIELDS]
    if unknown:
        raise ProviderError("Unknown mapping field: " + ', '.join(unknown))
    return settings


class Generic(Adapter):
    name = 'generic'
    label = 'Other provider (map your own fields)'
    summary = 'Any provider that can send call details to a web address. You say which field is which.'
    supports_recording = True
    setting_fields = [field_spec('mapping', 'Field mapping (JSON)', help='See the example on this page.')]
    setup_steps = "In your provider's webhook / callback settings, set the URL to {url} and choose the call-end event. Then map its fields (below) and make a test call."

    def _pick(self, data, mapping, key):
        spec = mapping.get(key)
        for path in (spec if isinstance(spec, list) else [spec]):
            if path:
                value = dig(data, path)
                if value not in (None, ''):
                    return value
        return None

    def parse(self, hook) -> list:
        settings = hook.settings or {}
        mapping = settings.get('mapping') or {}
        data = hook.body
        provider_id = c.clean(self._pick(data, mapping, 'provider_call_id'))
        if not provider_id:
            return []
        word = lambda value: c.clean(value).lower()
        direction_raw = word(self._pick(data, mapping, 'direction'))
        direction_map = {word(k): v for k, v in (settings.get('direction_map') or {}).items()}
        direction = direction_map.get(direction_raw) or ('inbound' if direction_raw.startswith(('in', 'rec')) else ('outbound' if direction_raw.startswith(('out', 'dial', 'click', 'c2c')) else None))
        status_map = {word(k): v for k, v in (settings.get('status_map') or {}).items()}
        status_raw = word(self._pick(data, mapping, 'status'))
        status = status_map.get(status_raw)
        if status not in c.STATUSES:
            status = ('completed' if 'answer' in status_raw and 'not' not in status_raw and 'un' not in status_raw else ('missed' if any(w in status_raw for w in ('miss', 'no answer', 'noanswer', 'not answered', 'not_answered', 'unanswered')) else None))
        talk = c.seconds(self._pick(data, mapping, 'talk_seconds'))
        duration = c.seconds(self._pick(data, mapping, 'duration_seconds'))
        started, ended = c.parse_time(self._pick(data, mapping, 'started_at'), hook.timezone), c.parse_time(self._pick(data, mapping, 'ended_at'), hook.timezone)
        if status is None and (talk is not None or duration is not None):
            status = c.status_from_duration(False, talk if talk is not None else duration)
        recording = c.clean(self._pick(data, mapping, 'recording_url'))
        return [c.CallEvent(
            provider_call_id=provider_id, event='end' if (ended or status in ('completed', 'missed')) else 'update', direction=direction, status=status,
            customer_number=c.normalize_number(self._pick(data, mapping, 'customer_number'), hook.default_country) or None,
            agent_number=c.normalize_number(self._pick(data, mapping, 'agent_number'), hook.default_country) or None,
            agent_name=c.clean(self._pick(data, mapping, 'agent_name')) or None, started_at=started, ended_at=ended,
            duration_seconds=duration, talk_seconds=talk, recording_ref=recording or None, raw=data if isinstance(data, dict) else {})]

    def recording_requests(self, credentials, settings, call) -> list:
        url = c.clean(call.get('recording_ref'))
        return [{'url': url, 'auth': None, 'headers': {}, 'params': {}}] if url.startswith('http') else []

    def test(self, credentials, settings) -> dict:
        validate_settings(settings)
        return {'ok': True, 'detail': 'The mapping is valid. Make a test call and look for it in the call list.'}
