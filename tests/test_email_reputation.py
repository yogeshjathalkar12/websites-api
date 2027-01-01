"""raptor/email/reputation.py: trouble with a lookup is never shown as a problem of the domain, and the scheduled run looks at each mailbox once a day."""
import json
import socket
from datetime import datetime, timedelta, timezone

import pytest

import tests.test_whatsapp_crm_dispatch  # noqa: F401  (sets the keys the modules need before they are imported)
from raptor.email import reputation as rep

ACCOUNT = {'id': 'a', 'from_email': 'me@x.test'}


def answer(monkeypatch, body=None, error=None):
    class R:
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def read(self): return json.dumps(body).encode()

    def go(url, timeout=0):
        if error:
            raise error
        return R()
    monkeypatch.setattr(rep.urllib.request, 'urlopen', go)


def blocklist(monkeypatch, result):
    def go(host):
        if isinstance(result, Exception):
            raise result
        return result
    monkeypatch.setattr(rep.socket, 'gethostbyname', go)


def test_missing_found_and_could_not_look(monkeypatch):
    blocklist(monkeypatch, socket.gaierror(socket.EAI_NONAME, 'no such name'))
    answer(monkeypatch, {'Status': 0, 'Answer': [{'type': 16, 'data': '"v=spf1 -all"'}]})
    assert rep.check_domain_authentication(ACCOUNT)['spf']['status'] == 'ok'
    for body in ({'Status': 3}, {'Status': 0}):
        answer(monkeypatch, body)
        got = rep.check_domain_authentication(ACCOUNT)
        assert (got['spf']['status'], got['dmarc']['status'], got['blocklist']['status']) == ('warning', 'warning', 'ok')
    for kw in ({'body': {'Status': 2}}, {'error': TimeoutError()}):
        answer(monkeypatch, **kw)
        got = rep.check_domain_authentication(ACCOUNT)
        assert (got['spf']['status'], got['dmarc']['status']) == ('unknown', 'unknown')


@pytest.mark.parametrize('result,listed', [('127.0.1.2', True), ('127.255.255.254', None), ('127.0.1.255', None), ('10.0.0.1', None), (socket.gaierror(socket.EAI_NONAME, 'x'), False),
                                           (socket.gaierror(socket.EAI_AGAIN, 'x'), None), (OSError(), None)])
def test_the_blocklist_refusing_to_answer_is_not_a_listing(monkeypatch, result, listed):
    blocklist(monkeypatch, result)
    assert rep._is_domain_blocklisted('x.test') is listed


def test_each_mailbox_once_a_day_oldest_first(monkeypatch):
    now = datetime.now(timezone.utc)
    data = {'email_accounts': [{'id': i} for i in 'abcde'],
            'email_reputation_status': [{'account_id': i, 'checked_at': (now - timedelta(hours=h)).isoformat()} for i, h in (('a', 1), ('b', 30), ('c', 50), ('d', 25))]}

    class Q:
        def __init__(self, rows): self.rows = rows
        def __getattr__(self, name): return lambda *a, **k: self
        def execute(self): return type('R', (), {'data': self.rows})()
    monkeypatch.setattr(rep, 'supabase', type('Db', (), {'table': lambda self, t: Q(data[t])})())
    seen = []

    def check(account):
        seen.append(account['id'])
        if account['id'] == 'c':
            raise RuntimeError('boom')
    monkeypatch.setattr(rep, 'check_and_store', check)
    assert rep.check_due(limit=3) == {'checked': 2} and seen == ['e', 'c', 'b']


def test_a_lookup_that_fails_keeps_what_was_known(monkeypatch):
    saved, told = [], []

    class Q:
        def __getattr__(self, name): return lambda *a, **k: self
        def upsert(self, row, **k): saved.append((row['check_type'], row['status'])); return self
        def execute(self): return type('R', (), {'data': [{'check_type': 'spf', 'status': 'warning'}, {'check_type': 'dmarc', 'status': 'warning'}]})()
    monkeypatch.setattr(rep, 'supabase', type('Db', (), {'table': lambda self, t: Q()})())
    monkeypatch.setattr(rep, '_notify_owner', lambda owner, kind, status, detail: told.append((kind, status)))
    monkeypatch.setattr(rep, 'run_full_check', lambda a: {'spf': {'status': 'unknown', 'detail': ''}, 'dmarc': {'status': 'ok', 'detail': ''}, 'blocklist': {'status': 'unknown', 'detail': ''}})
    rep.check_and_store({**ACCOUNT, 'owner_id': 'o'})
    assert saved == [('dmarc', 'ok'), ('blocklist', 'unknown')] and told == [('dmarc', 'ok')]
