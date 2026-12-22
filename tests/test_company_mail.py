"""raptor/email/company_mail.py: the server's part of the company mail inbox. No network or database: a recording stand-in for Supabase."""
import os

import pytest
from cryptography.fernet import Fernet

os.environ.setdefault('EMAIL_KEY_ENCRYPTION_SECRET', Fernet.generate_key().decode())
os.environ.setdefault('UNSUBSCRIBE_SIGNING_SECRET', 'u' * 40)
os.environ.setdefault('EMAIL_TRACKING_SIGNING_SECRET', 't' * 40)
os.environ.setdefault('APP_BASE_URL', 'https://example.test')

from fastapi import FastAPI  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from raptor.email import company_mail  # noqa: E402
from raptor.email import router as email_router  # noqa: E402
from raptor.utility import raptor_auth  # noqa: E402

ACCOUNT = {'id': 'acct-1', 'owner_id': 'user-1', 'from_email': 'me@acme.test', 'from_name': 'Me', 'provider': 'smtp'}


class Table:
    def __init__(self, db, name):
        self.db, self.name, self.row, self.mode = db, name, None, 'select'

    def select(self, *a, **k): return self
    def eq(self, *a): return self
    def limit(self, n): return self
    def insert(self, row): self.mode, self.row = 'insert', row; return self

    def execute(self):
        if self.mode == 'insert':
            if self.db.fail_insert:
                raise Exception('duplicate key value violates unique constraint')
            self.db.inserted.append((self.name, self.row))
            return type('R', (), {'data': [self.row]})()
        return type('R', (), {'data': self.db.settings.get(self.name, [])})()


class Rpc:
    def __init__(self, db, name, args): self.db, self.name, self.args = db, name, args
    def execute(self):
        self.db.rpcs.append((self.name, self.args))
        return type('R', (), {'data': self.db.rpc_answer})()


class FakeDB:
    def __init__(self, enabled=True, track=True):
        self.settings = {'company_mail_settings': [{'enabled': enabled, 'track_opens': track}]} if enabled is not None else {}
        self.inserted, self.rpcs, self.fail_insert, self.rpc_answer = [], [], False, True

    def table(self, name): return Table(self, name)
    def rpc(self, name, args): return Rpc(self, name, args)


@pytest.fixture(autouse=True)
def fresh(monkeypatch):
    company_mail.clear_caches()
    monkeypatch.setattr(raptor_auth, '_billing_user_id', lambda owner, require_owner=False: 'org-1')


def test_server_mail_is_copied_into_the_inbox_as_readable_text_when_sharing_is_on():
    db = FakeDB()
    html = '<p>Hello <b>Asha</b></p><a href="https://x.test/u">unsubscribe</a><img src="https://srv/track/open?r=1" width="1" height="1">'
    assert company_mail.record_server_mail(ACCOUNT, 'asha@x.test', 'Hi', html, 'campaign:rec-1', 'campaign', 'Spring offer', db=db) is True
    table, row = db.inserted[0]
    assert table == 'company_mail' and row['owner_id'] == 'org-1' and row['created_by'] == 'user-1' and row['source'] == 'server'
    assert row['source_ref'] == 'campaign:rec-1' and row['to_email'] == 'asha@x.test' and row['flow'] == 'campaign' and row['flow_label'] == 'Spring offer'
    assert 'Hello Asha' in row['body'] and '<' not in row['body'] and 'track/open' not in row['body'] and row['tracking'] is True


def test_nothing_is_stored_unless_the_owner_switched_sharing_on_and_desktop_mail_is_left_to_the_desktop():
    off, missing = FakeDB(enabled=False), FakeDB(enabled=None)
    assert company_mail.record_server_mail(ACCOUNT, 'a@x.test', 'S', '<p>x</p>', 'campaign:r2', 'campaign', db=off) is False
    company_mail.clear_caches()
    assert company_mail.record_server_mail(ACCOUNT, 'a@x.test', 'S', '<p>x</p>', 'campaign:r2', 'campaign', db=missing) is False
    on = FakeDB()
    company_mail.clear_caches()
    assert company_mail.record_server_mail({**ACCOUNT, 'provider': 'desktop'}, 'a@x.test', 'S', '<p>x</p>', 'campaign:r3', 'campaign', db=on) is False
    assert company_mail.record_server_mail({**ACCOUNT, 'owner_id': ''}, 'a@x.test', 'S', '<p>x</p>', 'campaign:r3', 'campaign', db=on) is False
    assert off.inserted == [] and missing.inserted == [] and on.inserted == []


def test_tracking_follows_the_second_switch_and_a_failure_never_escapes():
    db = FakeDB(enabled=True, track=False)
    company_mail.record_server_mail(ACCOUNT, 'a@x.test', 'S', '<p>x</p>', 'campaign:r4', 'campaign', db=db)
    assert db.inserted[0][1]['tracking'] is False
    company_mail.clear_caches()
    broken = FakeDB()
    broken.fail_insert = True
    assert company_mail.record_server_mail(ACCOUNT, 'a@x.test', 'S', '<p>x</p>', 'campaign:r5', 'campaign', db=broken) is False   # a duplicate, say: no error


