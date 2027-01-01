"""From the 2026-12-25 review: broadcasts and campaigns that reached nobody, ignored opt-outs, lists cut at 1,000, another company's deal."""
import asyncio
import hashlib
import hmac
import json
from datetime import datetime, timezone

import pytest
from fastapi import HTTPException

import tests.test_whatsapp_crm_dispatch  # noqa: F401  (sets the encryption keys the routers need before they are imported)
from raptor.email import router as email_router
from raptor.playground import router as playground
from raptor.utility.paging import all_rows
from raptor.whatsapp import router as wa


class Result:
    def __init__(self, data):
        self.data, self.count = data, len(data)


class Query:
    def __init__(self, db, name):
        self.db, self.name, self.filters, self.op, self.payload, self.window, self.max = db, name, [], 'select', None, None, None

    def select(self, *a, **k):
        return self

    def insert(self, payload):
        self.op, self.payload = 'insert', payload
        return self

    def update(self, payload):
        self.op, self.payload = 'update', payload
        return self

    def eq(self, column, value):
        self.filters.append(lambda r: r.get(column) == value)
        return self

    def in_(self, column, values):
        self.filters.append(lambda r: r.get(column) in values)
        return self

    def lte(self, column, value):
        self.filters.append(lambda r: str(r.get(column)) <= value)
        return self

    def gte(self, column, value):
        self.filters.append(lambda r: str(r.get(column)) >= value)
        return self

    def contains(self, column, values):
        self.filters.append(lambda r: set(values) <= set(r.get(column) or []))
        return self

    def order(self, *a, **k):
        return self

    def range(self, start, end):
        self.window = (start, end)
        return self

    def limit(self, n):
        self.max = n
        return self

    def execute(self):
        rows = self.db.data.setdefault(self.name, [])
        if self.op == 'insert':
            new = [dict({'id': f'{self.name}-{len(rows) + i}'}, **r) for i, r in enumerate(self.payload if isinstance(self.payload, list) else [self.payload])]
            rows.extend(new)
            return Result(new)
        found = [r for r in rows if all(f(r) for f in self.filters)]
        if self.op == 'update':
            for r in found:
                r.update(self.payload)
            return Result(found)
        if self.window:
            found = found[self.window[0]:self.window[1] + 1]
        return Result(found[:min(self.max or 1000, 1000)])          # the real database never answers more than 1,000


class DB:
    def __init__(self, **tables):
        self.data = tables

    def table(self, name):
        return Query(self, name)

    def rpc(self, name, args=None):
        raise RuntimeError(f"PGRST202 Could not find the function public.{name}")          # this database has no 2026-12-31_b_whatsapp_daily.sql


def test_a_list_longer_than_one_answer_is_read_whole():
    db = DB(email_suppressions=[{'id': str(i), 'email': f'{i}@x.test'} for i in range(2500)])
    assert len(all_rows(lambda: db.table('email_suppressions').select('email'))) == 2500


ACCOUNT = {'id': 'a1', 'owner_id': 'me', 'business_hours_start': 0, 'business_hours_end': 23, 'timezone': 'UTC', 'phone_number_id': 'p1'}


def wa_db(monkeypatch, **tables):
    db = DB(whatsapp_accounts=[dict(ACCOUNT)], **tables)
    monkeypatch.setattr(wa, 'supabase', db)
    monkeypatch.setattr(wa, '_billing_user_id', lambda u: u)
    return db


def test_contacts_need_consent_and_phones_get_a_country_code(monkeypatch):
    db = wa_db(monkeypatch, contacts=[{'id': 'mine', 'owner_id': 'me'}, {'id': 'theirs', 'owner_id': 'other'}])
    people = [{'phone': '98765 43210', 'crm_contact_id': 'mine'}, {'phone': '+44 7700 900123', 'crm_contact_id': 'theirs'}, {'phone': 'n/a'}]
    with pytest.raises(HTTPException):
        wa.add_contacts('a1', {'contacts': people}, 'me')
    out = wa.add_contacts('a1', {'contacts': people, 'consent': True}, 'me')
    assert out['added'] == 2 and out['without_usable_phone'] == 1
    stored = db.data['whatsapp_contacts']
    assert [(c['phone'], c['crm_contact_id']) for c in stored] == [('919876543210', 'mine'), ('447700900123', None)]


