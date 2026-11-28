"""
tests/test_cloud_sync.py — Google / Microsoft mail and calendar sync (raptor/cloud_sync): closed by default, the sign-in is bound to the
person who started it, what is filed, what goes in the calendar. No network: a small in-memory database and a stand-in provider.
"""
import os
from datetime import datetime, timedelta, timezone

import pytest
from cryptography.fernet import Fernet
from fastapi import HTTPException

os.environ.setdefault('EMAIL_KEY_ENCRYPTION_SECRET', Fernet.generate_key().decode())

from raptor.cloud_sync import providers, router, sync  # noqa: E402
from raptor.connections.vault import decrypt_secret, encrypt_secret, sign_state  # noqa: E402

NOW = datetime(2026, 12, 7, 12, 0, tzinfo=timezone.utc)
LATER = (NOW + timedelta(days=2)).isoformat()


class Result:
    def __init__(self, data):
        self.data = data


class Query:
    def __init__(self, db, name):
        self.db, self.name, self.op, self.payload, self.filters, self._limit, self._order = db, name, 'select', None, [], None, None

    def select(self, *a, **k):
        return self

    def insert(self, payload):
        self.op, self.payload = 'insert', payload
        return self

    def update(self, payload):
        self.op, self.payload = 'update', payload
        return self

    def delete(self):
        self.op = 'delete'
        return self

    def eq(self, c, v):
        self.filters.append(lambda r: r.get(c) == v)
        return self

    def in_(self, c, values):
        self.filters.append(lambda r: str(r.get(c) or '').lower() in values)
        return self

    def gte(self, c, v):
        self.filters.append(lambda r: str(r.get(c)) >= v)
        return self

    def order(self, c, **k):
        self._order = c
        return self

    def limit(self, n):
        self._limit = n
        return self

    def execute(self):
        rows = self.db.tables.setdefault(self.name, [])
        if self.op == 'insert':
            if self.name == 'cloud_events' and any(r['booking_id'] == self.payload['booking_id'] and r['provider'] == self.payload['provider'] for r in rows):
                raise RuntimeError('duplicate key 23505')
            for item in (self.payload if isinstance(self.payload, list) else [self.payload]):
                rows.append({'id': f'{self.name}{len(rows) + 1}', **item})
            return Result([rows[-1]])
        hits = [r for r in rows if all(f(r) for f in self.filters)]
        if self.op == 'update':
            for r in hits:
                r.update(self.payload)
        elif self.op == 'delete':
            for r in hits:
                rows.remove(r)
        if self._order:
            hits = sorted(hits, key=lambda r: str(r.get(self._order) or ''))
        return Result([dict(r) for r in (hits[:self._limit] if self._limit else hits)])


class DB:
    def __init__(self, **tables):
        self.tables = {k: [dict(r) for r in v] for k, v in tables.items()}

    def table(self, name):
        return Query(self, name)


class Fake(providers.Provider):
    name = 'google'

    def __init__(self, messages=(), busy=(), fail=None):
        self.mail, self.times, self.fail, self.created, self.deleted, self.since = list(messages), list(busy), fail, [], [], None

    def ready(self):
        return True

    def consent_url(self, redirect_uri, state):
        return f'https://consent.test/?state={state}'

    def exchange(self, code, redirect_uri):
        assert code == 'good-code'
        return {'refresh_token': 'refresh-1', 'access_token': 'a', 'email': 'rep@acme.test'}

    def refresh(self, token):
        if self.fail:
            raise self.fail
        return {'access_token': 'a'}

    def messages(self, token, since, limit):
        self.since = since
        return self.mail

    def busy(self, token, start, end):
        return self.times

    def create_event(self, token, event):
        self.created.append(event)
        return f'ev{len(self.created)}'

    def delete_event(self, token, event_id):
        self.deleted.append(event_id)


def account(**over):
    return {'id': 'acc1', 'user_id': 'rep', 'org_id': 'org', 'provider': 'google', 'email': 'rep@acme.test', 'token_enc': encrypt_secret('refresh-1'),
            'mail_on': True, 'calendar_on': True, **over}


def mail(ident, frm, to, minutes=60, **over):
    return {'id': ident, 'from': [frm], 'to': list(to), 'subject': 'Quote', 'preview': 'Please find the quote', 'at': NOW - timedelta(minutes=minutes),
            'automatic': False, **over}


