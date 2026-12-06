"""
tests/test_tick.py - the one scheduled call (raptor/tick.py): the secret, step isolation, the time budget, counts-only answers, the queues it serves.

No network and no database: steps are replaced by fakes and Supabase by a small recorder.
"""
import os

import pytest
from cryptography.fernet import Fernet
from fastapi import FastAPI
from fastapi.testclient import TestClient

os.environ.setdefault('EMAIL_KEY_ENCRYPTION_SECRET', Fernet.generate_key().decode())
os.environ.setdefault('UNSUBSCRIBE_SIGNING_SECRET', 'u' * 40)
os.environ.setdefault('EMAIL_TRACKING_SIGNING_SECRET', 't' * 40)
os.environ.setdefault('APP_BASE_URL', 'https://example.test')
os.environ.setdefault('WHATSAPP_KEY_ENCRYPTION_SECRET', Fernet.generate_key().decode())
os.environ.setdefault('CONTENT_KEY_ENCRYPTION_SECRET', Fernet.generate_key().decode())

from raptor import tick  # noqa: E402

SECRET = 'cron-secret-for-tests-1234567890'


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setenv('AUTOMATION_CRON_SECRET', SECRET)
    app = FastAPI()
    app.include_router(tick.router, prefix='/api/raptor')
    return TestClient(app)


def test_the_secret_is_required_and_compared_safely(client, monkeypatch):
    monkeypatch.setattr(tick, 'STEPS', [('a', lambda: {'sent': 1})])
    assert client.post('/api/raptor/tick').status_code == 401
    assert client.post('/api/raptor/tick', headers={'X-Automation-Secret': 'wrong'}).status_code == 401
    ok = client.post('/api/raptor/tick', headers={'X-Automation-Secret': SECRET})
    assert ok.status_code == 200 and ok.json() == {'a': {'ok': True, 'items': 1}}
    monkeypatch.delenv('AUTOMATION_CRON_SECRET')
    assert client.post('/api/raptor/tick', headers={'X-Automation-Secret': SECRET}).status_code == 500          # not set on the server: refuses everything


def test_one_failing_step_never_stops_the_others_and_the_answer_holds_counts_only():
    seen = []

    def good():
        seen.append('good')
        return {'org-1': {'sent': 2, 'failed': 1}, 'org-2': {'sent': 3}, 'note': 'a name: Asha Rao <asha@x.example>'}

    def boom():
        raise RuntimeError('secret detail: asha@x.example')
    report = tick.run_all([('first', good), ('broken', boom), ('last', lambda: seen.append('last') or {})])
    assert seen == ['good', 'last'] and report == {'first': {'ok': True, 'items': 6}, 'broken': {'ok': False}, 'last': {'ok': True, 'items': 0}}
    assert 'asha' not in str(report) and 'Asha' not in str(report) and 'org-1' not in str(report)


def test_the_time_budget_defers_what_is_left():
    clock = iter([0, 1, 50, 200, 300])                       # started, before 1st, before 2nd (inside the budget), before 3rd (over), ...
    ran = []
    report = tick.run_all([('a', lambda: ran.append('a') or {}), ('b', lambda: ran.append('b') or {}), ('c', lambda: ran.append('c') or {})], budget=100, clock=lambda: next(clock))
    assert ran == ['a', 'b'] and report['c'] == {'deferred': True}


def test_total_adds_whole_numbers_only():
    assert tick._total({'a': 1, 'b': {'c': 2, 'd': [3, 4]}, 'e': True, 'f': 'text', 'g': 1.5}) == 10
    assert tick._total(None) == 0 and tick._total('x') == 0


class Q:
    def __init__(self, rows):
        self.rows = rows

    def select(self, *a, **k):
        return self

    def eq(self, *a, **k):
        return self

    def order(self, *a, **k):
        return self

    def limit(self, n):
        self.rows = self.rows[:n]
        return self

    def execute(self):
        return type('R', (), {'data': self.rows})()


