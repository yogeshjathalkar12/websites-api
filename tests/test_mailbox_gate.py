"""
tests/test_mailbox_gate.py — more than one mailbox needs approval: what the server does with the database's answer.

No network or database.
"""
import os

import pytest
from cryptography.fernet import Fernet
from fastapi import HTTPException

os.environ.setdefault('EMAIL_KEY_ENCRYPTION_SECRET', Fernet.generate_key().decode())
os.environ.setdefault('UNSUBSCRIBE_SIGNING_SECRET', 'u' * 40)
os.environ.setdefault('EMAIL_TRACKING_SIGNING_SECRET', 't' * 40)
os.environ.setdefault('APP_BASE_URL', 'https://example.test')

from raptor.email import router as email_router, warmup  # noqa: E402
from raptor.utility import raptor_auth  # noqa: E402
from tests.test_email_providers import FakeDB  # noqa: E402

ACCOUNT = {'id': 'a1', 'owner_id': 'u1', 'daily_cap': 20, 'warmup_target': 20, 'warmup_started_at': '2026-01-01T00:00:00+00:00',
           'timezone': 'UTC'}


class Answer:
    def __init__(self, data=None, error=None):
        self.data, self.error = data, error

    def execute(self):
        if self.error:
            raise self.error
        return self


class RpcDB(FakeDB):
    def __init__(self, answer, data=None):
        super().__init__(data)
        self.answer, self.asked = answer, []

    def rpc(self, name, args):
        self.asked.append((name, args))
        return Answer(error=self.answer) if isinstance(self.answer, Exception) else Answer(self.answer)


def use(monkeypatch, answer, others=(), sent=None):
    db = RpcDB(answer, {'email_accounts': [ACCOUNT, *({'id': o, 'timezone': 'UTC'} for o in others)]})
    monkeypatch.setattr(warmup, 'supabase', db)
    monkeypatch.setattr(warmup, 'sent_today_count', lambda account: (sent or {}).get(account['id'], 0))
    return db


def test_no_rule_installed_means_the_ordinary_ramp(monkeypatch):
    use(monkeypatch, Exception("{'code': 'PGRST202', 'message': 'Could not find the function'}"))
    assert warmup.todays_allowed_volume(ACCOUNT) == 20


def test_a_blocked_mailbox_may_send_nothing(monkeypatch):
    db = use(monkeypatch, {'blocked': True})
    assert warmup.todays_allowed_volume(ACCOUNT) == 0
    assert db.asked == [('email_account_send_limit', {'p_account': 'a1'})]


def test_when_the_rule_cannot_be_asked_the_mail_waits(monkeypatch):
    use(monkeypatch, ConnectionError('down'))
    assert warmup.todays_allowed_volume(ACCOUNT) == 0
    assert warmup.send_limit(ACCOUNT)['unknown'] is True


@pytest.mark.parametrize('others_sent, allowed', [(0, 20), (15, 15), (29, 1), (30, 0), (99, 0)])
def test_the_daily_number_is_shared_between_all_of_them(monkeypatch, others_sent, allowed):
    use(monkeypatch, {'blocked': False, 'shared_cap': 30}, others=('a2',), sent={'a2': others_sent, 'a1': 3})
    assert warmup.todays_allowed_volume(ACCOUNT) == allowed


def test_one_mailbox_has_no_shared_number(monkeypatch):
    use(monkeypatch, {'blocked': False, 'shared_cap': None}, sent={'a2': 500})
    assert warmup.todays_allowed_volume(ACCOUNT) == 20


class Refusing(FakeDB):
    def __init__(self, error):
        super().__init__({'raptor_users': [{'plan': 'Brain'}]})
        self.error = error

    def table(self, name):
        query = super().table(name)
        if name == 'email_accounts':
            error = self.error

            def insert(row):
                raise error
            query.insert = insert
        return query


def create(monkeypatch, error):
    db = Refusing(error)
    monkeypatch.setattr(email_router, 'supabase', db)
    monkeypatch.setattr(raptor_auth, 'supabase', db)
    return email_router.create_account({'provider': 'desktop', 'label': 'L', 'from_email': 'me@x.test', 'from_name': 'Me',
                                        'accepted_risks_version': email_router.RISKS_VERSION}, user_id='u1')


def test_the_databases_refusal_reaches_the_customer_in_its_own_words(monkeypatch):
    error = Exception("{'code': 'P0001', 'message': 'MAILBOX_APPROVAL: Your approval allows 2 mailboxes. Remove one first.'}")
    with pytest.raises(HTTPException) as err:
        create(monkeypatch, error)
    assert err.value.status_code == 403 and err.value.detail == 'Your approval allows 2 mailboxes. Remove one first.'


def test_any_other_database_error_is_not_turned_into_that_message(monkeypatch):
    with pytest.raises(RuntimeError):
        create(monkeypatch, RuntimeError('connection reset'))