def use(monkeypatch, fake):
    monkeypatch.setitem(providers.PROVIDERS, 'google', fake)
    return fake


# ───────────────────────── closed by default ─────────────────────────

def opened(monkeypatch, db):
    monkeypatch.setenv('CLOUD_SYNC_OPEN', '1')
    monkeypatch.setattr(router, '_db', lambda: db)
    monkeypatch.setattr(router, 'require_pro', lambda *a, **k: None)


def test_closed_nothing_is_offered_connected_or_run(monkeypatch):
    monkeypatch.delenv('CLOUD_SYNC_OPEN', raising=False)
    fake = use(monkeypatch, Fake())
    db = DB(cloud_accounts=[account()])
    monkeypatch.setattr(router, '_db', lambda: db)
    assert router.status('rep') == {'open': False, 'providers': [], 'accounts': [dict(db.tables['cloud_accounts'][0])]}
    for call in (lambda: router.connect('google', 'rep'), lambda: router.sync_now('rep'),
                 lambda: router.switch('google', router.SwitchBody(mail_on=True, calendar_on=False), 'rep'),
                 lambda: router.finish(router.FinishBody(code='good-code', state=sign_state({'u': 'rep', 'p': 'google', 'for': 'cloud-sync'})), 'rep')):
        with pytest.raises(HTTPException) as err:
            call()
        assert err.value.status_code == 403
    assert router.tick() == 0 and fake.since is None
    # switching off and disconnecting still work
    router.switch('google', router.SwitchBody(mail_on=False, calendar_on=False), 'rep')
    router.disconnect('google', 'rep')
    assert db.tables['cloud_accounts'] == []


def test_open_without_keys_is_still_closed(monkeypatch):
    monkeypatch.setenv('CLOUD_SYNC_OPEN', '1')
    for name in ('CLOUD_GOOGLE_CLIENT_ID', 'CLOUD_MS_CLIENT_ID'):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(router, '_db', lambda: DB())
    assert router.status('rep')['open'] is False


def test_before_the_database_file_the_status_says_closed(monkeypatch):
    monkeypatch.setenv('CLOUD_SYNC_OPEN', '1')

    class Broken:
        def table(self, name):
            raise RuntimeError('PGRST205')
    monkeypatch.setattr(router, '_db', lambda: Broken())
    assert router.status('rep') == {'open': False, 'providers': [], 'accounts': []}


# ───────────────────────── signing in ─────────────────────────

def test_only_the_person_who_started_can_finish_and_both_switches_start_off(monkeypatch):
    use(monkeypatch, Fake())
    db = DB(org_members=[{'user_id': 'rep', 'org_id': 'org', 'status': 'active'}])
    opened(monkeypatch, db)
    state = router.connect('google', 'rep')['url'].split('state=')[1]
    with pytest.raises(HTTPException) as err:
        router.finish(router.FinishBody(code='good-code', state=state), 'victim')
    assert err.value.status_code == 403 and db.tables.get('cloud_accounts', []) == []
    for bad in ('garbage', sign_state({'u': 'rep', 'p': 'google'})):             # forged, or signed for something else
        with pytest.raises(HTTPException):
            router.finish(router.FinishBody(code='good-code', state=bad), 'rep')
    assert router.finish(router.FinishBody(code='good-code', state=state), 'rep')['email'] == 'rep@acme.test'
    row = db.tables['cloud_accounts'][0]
    assert row['org_id'] == 'org' and decrypt_secret(row['token_enc']) == 'refresh-1' and 'refresh-1' not in str(row)
    assert not row.get('mail_on') and not row.get('calendar_on')
    assert 'token_enc' not in router.SHOWN


def test_the_callback_only_forwards_to_the_web_app(monkeypatch):
    monkeypatch.delenv('CLOUD_SYNC_RETURN_URL', raising=False)
    answer = router.callback('google', code='c/1', state='s 1')
    assert answer.headers['location'].startswith('https://shoonyaorigins.com/ventures/raptor/app/#/crm/booking?')
    assert 'cloud_code=c%2F1' in answer.headers['location'] or 'cloud_code=c/1' in answer.headers['location']
    assert 'cloud_error=1' in router.callback('google', error='access_denied').headers['location']


# ───────────────────────── mail ─────────────────────────