def test_a_broadcast_gets_its_audience_and_never_finishes_with_nobody(monkeypatch):
    broadcast = {'id': 'b1', 'account_id': 'a1', 'audience_tag': None}
    db = wa_db(monkeypatch)
    assert wa._ensure_broadcast_audience(broadcast) is False
    db.data['whatsapp_contacts'] = [{'id': 'c1', 'account_id': 'a1', 'consented_at': 'x'}, {'id': 'c2', 'account_id': 'someone-else', 'consented_at': 'x'},
                                    {'id': 'copied-without-asking', 'account_id': 'a1'}]
    assert wa._ensure_broadcast_audience(broadcast) is True
    assert [r['contact_id'] for r in db.data['whatsapp_broadcast_recipients']] == ['c1']


def test_only_your_own_contacts_can_be_enrolled(monkeypatch):
    db = wa_db(monkeypatch, whatsapp_contacts=[{'id': 'c1', 'account_id': 'a1', 'consented_at': 'x'}, {'id': 'c2', 'account_id': 'someone-else', 'consented_at': 'x'},
                                                  {'id': 'c3', 'account_id': 'a1'}],
               whatsapp_sequences=[{'id': 's1', 'account_id': 'a1', 'whatsapp_accounts': {'owner_id': 'me'}}])

    class One(Query):
        def single(self):
            self.execute = lambda: type('R', (), {'data': db.data['whatsapp_sequences'][0]})()
            return self

    monkeypatch.setattr(db, 'table', lambda name: One(db, name))
    assert wa.enroll_contacts('s1', {'contact_ids': ['c1', 'c2', 'c3']}, 'me') == {'enrolled': 1, 'already_enrolled': 0, 'not_confirmed': 1}


def test_a_failing_step_waits_and_does_not_stop_the_others(monkeypatch):
    now = datetime(2026, 12, 25, 12, tzinfo=timezone.utc)
    seq = {'id': 's1', 'name': 'n', 'status': 'active', 'whatsapp_accounts': ACCOUNT}

    def enrolment(n, phone):
        return {'id': f'e{n}', 'status': 'active', 'current_step': 0, 'next_send_at': '2026-12-01', 'created_at': '2026-11-30', 'whatsapp_sequences': seq, 'whatsapp_contacts': {'phone': phone}}

    db = wa_db(monkeypatch, whatsapp_sequence_enrollments=[enrolment(1, 'bad'), enrolment(2, '911111111111')],
               whatsapp_sequence_steps=[{'sequence_id': 's1', 'template_name': 't', 'delay_hours': 0}])

    class Provider:
        def send_template(self, phone, *a):
            if phone == 'bad':
                raise OSError('network')
            return 'm1'

    monkeypatch.setattr(wa, '_decrypted_provider', lambda a: Provider())
    monkeypatch.setattr(wa, 'todays_allowed_volume', lambda a: 100)
    monkeypatch.setattr(wa, '_touch_conversation', lambda *a, **k: 'conv')
    out = wa._advance_due_enrollments(now)
    assert out['sent'] == 1 and out['failed'] == 1
    first, second = db.data['whatsapp_sequence_enrollments']
    assert first['current_step'] == 0 and first['next_send_at'] > now.isoformat()
    assert second['status'] == 'completed'