def test_the_body_is_capped_and_long_fields_are_cut():
    db = FakeDB()
    company_mail.record_server_mail(ACCOUNT, 'a@x.test', 'S' * 500, '<p>' + 'word ' * 10000 + '</p>', 'campaign:' + 'x' * 300, 'f' * 100, 'l' * 500, db=db)
    row = db.inserted[0][1]
    assert len(row['subject']) == 300 and len(row['body']) <= 20000 and len(row['source_ref']) == 120 and len(row['flow']) == 60 and len(row['flow_label']) == 160


def test_opens_are_counted_through_the_database_function_and_never_raise():
    db = FakeDB()
    assert company_mail.count_open_ref('campaign:rec-1', 'proxy', db=db) is True
    assert company_mail.count_open_token('0b1c2d3e-0000-4000-8000-000000000001', 'direct', db=db) is True
    assert db.rpcs == [('company_mail_open', {'p_token': None, 'p_ref': 'campaign:rec-1', 'p_via': 'proxy'}),
                       ('company_mail_open', {'p_token': '0b1c2d3e-0000-4000-8000-000000000001', 'p_ref': None, 'p_via': 'direct'})]
    assert company_mail.count_open_token('not-a-token', db=db) is False and len(db.rpcs) == 2                      # never asks the database about junk
    db.rpc_answer = None
    assert company_mail.count_open_ref('x', db=db) is False

    class Down:
        def rpc(self, *a): raise RuntimeError('down')
    assert company_mail.count_open_ref('x', db=Down()) is False and company_mail.count_open_token('0b1c2d3e-0000-4000-8000-000000000001', db=Down()) is False


def test_picture_loaders_that_hide_the_reader_are_marked_as_proxies():
    assert company_mail.via_from_user_agent('Mozilla/5.0 (Windows NT 5.1) AppleWebKit/537.36 GoogleImageProxy') == 'proxy'
    assert company_mail.via_from_user_agent('YahooMailProxy; https://help.yahoo.com/kb/yahoo-mail-proxy-SLN28749.html') == 'proxy'
    assert company_mail.via_from_user_agent('Mozilla/5.0 (iPhone) Mail') == 'direct' and company_mail.via_from_user_agent('') == 'direct'


def test_the_picture_route_answers_a_blank_gif_whatever_happens_and_counts_the_token(monkeypatch):
    seen = []
    monkeypatch.setattr(company_mail, 'count_open_token', lambda token, via='direct', db=None: seen.append((token, via)) or True)
    app = FastAPI()
    app.include_router(email_router.router, prefix='/api/raptor/email')
    client = TestClient(app)
    res = client.get('/api/raptor/email/mail-open/0b1c2d3e-0000-4000-8000-000000000001.gif', headers={'user-agent': 'GoogleImageProxy'})
    assert res.status_code == 200 and res.headers['content-type'] == 'image/gif' and res.content[:6] == b'GIF89a' and 'no-store' in res.headers['cache-control']
    assert seen == [('0b1c2d3e-0000-4000-8000-000000000001', 'proxy')]
    monkeypatch.setattr(company_mail, 'count_open_token', lambda *a, **k: (_ for _ in ()).throw(RuntimeError('x')))


from tests.test_email_providers import CAMPAIGN, _provider_that, loop  # noqa: E402,F401  (the campaign loop fixture)


def test_a_campaign_copies_every_sent_email_into_the_inbox_with_its_tracking_id(loop, monkeypatch):
    calls = []
    monkeypatch.setattr(company_mail, 'record_server_mail', lambda *a, **k: calls.append(a) or True)
    loop.data['email_campaigns'][0] = {**CAMPAIGN, 'name': 'Spring offer'}
    _provider_that(monkeypatch, lambda *a, **k: 'msg-id')
    out = email_router._send_one_batch('camp-1')
    assert out['sent'] == 3 and len(calls) == 3
    account, to, subject, body, ref, flow, label = calls[0]
    assert ref == 'campaign:r0' and flow == 'campaign' and label == 'Spring offer' and to == 'p0@x.test' and 'unsubscribe' in body


def test_a_failing_inbox_copy_never_stops_a_campaign_email(loop, monkeypatch):
    # record_server_mail itself never raises; even a database that is down must leave the send untouched
    monkeypatch.setattr(raptor_auth, '_billing_user_id', lambda *a, **k: (_ for _ in ()).throw(RuntimeError('db down')))
    company_mail.clear_caches()
    _provider_that(monkeypatch, lambda *a, **k: 'msg-id')
    assert email_router._send_one_batch('camp-1')['sent'] == 3