def test_only_mail_with_contacts_is_filed_once_with_the_pcs_reference(monkeypatch):
    fake = use(monkeypatch, Fake(messages=[
        mail('<1@x>', 'asha@buyer.test', ['rep@acme.test']),
        mail('<2@x>', 'rep@acme.test', ['Asha@buyer.test'.lower(), 'someone@else.test'], 50),
        mail('<3@x>', 'friend@home.test', ['rep@acme.test'], 40),
        mail('<4@x>', 'asha@buyer.test', ['rep@acme.test'], 30, automatic=True),
        mail('<5@x>', 'gone@buyer.test', ['rep@acme.test'], 20),
        mail('<6@x>', 'other@org.test', ['rep@acme.test'], 10)]))
    db = DB(contacts=[{'id': 'c1', 'owner_id': 'org', 'email': 'asha@buyer.test'}, {'id': 'c2', 'owner_id': 'org', 'email': 'gone@buyer.test', 'deleted_at': 'x'},
                      {'id': 'c9', 'owner_id': 'another-org', 'email': 'other@org.test'}], cloud_accounts=[account(calendar_on=False)])
    first = sync.sync_account(db, db.tables['cloud_accounts'][0], NOW)
    assert first['mail'] == 2 and first['error'] is None and fake.since == NOW - timedelta(days=sync.FIRST_LOOK_DAYS)
    rows = db.tables['interactions']
    assert [(r['contact_id'], r['direction'], r['owner_id']) for r in rows] == [('c1', 'inbound', 'org'), ('c1', 'outbound', 'org')]
    assert rows[0]['content'] == 'Email: Quote\nPlease find the quote'
    from_pc = 'mail:' + __import__('hashlib').sha1(b'<1@x>|c1').hexdigest()
    assert rows[0]['source_ref'] == from_pc
    assert db.tables['cloud_accounts'][0]['mail_cursor'] == (NOW - timedelta(minutes=10)).isoformat()
    again = sync.sync_account(db, db.tables['cloud_accounts'][0], NOW)
    assert again['mail'] == 0 and fake.since == NOW - timedelta(minutes=10)


# ───────────────────────── calendar ─────────────────────────

def booking(ident, status='booked', host='rep', start=LATER):
    return {'id': ident, 'host_id': host, 'status': status, 'title': 'Intro call', 'name': 'Asha', 'email': 'asha@buyer.test', 'phone': None, 'message': 'Pricing',
            'starts_at': start, 'ends_at': (datetime.fromisoformat(start) + timedelta(minutes=30)).isoformat(), 'page_id': 'p1'}


def test_each_booking_gets_one_entry_and_a_cancelled_one_loses_it(monkeypatch):
    fake = use(monkeypatch, Fake(busy=[(NOW + timedelta(hours=1), NOW + timedelta(hours=2))]))
    db = DB(cloud_accounts=[account(mail_on=False)], bookings=[booking('b1'), booking('b2', host='someone')],
            booking_pages=[{'id': 'p1', 'location': 'https://meet.test/x'}])
    first = sync.sync_account(db, db.tables['cloud_accounts'][0], NOW)
    assert (first['made'], first['busy']) == (1, 1)
    assert fake.created[0]['title'] == 'Intro call: Asha' and fake.created[0]['location'] == 'https://meet.test/x'
    assert 'asha@buyer.test' in fake.created[0]['notes']
    assert sync.sync_account(db, db.tables['cloud_accounts'][0], NOW)['made'] == 0
    assert len(db.tables['external_busy']) == 1                          # replaced, not piled up
    db.tables['bookings'][0]['status'] = 'cancelled'
    assert sync.sync_account(db, db.tables['cloud_accounts'][0], NOW)['removed'] == 1
    assert fake.deleted == ['ev1'] and db.tables['cloud_events'] == []


def test_a_meeting_that_has_taken_place_stays_in_the_calendar(monkeypatch):
    fake = use(monkeypatch, Fake())
    past = (NOW - timedelta(days=1)).isoformat()
    db = DB(cloud_accounts=[account(mail_on=False)], bookings=[booking('b1', start=past)],
            cloud_events=[{'booking_id': 'b1', 'user_id': 'rep', 'provider': 'google', 'event_id': 'ev0'}])
    sync.sync_account(db, db.tables['cloud_accounts'][0], NOW)
    assert fake.deleted == [] and len(db.tables['cloud_events']) == 1


