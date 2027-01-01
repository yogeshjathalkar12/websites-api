"""raptor/push.py - push notifications to the Raptor phone app (raptor-mobile), at once, and from the scheduled run (raptor/tick.py, step `push`)
for whatever was missed. "At once" = the database tells POST /push/now WHO has something new (db/migrations/2027-01-06_a_phone_alerts.sql).

What is pushed: the rows of `notifications` (the same ones the web shows: assigned to you, a handover, a reply, a task due ...) that arrived
since a phone's last push. Each phone is a row of `mobile_devices` (same file), registered by the app with the
person's own sign-in. Sent through Expo's push service (which hands Android to Google's FCM).

Privacy: the push carries only the notification's TITLE and a fixed line, never its body (a reply's words, a customer's details), because the
text passes through Expo's and Google's servers. The app shows the details after it opens, from the database, with the person's own sign-in.
A phone Expo reports as no longer registered is switched off. Counts only are returned (the scheduler's log is public).
"""
import logging
import os
import re
from datetime import datetime, timezone

import requests
from fastapi import APIRouter, BackgroundTasks, Body, Header

log = logging.getLogger(__name__)
router = APIRouter()

EXPO_URL = 'https://exp.host/--/api/v2/push/send'
BATCH = 100                 # Expo accepts up to 100 messages a request
PER_PERSON = 30             # at most this many notifications looked at per person per run
SUMMARY_OVER = 3            # more than this at once: one "N new" push instead of several
CHANNEL = 'updates'         # the Android channel the app creates (src/push.js)
FIXED_BODY = 'Open Raptor to see it.'


def _db():
    from raptor.utility.raptor_auth import supabase
    return supabase


def _post(batch):
    headers = {'Content-Type': 'application/json', 'Accept': 'application/json'}
    token = os.environ.get('EXPO_ACCESS_TOKEN')            # only needed if push security is switched on in the Expo account
    if token:
        headers['Authorization'] = f'Bearer {token}'
    res = requests.post(EXPO_URL, json=batch, headers=headers, timeout=20)
    res.raise_for_status()
    return res.json().get('data') or []


def messages_for(device: dict, notes: list) -> list:
    """The pushes for one phone: one per notification, or one summary when there are many."""
    if not notes:
        return []
    base = {'to': device['token'], 'sound': 'default', 'channelId': CHANNEL}
    if len(notes) > SUMMARY_OVER:
        return [{**base, 'title': f'{len(notes)} new updates in Raptor', 'body': FIXED_BODY, 'data': {'url': '/notifications'}}]
    return [{**base, 'title': str(n.get('title') or 'Raptor')[:100], 'body': FIXED_BODY, 'data': {'url': n.get('action_url') or '/notifications'}} for n in notes]


def _not_installed(err: Exception) -> bool:
    return any(word in str(err) for word in ('PGRST205', '42P01'))


def _take(db, phone: dict, until: str) -> bool:
    """This run sends up to `until` for this phone. False when another run was first: nothing is ever sent twice."""
    return bool(db.table('mobile_devices').update({'pushed_until': until}).eq('id', phone['id']).eq('pushed_until', phone['pushed_until']).execute().data)


def _give_back(db, phone: dict, until: str) -> None:
    db.table('mobile_devices').update({'pushed_until': phone['pushed_until']}).eq('id', phone['id']).eq('pushed_until', until).execute()


def run(db=None, post=_post, people: list = None) -> dict:
    """people: only these persons' phones (something new just came in for them); None = everybody."""
    db = db or _db()
    wanted = db.table('mobile_devices').select('id, user_id, token, pushed_until').is_('disabled_at', 'null')
    if people is not None:
        wanted = wanted.in_('user_id', people)
    try:
        devices = wanted.limit(5000).execute().data or []
    except Exception as err:
        if not _not_installed(err):
            raise
        return {'phones': 0, 'sent': 0, 'switched_off': 0}          # the database file is not run yet
    by_user = {}
    for d in devices:
        by_user.setdefault(d['user_id'], []).append(d)
    queue, newest = [], {}
    for user, phones in by_user.items():
        since = min(p['pushed_until'] for p in phones)
        notes = db.table('notifications').select('id, title, action_url, created_at').eq('owner_id', user).eq('is_read', False).gt('created_at', since) \
            .order('created_at', desc=True).limit(PER_PERSON).execute().data or []
        notes.reverse()                                              # the newest ones, oldest of them first
        for phone in phones:
            mine = [n for n in notes if n['created_at'] > phone['pushed_until']]
            if not mine:
                continue
            until = max(n['created_at'] for n in mine)
            if not _take(db, phone, until):
                continue
            newest[phone['id']] = until
            queue.extend((phone, message) for message in messages_for(phone, mine))
    sent = disabled = 0
    for start in range(0, len(queue), BATCH):
        chunk = queue[start:start + BATCH]
        try:
            tickets = post([m for _p, m in chunk])
        except Exception:
            log.warning('push: Expo could not be reached; these are tried again next run')
            for phone in {p['id']: p for p, _m in chunk}.values():
                _give_back(db, phone, newest[phone['id']])
            continue
        for (phone, _m), ticket in zip(chunk, tickets):
            if ticket.get('status') == 'ok':
                sent += 1
            elif (ticket.get('details') or {}).get('error') == 'DeviceNotRegistered':
                db.table('mobile_devices').update({'disabled_at': datetime.now(timezone.utc).isoformat()}).eq('id', phone['id']).execute()
                disabled += 1
            else:
                log.warning('push: Expo refused one alert: %s', (ticket.get('details') or {}).get('error') or 'no reason given')
    return {'phones': len(devices), 'sent': sent, 'switched_off': disabled}


def _run_for(people: list) -> None:
    try:
        run(people=people)
    except Exception:
        log.exception('push: sending at once failed; the scheduled run tries again')


@router.post('/push/now')
def push_now(later: BackgroundTasks, payload: dict = Body(...), x_automation_secret: str = Header(None)):
    """The database knocks here when somebody with the phone app gets a notice."""
    from raptor.tick import _check_secret
    _check_secret(x_automation_secret)
    people = payload.get('people')
    people = [p for p in people if isinstance(p, str) and re.fullmatch(r'[0-9a-fA-F-]{36}', p)][:200] if isinstance(people, list) else []
    if people:
        later.add_task(_run_for, people)
    return {'ok': True}
