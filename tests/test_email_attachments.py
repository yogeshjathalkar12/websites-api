"""
tests/test_email_attachments.py - files that go with web-written email: only the desktop relay can carry them, the list may only name the sender's own files,
and an email is never sent WITHOUT the files chosen for it.

No network or database: the same fake Supabase as the provider tests.
"""
import os

import pytest
from cryptography.fernet import Fernet

os.environ.setdefault('EMAIL_KEY_ENCRYPTION_SECRET', Fernet.generate_key().decode())
os.environ.setdefault('UNSUBSCRIBE_SIGNING_SECRET', 'u' * 40)
os.environ.setdefault('EMAIL_TRACKING_SIGNING_SECRET', 't' * 40)
os.environ.setdefault('APP_BASE_URL', 'https://example.test')

from raptor.email import providers  # noqa: E402
from raptor.utility import raptor_auth  # noqa: E402
from raptor.email import router as email_router  # noqa: E402
from tests.test_email_providers import FakeDB  # noqa: E402

ACCOUNT = {'id': 'acct-d', 'owner_id': 'user-1', 'from_email': 'me@example.com', 'from_name': 'Me', 'provider': 'desktop',
           'encrypted_api_key': '', 'daily_cap': 10, 'warmup_target': 20}
FILE = {'path': 'user-1/abc/Case study.pdf', 'name': 'Case study.pdf', 'size': 1234, 'mime': 'application/pdf'}


@pytest.fixture(autouse=True)
def smtp_off(monkeypatch):
    monkeypatch.delenv('EMAIL_SMTP_ENABLED', raising=False)


@pytest.fixture
def db(monkeypatch):
    fake = FakeDB()
    monkeypatch.setattr(raptor_auth, 'supabase', fake)
    monkeypatch.setattr(email_router, 'supabase', fake)
    return fake


def test_the_relay_row_lists_the_files_and_a_plain_email_has_no_such_column(db):
    p = providers.get_provider(ACCOUNT)
    p.send('me@example.com', 'Me', 'a@x.example', 'S', '<p>x</p>')
    p.send('me@example.com', 'Me', 'b@x.example', 'S', '<p>x</p>', attachments=[FILE])
    plain, with_files = db.inserted('email_relay_queue')
    assert 'attachments' not in plain                                                       # exactly as before for mail without files
    assert with_files['attachments'] == [FILE]


def test_a_list_may_only_name_the_senders_own_files(db):
    p = providers.get_provider(ACCOUNT)
    for bad in ({**FILE, 'path': 'user-2/abc/secret.pdf'}, {**FILE, 'path': 'user-1/../user-2/x.pdf'}, {**FILE, 'path': 'user-1/folder/'}, {'name': 'no path'}, 'not a dict'):
        with pytest.raises(providers.AttachmentsNotSupported):
            p.send('me@example.com', 'Me', 'a@x.example', 'S', '<p>x</p>', attachments=[bad])
    with pytest.raises(providers.AttachmentsNotSupported, match='At most 5'):
        p.send('me@example.com', 'Me', 'a@x.example', 'S', '<p>x</p>', attachments=[FILE] * 6)
    assert db.inserted('email_relay_queue') == []                                           # nothing was queued by any refused try


def test_sending_from_the_server_refuses_files_instead_of_dropping_them(monkeypatch):
    monkeypatch.setenv('EMAIL_SMTP_ENABLED', 'true')
    smtp = providers.SmtpProvider.__new__(providers.SmtpProvider)
    with pytest.raises(providers.AttachmentsNotSupported, match='desktop app'):
        smtp.send('me@example.com', 'Me', 'a@x.example', 'S', '<p>x</p>', attachments=[FILE])


# ───────────────────────── the campaign send loop ─────────────────────────

from tests.test_email_providers import CAMPAIGN, _provider_that, loop  # noqa: E402,F401  (the loop fixture and its helpers)


def test_a_campaign_with_files_hands_them_to_the_sender_with_every_email(loop, monkeypatch):
    seen = []
    loop.data['email_campaigns'][0] = {**CAMPAIGN, 'attachments': [FILE]}
    _provider_that(monkeypatch, lambda *a, **k: (seen.append(k), 'msg-id')[1])
    out = email_router._send_one_batch('camp-1')
    assert out['sent'] == 3 and seen == [{'attachments': [FILE]}] * 3


def test_a_campaign_without_files_calls_the_sender_exactly_as_before(loop, monkeypatch):
    seen = []
    loop.data['email_campaigns'][0] = dict(CAMPAIGN)
    _provider_that(monkeypatch, lambda *a, **k: (seen.append((len(a), k)), 'msg-id')[1])
    assert email_router._send_one_batch('camp-1')['sent'] == 3 and seen == [(5, {})] * 3


def test_a_sender_that_cannot_carry_files_fails_the_email_it_never_sends_it_bare(loop, monkeypatch):
    loop.data['email_campaigns'][0] = {**CAMPAIGN, 'attachments': [FILE]}

    def refuse(*a, **k):
        raise providers.AttachmentsNotSupported('Files can only go with email that is sent through your desktop app.')
    _provider_that(monkeypatch, refuse)
    out = email_router._send_one_batch('camp-1')
    assert out['sent'] == 0 and out['failed'] == 3