def test_a_failed_entry_is_tried_again(monkeypatch):
    fake = use(monkeypatch, Fake())
    fake.create_event = lambda token, event: (_ for _ in ()).throw(providers.ProviderError('The provider answered 500.'))
    db = DB(cloud_accounts=[account(mail_on=False)], bookings=[booking('b1')])
    assert sync.sync_account(db, db.tables['cloud_accounts'][0], NOW)['error'] == 'The provider answered 500.'
    assert db.tables['cloud_events'] == []


def test_a_sign_in_that_stopped_working_frees_the_booking_times(monkeypatch):
    use(monkeypatch, Fake(fail=providers.ProviderError('Connect the account again.', reconnect=True)))
    db = DB(cloud_accounts=[account()], external_busy=[{'user_id': 'rep', 'provider': 'google'}, {'user_id': 'other', 'provider': 'google'}])
    sync.sync_account(db, db.tables['cloud_accounts'][0], NOW)
    assert db.tables['external_busy'] == [{'user_id': 'other', 'provider': 'google'}]
    assert db.tables['cloud_accounts'][0]['last_error'] == 'Connect the account again.'


def test_the_scheduled_run_leaves_out_removed_people_and_switched_off_accounts(monkeypatch):
    use(monkeypatch, Fake())
    db = DB(cloud_accounts=[account(), account(id='acc2', user_id='left'), account(id='acc3', user_id='idle', mail_on=False, calendar_on=False)],
            org_members=[{'user_id': 'rep', 'org_id': 'org', 'status': 'active'}, {'user_id': 'left', 'org_id': 'org', 'status': 'removed'}],
            external_busy=[{'user_id': 'left', 'provider': 'google'}])
    opened(monkeypatch, db)
    assert router.tick() == 1
    assert db.tables['external_busy'] == [] or all(r['user_id'] != 'left' for r in db.tables['external_busy'])


# ───────────────────────── what is asked of the providers ─────────────────────────

def test_the_consent_pages_ask_only_for_what_is_used(monkeypatch):
    monkeypatch.setenv('CLOUD_GOOGLE_CLIENT_ID', 'gid')
    monkeypatch.setenv('CLOUD_MS_CLIENT_ID', 'mid')
    google = providers.Google().consent_url('https://x.test/cb', 's')
    assert 'access_type=offline' in google and 'gmail.readonly' in google and 'gmail.send' not in google and 'gmail.modify' not in google
    microsoft = providers.Microsoft().consent_url('https://x.test/cb', 's')
    assert 'offline_access' in microsoft and 'Mail.Read' in microsoft and 'Mail.Send' not in microsoft and 'Mail.ReadWrite' not in microsoft


class Answer:
    def __init__(self, status, body):
        self.status_code, self.body = status, body

    def json(self):
        return self.body


def test_provider_answers_are_turned_into_plain_failures(monkeypatch):
    monkeypatch.setattr(providers.httpx, 'request', lambda *a, **k: Answer(400, {'error': 'invalid_grant'}))
    with pytest.raises(providers.ProviderError) as err:
        providers.Google().refresh('x')
    assert err.value.reconnect
    monkeypatch.setattr(providers.httpx, 'request', lambda *a, **k: Answer(404, {}))
    providers.Google().delete_event('t', 'gone')                          # already gone is fine
    with pytest.raises(providers.ProviderError):
        providers.Google().busy('t', NOW, NOW)


def test_microsoft_busy_ignores_free_entries_and_stays_on_its_own_address(monkeypatch):
    pages = [{'value': [{'showAs': 'busy', 'start': {'dateTime': '2026-12-08T09:00:00.0000000'}, 'end': {'dateTime': '2026-12-08T10:00:00.0000000'}},
                        {'showAs': 'free', 'start': {'dateTime': '2026-12-08T11:00:00'}, 'end': {'dateTime': '2026-12-08T12:00:00'}}],
              '@odata.nextLink': 'https://evil.test/next'}]
    monkeypatch.setattr(providers.httpx, 'request', lambda *a, **k: Answer(200, pages[0]))
    with pytest.raises(providers.ProviderError):
        providers.Microsoft().busy('t', NOW, NOW + timedelta(days=1))
    pages[0].pop('@odata.nextLink')
    times = providers.Microsoft().busy('t', NOW, NOW + timedelta(days=1))
    assert times == [(datetime(2026, 12, 8, 9, tzinfo=timezone.utc), datetime(2026, 12, 8, 10, tzinfo=timezone.utc))]