def test_whatsapp_stops_for_somebody_who_answered_since_it_began(monkeypatch):
    now = datetime(2026, 12, 25, 12, tzinfo=timezone.utc)
    seq = {'id': 's1', 'name': 'n', 'status': 'active', 'whatsapp_accounts': ACCOUNT}
    row = lambda n, phone: {'id': n, 'status': 'active', 'current_step': 0, 'next_send_at': '2026-12-01', 'created_at': '2026-11-30', 'whatsapp_sequences': seq, 'whatsapp_contacts': {'phone': phone}}
    event = lambda phone, at: {'id': phone, 'account_id': ACCOUNT['id'], 'direction': 'inbound', 'contact_phone': phone, 'created_at': at}
    db = wa_db(monkeypatch, whatsapp_sequence_enrollments=[row('a', '911111111111'), row('b', '922222222222')],
               whatsapp_events=[event('911111111111', '2026-12-02'), event('922222222222', '2026-10-01')], whatsapp_sequence_steps=[{'sequence_id': 's1', 'template_name': 't', 'delay_hours': 0}])
    monkeypatch.setattr(wa, '_decrypted_provider', lambda a: type('P', (), {'send_template': lambda *a: 'm'})())
    monkeypatch.setattr(wa, 'todays_allowed_volume', lambda a: 100)
    monkeypatch.setattr(wa, '_touch_conversation', lambda *a, **k: 'conv')
    out = wa._advance_due_enrollments(now)
    assert (out['answered'], out['sent']) == (1, 1)
    assert [e['status'] for e in db.data['whatsapp_sequence_enrollments']] == ['stopped', 'completed']


class Req:
    def __init__(self, body):
        self._body = body

    async def body(self):
        return self._body


def inbound(text):
    return json.dumps({'entry': [{'changes': [{'value': {'metadata': {'phone_number_id': 'p1'}, 'messages': [{'from': '919999999999', 'type': 'text', 'text': {'body': text}}]}}]}]}).encode()


def signed(body, secret):
    return 'sha256=' + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()


def test_stop_arrives_when_the_customer_uses_their_own_meta_app(monkeypatch):
    db = wa_db(monkeypatch)
    db.data['whatsapp_accounts'][0]['encrypted_app_secret'] = 'sealed'
    monkeypatch.setattr(wa, '_app_secret', lambda a: 'their-own-app-secret')
    monkeypatch.setattr(wa, 'META_APP_SECRET', 'the-server-app-secret')
    monkeypatch.setattr(wa, '_record_stop', lambda account, phone: db.data.setdefault('stops', []).append(phone))
    monkeypatch.setattr(wa, '_crm_contact_id_for', lambda *a: (_ for _ in ()).throw(RuntimeError('later step fails')))
    body = inbound('Stop.')
    with pytest.raises(HTTPException):                       # the server's secret does not count for this account
        asyncio.run(wa.inbound_webhook(Req(body), signed(body, 'the-server-app-secret-wrong')))
    with pytest.raises(RuntimeError):
        asyncio.run(wa.inbound_webhook(Req(body), signed(body, 'their-own-app-secret')))
    assert db.data['stops'] == ['919999999999']


def test_a_campaign_with_nobody_says_so(monkeypatch):
    db = DB(email_campaigns=[{'id': 'k', 'email_accounts': {'owner_id': 'me'}}])
    monkeypatch.setattr(email_router, '_send_one_batch', lambda cid: {'skipped': 'no_recipients', 'detail': 'Nobody'})

    class One(Query):
        def single(self):
            self.execute = lambda: type('R', (), {'data': db.data['email_campaigns'][0]})()
            return self

    monkeypatch.setattr(db, 'table', lambda name: One(db, name))
    monkeypatch.setattr(email_router, 'supabase', db)
    with pytest.raises(HTTPException) as err:
        email_router.trigger_send('k', 'me')
    assert err.value.status_code == 400


def test_a_deal_is_read_with_the_callers_own_sign_in(monkeypatch):
    seen = {}

    def fake(url, **kwargs):
        seen.update(kwargs['headers'])
        return type('R', (), {'raise_for_status': lambda self: None, 'json': lambda self: []})()

    monkeypatch.setattr(playground.httpx, 'get', fake)
    assert playground._deal_for_caller('not-a-uuid', 't') is None and not seen
    assert playground._deal_for_caller('11111111-1111-1111-1111-111111111111', 'the-callers-token') is None
    assert seen['Authorization'] == 'Bearer the-callers-token'