class DB:
    def __init__(self, tables=None, purge=None):
        self.tables, self.purge, self.removed, self.rpcs = tables or {}, purge or [], [], []
        self.storage = self

    def table(self, name):
        return Q(list(self.tables.get(name, [])))

    def rpc(self, name, args):
        self.rpcs.append((name, args))
        return Q(self.purge)

    def from_(self, bucket):
        self.bucket = bucket
        return self

    def remove(self, names):
        self.removed.append((self.bucket, names))


def test_the_queues_are_served_oldest_first_one_organization_once_and_capped():
    rows = [{'owner_id': 'o1'}, {'owner_id': 'o2'}, {'owner_id': 'o1'}, {'owner_id': None}] + [{'owner_id': f'x{i}'} for i in range(40)]
    owners = tick.owners_with_pending(DB({'deal_whatsapp': rows}), 'deal_whatsapp')
    assert owners[:2] == ['o1', 'o2'] and len(owners) == tick.OWNERS_PER_STEP and len(set(owners)) == len(owners) and None not in owners


def test_each_whatsapp_organization_is_served_even_if_one_fails(monkeypatch):
    from raptor.whatsapp import router as wa
    monkeypatch.setattr(tick, '_db', lambda: DB({'deal_whatsapp': [{'owner_id': 'o1'}, {'owner_id': 'o2'}, {'owner_id': 'o3'}]}))
    calls = []

    def dispatch(owner):
        calls.append(owner)
        if owner == 'o2':
            raise RuntimeError('Meta is down')
        return {'sent': 2, 'failed': 0, 'waiting': 1, 'skipped': 0}
    monkeypatch.setattr(wa, '_dispatch_crm_whatsapp', dispatch)
    assert calls == [] and tick.step_whatsapp_crm() == {'o1': {'sent': 2, 'failed': 0, 'waiting': 1, 'skipped': 0}, 'o3': {'sent': 2, 'failed': 0, 'waiting': 1, 'skipped': 0}}
    assert calls == ['o1', 'o2', 'o3']


def test_each_sms_organization_is_served_with_its_own_secret_lookup(monkeypatch):
    from raptor.sms import engine, router as sms
    monkeypatch.setattr(tick, '_db', lambda: DB({'deal_sms': [{'owner_id': 'o1'}, {'owner_id': 'o2'}]}))
    monkeypatch.setattr(sms, '_db', lambda: 'sms-db')
    monkeypatch.setattr(sms, '_public', lambda: 'https://api.example.test')
    seen = []
    monkeypatch.setattr(engine, 'dispatch_crm', lambda db, **kw: (seen.append((db, kw['org_id'], kw['public_api'])), {'sent': 1})[1])
    assert tick.step_sms_crm() == {'o1': {'sent': 1}, 'o2': {'sent': 1}}
    assert seen == [('sms-db', 'o1', 'https://api.example.test'), ('sms-db', 'o2', 'https://api.example.test')]


def test_uncollected_relay_files_are_deleted_through_the_storage_api(monkeypatch):
    db = DB(purge=['user-1/a/old.pdf', 'user-2/b/old.pdf'])
    monkeypatch.setattr(tick, '_db', lambda: db)
    assert tick.step_relay_files() == {'removed': 2}
    assert db.rpcs == [('relay_purge_attachments', {'p_days': 7})] and db.removed == [('relay-attachments', ['user-1/a/old.pdf', 'user-2/b/old.pdf'])]
    quiet = DB(purge=[])
    monkeypatch.setattr(tick, '_db', lambda: quiet)
    assert tick.step_relay_files() == {'removed': 0} and quiet.removed == []


def test_the_real_server_mounts_it():
    # (read as text: importing main needs every venture's packages, which this test does not)
    source = open(os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), 'main.py'), encoding='utf-8').read()
    assert 'from raptor.tick import router as tick_router' in source and 'app.include_router(tick_router, prefix="/api/raptor"' in source
