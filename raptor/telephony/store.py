"""store.py: files a CallEvent. One call arrives in pieces (started, answered, ended, recording ready) and under more than one id, so an event is merged into the row
it belongs to, found by any of its ids or by Raptor's own reference. Then the contact is matched by phone number and, when the call is over, one line goes on
the contact's timeline. `db` is a Supabase service client."""
from datetime import datetime, timezone

from raptor.telephony import common as c

MIN_TALK_SECONDS = 15        # a call shorter than this is not worth transcribing (a wrong number, a hang-up, voicemail)
MAX_RAW_CHARS = 20000
FINAL = ('completed', 'missed', 'busy', 'failed')


def _iso(value):
    return value.astimezone(timezone.utc).isoformat() if isinstance(value, datetime) else value


def find_call(db, connection_id: str, ids: list, ref=None):
    for call_id in ids:
        rows = db.table('phone_calls').select('*').eq('connection_id', connection_id).eq('provider_call_id', call_id).limit(1).execute().data or []
        if rows:
            return rows[0]
    for call_id in ids:
        rows = db.table('phone_calls').select('*').eq('connection_id', connection_id).contains('alt_ids', [call_id]).limit(1).execute().data or []
        if rows:
            return rows[0]
    if ref:
        rows = db.table('phone_calls').select('*').eq('connection_id', connection_id).eq('ref', ref).limit(1).execute().data or []
        if rows:
            return rows[0]
    return None


def find_contact(db, org_id: str, number: str):
    """The one CRM contact whose phone number is this number (last ten digits), or None when there is none or more than one."""
    d = c.digits(number)
    if len(d) < 7:
        return None
    pattern = '%' + '%'.join(d[-10:]) + '%'              # tolerant of spaces, dashes and brackets inside the stored number
    rows = db.table('contacts').select('id,phone').eq('owner_id', org_id).ilike('phone', pattern).limit(20).execute().data or []
    hits = [r for r in rows if c.same_number(r.get('phone'), number)]
    return hits[0]['id'] if len(hits) == 1 else None


def build_row(existing, event, connection) -> dict:
    """The columns to write for this event (only those that change)."""
    existing = existing or {}
    row = {}
    ids = [event.provider_call_id] + list(event.alt_ids or [])
    if existing:
        alt = list(existing.get('alt_ids') or [])
        for i in ids:
            if i != existing['provider_call_id'] and i not in alt:
                alt.append(i)
        if alt != list(existing.get('alt_ids') or []):
            row['alt_ids'] = alt
    else:
        row.update(provider_call_id=event.provider_call_id, alt_ids=list(event.alt_ids or []))
    if event.ref and not existing.get('ref'):
        row['ref'] = event.ref
    for name in ('direction', 'customer_number', 'agent_number', 'agent_name'):
        value = getattr(event, name)
        if value and not existing.get(name):
            row[name] = value
    if event.status and c.STATUS_RANK.get(event.status, 0) >= c.STATUS_RANK.get(existing.get('status') or 'ringing', 0):
        row['status'] = event.status
    for name in ('started_at', 'answered_at', 'ended_at'):
        new = _iso(getattr(event, name))
        old = existing.get(name)
        if new and (old is None or (name == 'started_at' and new < old) or (name == 'ended_at' and new > old)):
            row[name] = new
    for name in ('duration_seconds', 'talk_seconds'):
        new = getattr(event, name)
        if new is not None and new >= (existing.get(name) or 0):
            row[name] = new
    # the recording
    state, talk = existing.get('transcript_state') or 'none', row.get('talk_seconds', existing.get('talk_seconds'))
    if event.recording_ref and not existing.get('recording_ref'):
        row['recording_ref'] = event.recording_ref
        row['recording_state'] = 'available'
    elif (event.raw or {}).get('recording_filename') and not event.recording_ref and (existing.get('recording_state') or 'none') == 'none':
        row['recording_state'] = 'unavailable'           # the provider named a file but gave no way to fetch it
    has_audio = row.get('recording_state', existing.get('recording_state')) == 'available'
    if has_audio and state in ('none', 'waiting'):
        short = talk is not None and talk < MIN_TALK_SECONDS and (row.get('status') or existing.get('status')) in FINAL
        row['transcript_state'] = 'skipped' if short else 'waiting'
    raw = {**(existing.get('raw') or {}), **{k: v for k, v in (event.raw or {}).items() if v not in (None, '')}}
    text = str(raw)
    row['raw'] = raw if len(text) <= MAX_RAW_CHARS else {k: raw[k] for k in list(raw)[:20] if len(str(raw[k])) < 500}
    row['updated_at'] = datetime.now(timezone.utc).isoformat()
    return row


def timeline_text(row: dict, label: str) -> str:
    seconds = int(row.get('talk_seconds') or row.get('duration_seconds') or 0)
    length = f"{seconds // 60} min {seconds % 60:02d} s" if seconds else ''
    way = 'Incoming' if row.get('direction') == 'inbound' else 'Outgoing'
    result = {'completed': 'answered', 'missed': 'missed', 'busy': 'busy', 'failed': 'failed'}.get(row.get('status'), '')
    return f"{way} call, {result}" + (f", {length}" if length and row.get('status') == 'completed' else '') + (f" ({label})" if label else '')


def apply_event(db, connection: dict, event: c.CallEvent) -> dict:
    """Files one event. Returns the call row as it is now."""
    org, cid = connection['owner_id'], connection['id']
    existing = find_call(db, cid, [event.provider_call_id] + list(event.alt_ids or []), event.ref)
    row = build_row(existing, event, connection)
    if existing:
        db.table('phone_calls').update(row).eq('id', existing['id']).execute()
        current = {**existing, **row}
    else:
        inserted = db.table('phone_calls').insert({'owner_id': org, 'connection_id': cid, **row}).execute().data or []
        current = inserted[0] if inserted else {**row, 'owner_id': org, 'connection_id': cid}
    if not current.get('contact_id') and current.get('customer_number'):
        contact = find_contact(db, org, current['customer_number'])
        if contact:
            db.table('phone_calls').update({'contact_id': contact}).eq('id', current['id']).execute()
            current['contact_id'] = contact
    if current.get('status') in FINAL and current.get('contact_id') and not (current.get('raw') or {}).get('logged'):
        db.table('interactions').insert({'owner_id': org, 'contact_id': current['contact_id'], 'type': 'call', 'direction': current.get('direction'),
                                         'content': timeline_text(current, connection.get('label') or '')}).execute()
        raw = {**(current.get('raw') or {}), 'logged': True}
        db.table('phone_calls').update({'raw': raw}).eq('id', current['id']).execute()
        current['raw'] = raw
    db.table('phone_connections').update({'last_event_at': datetime.now(timezone.utc).isoformat()}).eq('id', cid).execute()
    return current