def test_crm_contacts_go_into_the_email_list_once(monkeypatch):
    db = DB(email_accounts=[{'id': 'acc', 'owner_id': 'me'}], email_contacts=[{'id': 'x', 'account_id': 'acc', 'email': 'Old@x.test'}])
    monkeypatch.setattr(email_router, 'supabase', db)
    people = [{'email': 'old@x.test'}, {'email': 'New@x.test', 'first_name': 'N', 'tags': ['lead']}, {'email': 'new@x.test'}, {'email': 'no address'}]
    out = email_router.add_contacts('acc', {'contacts': people}, 'me')
    assert out == {'added': 1, 'already_there': 2, 'without_usable_email': 1, 'total': 2}
    assert db.data['email_contacts'][-1]['email'] == 'new@x.test' and db.data['email_contacts'][-1]['tags'] == ['lead']
    with pytest.raises(HTTPException):
        email_router.add_contacts('acc', {'contacts': people}, 'somebody-else')


def test_a_status_report_from_meta_is_still_recorded(monkeypatch):
    db = wa_db(monkeypatch)
    monkeypatch.setattr(wa, 'META_APP_SECRET', 'the-server-app-secret')
    body = json.dumps({'entry': [{'changes': [{'value': {'metadata': {'phone_number_id': 'p1'},
                      'statuses': [{'recipient_id': '919999999999', 'status': 'delivered', 'id': 'wamid.1'}]}}]}]}).encode()
    asyncio.run(wa.inbound_webhook(Req(body), signed(body, 'the-server-app-secret')))
    assert [e['event_type'] for e in db.data['whatsapp_events']] == ['delivered']


def test_a_number_connected_elsewhere_or_not_proved_is_refused(monkeypatch):
    wa_db(monkeypatch)
    form = {'label': 'x', 'phone_number_id': 'p1', 'waba_id': 'w', 'access_token': 'tok'}
    with pytest.raises(HTTPException) as err:
        wa.create_account(form, 'somebody-else')
    assert err.value.status_code == 409
    monkeypatch.setattr(wa.httpx, 'get', lambda *a, **k: type('R', (), {'status_code': 400, 'json': lambda self: {}})())
    with pytest.raises(HTTPException) as err:
        wa.create_account({**form, 'phone_number_id': '555'}, 'me')
    assert err.value.status_code == 400


def test_a_second_account_on_a_number_does_not_take_the_messages(monkeypatch):
    db = wa_db(monkeypatch)
    db.data['whatsapp_accounts'] = [{'id': 'late', 'phone_number_id': 'p1', 'created_at': '2026-12-02'},
                                    {'id': 'first', 'phone_number_id': 'p1', 'created_at': '2026-12-01'}]
    monkeypatch.setattr(wa, 'META_APP_SECRET', 'the-server-app-secret')
    body = json.dumps({'entry': [{'changes': [{'value': {'metadata': {'phone_number_id': 'p1'},
                      'statuses': [{'recipient_id': '919999999999', 'status': 'read', 'id': 'wamid.2'}]}}]}]}).encode()
    asyncio.run(wa.inbound_webhook(Req(body), signed(body, 'the-server-app-secret')))
    assert [e['account_id'] for e in db.data['whatsapp_events']] == ['first']


def test_a_copied_contact_is_confirmed_in_the_form_whatsapp_uses(monkeypatch):
    db = wa_db(monkeypatch, whatsapp_contacts=[{'id': 'raw', 'account_id': 'a1', 'phone': '98765 43210', 'tags': []}])
    out = wa.add_contacts('a1', {'consent': True, 'contacts': [{'phone': '98765 43210', 'tags': ['lead']}]}, 'me')
    row = db.data['whatsapp_contacts'][0]
    assert out['confirmed'] == 1 and out['added'] == 0 and len(db.data['whatsapp_contacts']) == 1
    assert row['phone'] == '919876543210' and row['consented_at'] and row['tags'] == ['lead']
