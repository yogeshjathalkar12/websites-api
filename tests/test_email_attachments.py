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


# ───────────────────────── mail the SERVER sends carries the files too ─────────────────────────

import email  # noqa: E402
import email.policy  # noqa: E402

PDF = b'%PDF-1.4\n' + b'x' * 2000
PNG = b'\x89PNG\r\n\x1a\n' + b'y' * 500
SMTP_ACCOUNT = {'id': 'acct-s', 'owner_id': 'user-1', 'from_email': 'me@example.com', 'from_name': 'Me', 'provider': 'smtp', 'api_key': 'pw',
                'smtp_config': {'host': 'smtp.example.com', 'port': 587, 'username': 'me@example.com', 'security': 'starttls'}}


class Bucket:
    def __init__(self, files, errors):
        self.files, self.errors, self.asked = files, errors, []

    def from_(self, name):
        assert name == 'relay-attachments'
        return self

    def download(self, path):
        self.asked.append(path)
        if path in self.errors:
            raise self.errors[path]
        return self.files[path]


class Storage:
    def __init__(self, files=None, errors=None):
        self.storage = Bucket(files or {}, errors or {})


@pytest.fixture
def server_mail(monkeypatch):
    """A server mailbox that sends through the gateway; what the gateway is asked to send is collected."""
    providers._file_cache.clear()
    monkeypatch.setenv('MAIL_GATEWAY_URL', 'https://gw.example')
    monkeypatch.setenv('MAIL_GATEWAY_SECRET', 's' * 30)
    monkeypatch.setattr(providers, '_assert_public_host', lambda host: None)
    sent = []
    monkeypatch.setattr(providers, '_gateway_call', lambda path, payload: (sent.append(payload), {'ok': True})[1])
    return sent


def smtp_provider(files=None, errors=None, user='user-1'):
    store = Storage(files, errors)
    return providers.SmtpProvider({**SMTP_ACCOUNT['smtp_config'], 'password': 'pw'}, user_id=user, db=store), store


def test_the_server_attaches_the_files_to_the_finished_message(server_mail):
    pdf = {**FILE, 'size': len(PDF)}
    png = {'path': 'user-1/abc/Logo.PNG', 'name': 'Logo.PNG', 'size': len(PNG), 'mime': ''}
    p, _ = smtp_provider({pdf['path']: PDF, png['path']: PNG})
    p.send('me@example.com', 'Me', 'a@x.example', 'Hello', '<p>Hi <b>there</b></p>', attachments=[pdf, png])
    msg = email.message_from_string(server_mail[0]['message'], policy=email.policy.default)
    assert msg.get_content_type() == 'multipart/mixed'
    kinds = [(a.get_filename(), a.get_content_type(), a.get_content()) for a in msg.iter_attachments()]
    assert kinds == [('Case study.pdf', 'application/pdf', PDF), ('Logo.PNG', 'image/png', PNG)]
    body = msg.get_body(preferencelist=('html',))
    assert '<b>there</b>' in body.get_content()                                           # the HTML body and its plain-text twin are still there
    assert msg.get_body(preferencelist=('plain',)) is not None


def test_mail_without_files_is_exactly_what_it_was(server_mail):
    p, store = smtp_provider()
    p.send('me@example.com', 'Me', 'a@x.example', 'Hello', '<p>Hi</p>')
    msg = email.message_from_string(server_mail[0]['message'], policy=email.policy.default)
    assert msg.get_content_type() == 'multipart/alternative' and not list(msg.iter_attachments()) and store.storage.asked == []


def test_one_file_is_fetched_once_for_a_whole_campaign(server_mail):
    pdf = {**FILE, 'size': len(PDF)}
    p, store = smtp_provider({pdf['path']: PDF})
    for i in range(3):
        p.send('me@example.com', 'Me', f'p{i}@x.example', 'S', '<p>x</p>', attachments=[pdf])
    assert len(server_mail) == 3 and store.storage.asked == [pdf['path']]


def test_files_over_the_gateway_size_are_refused_before_anything_is_fetched_or_sent(server_mail):
    big = {**FILE, 'size': 700 * 1024}                                                      # over the 600 KB a free Worker is trusted with
    p, store = smtp_provider({big['path']: PDF})
    with pytest.raises(providers.AttachmentsNotSupported, match='desktop app'):
        p.send('me@example.com', 'Me', 'a@x.example', 'S', '<p>x</p>', attachments=[big])
    assert store.storage.asked == [] and server_mail == []
    # a list that LIES about its size is caught by the real size
    liar = {**FILE, 'size': 10}
    p2, _ = smtp_provider({liar['path']: b'%PDF-' + b'z' * (700 * 1024)})
    with pytest.raises(providers.AttachmentsNotSupported, match='in all'):
        p2.send('me@example.com', 'Me', 'a@x.example', 'S', '<p>x</p>', attachments=[liar])
    assert server_mail == []


def test_the_gateway_limit_can_be_raised_for_a_paid_worker_but_never_past_the_ceiling(server_mail, monkeypatch):
    f = {**FILE, 'size': 1200 * 1024}
    data = b'%PDF-' + b'k' * (1200 * 1024)
    p, _ = smtp_provider({f['path']: data})
    monkeypatch.setenv('MAIL_GATEWAY_MAX_FILE_KB', '1500')
    p.send('me@example.com', 'Me', 'a@x.example', 'S', '<p>x</p>', attachments=[f])
    assert len(server_mail) == 1
    monkeypatch.setenv('MAIL_GATEWAY_MAX_FILE_KB', '999999')
    assert providers._server_file_limit() == 2048 * 1024
    monkeypatch.setenv('MAIL_GATEWAY_MAX_FILE_KB', 'abc')
    assert providers._server_file_limit() == 600 * 1024


def test_without_the_gateway_a_bigger_file_may_go_by_direct_smtp(monkeypatch):
    providers._file_cache.clear()
    monkeypatch.delenv('MAIL_GATEWAY_URL', raising=False)
    monkeypatch.delenv('MAIL_GATEWAY_SECRET', raising=False)
    monkeypatch.setattr(providers, '_assert_public_host', lambda host: None)
    big = b'%PDF-' + b'q' * (4 * 1024 * 1024)
    f = {**FILE, 'size': len(big)}
    got = []

    class Server:
        def send_message(self, msg, from_addr, to_addrs): got.append(msg)
        def quit(self): pass
    p, _ = smtp_provider({f['path']: big})
    monkeypatch.setattr(p, '_connect', lambda: Server())
    p.send('me@example.com', 'Me', 'a@x.example', 'S', '<p>x</p>', attachments=[f])
    assert [a.get_filename() for a in got[0].iter_attachments()] == ['Case study.pdf']


@pytest.mark.parametrize('name,data,why', [
    ('virus.exe', b'MZ' + b'0' * 100, 'not a kind of file'),
    ('fake.pdf', b'just some words', 'not the kind of file'),
    ('photo.png', PDF, 'not the kind of file'),
    ('sheet.xlsx', b'plain', 'not the kind of file'),
    ('notes.txt', b'abc\x00def', 'not the kind of file'),
])
def test_only_real_documents_and_pictures_are_attached(server_mail, name, data, why):
    f = {'path': f'user-1/abc/{name}', 'name': name, 'size': len(data), 'mime': ''}
    p, _ = smtp_provider({f['path']: data})
    with pytest.raises(providers.AttachmentsNotSupported, match=why):
        p.send('me@example.com', 'Me', 'a@x.example', 'S', '<p>x</p>', attachments=[f])
    assert server_mail == []


def test_the_senders_own_folder_the_five_file_limit_and_an_unknown_sender_are_enforced(server_mail):
    p, store = smtp_provider({'user-2/abc/secret.pdf': PDF})
    with pytest.raises(providers.AttachmentsNotSupported, match='own folder'):
        p.send('me@example.com', 'Me', 'a@x.example', 'S', '<p>x</p>', attachments=[{**FILE, 'path': 'user-2/abc/secret.pdf'}])
    with pytest.raises(providers.AttachmentsNotSupported, match='At most 5'):
        p.send('me@example.com', 'Me', 'a@x.example', 'S', '<p>x</p>', attachments=[FILE] * 6)
    nobody, _ = smtp_provider({FILE['path']: PDF}, user=None)
    with pytest.raises(providers.AttachmentsNotSupported, match='not known'):
        nobody.send('me@example.com', 'Me', 'a@x.example', 'S', '<p>x</p>', attachments=[FILE])
    assert store.storage.asked == [] and server_mail == []


def test_a_missing_file_stops_that_email_but_a_storage_hiccup_only_makes_the_campaign_wait(server_mail):
    pdf = {**FILE, 'size': len(PDF)}
    gone, _ = smtp_provider(errors={pdf['path']: Exception('{"statusCode":"404","error":"Object not found"}')})
    with pytest.raises(providers.AttachmentsNotSupported, match='no longer stored'):
        gone.send('me@example.com', 'Me', 'a@x.example', 'S', '<p>x</p>', attachments=[pdf])
    providers._file_cache.clear()
    down, _ = smtp_provider(errors={pdf['path']: ConnectionError('connection reset')})
    with pytest.raises(providers.ProviderRateLimited):                                      # ProviderUnavailable: the campaign pauses and tries later
        down.send('me@example.com', 'Me', 'a@x.example', 'S', '<p>x</p>', attachments=[pdf])
    assert server_mail == []


def test_the_factory_gives_the_server_mailbox_its_owner_so_files_can_be_checked(monkeypatch):
    monkeypatch.setattr(providers, '_assert_public_host', lambda host: None)
    assert providers.get_provider(SMTP_ACCOUNT).user_id == 'user-1'


def test_file_names_cannot_smuggle_headers_or_paths():
    assert providers._safe_filename('a\r\nBcc: x@y.z.pdf') == 'aBcc x@y.z.pdf'
    assert providers._safe_filename('../../etc/passwd.txt') == 'passwd.txt'
    assert providers._safe_filename('') == 'file' and providers._safe_filename('   ...') == 'file'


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


def test_a_campaign_whose_files_cannot_go_from_the_server_is_held_before_any_recipient_is_touched(loop, monkeypatch):
    seen = []
    monkeypatch.setenv('MAIL_GATEWAY_URL', 'https://gw.example')
    monkeypatch.setenv('MAIL_GATEWAY_SECRET', 's' * 30)
    big = {**FILE, 'size': 3 * 1024 * 1024}
    loop.data['email_campaigns'][0] = {**CAMPAIGN, 'attachments': [big], 'email_accounts': {**CAMPAIGN['email_accounts'], 'owner_id': 'user-1'}}
    _provider_that(monkeypatch, lambda *a, **k: (seen.append(k), 'msg-id')[1])
    out = email_router._send_one_batch('camp-1')
    assert out['skipped'] == 'attachments_not_allowed' and 'desktop app' in out['detail'] and seen == []
    assert loop.updates('email_campaign_recipients') == []                                  # nobody was marked failed
    with pytest.raises(email_router.HTTPException) as caught:                                # the Send button says why
        loop.data['email_campaigns'][0]['email_accounts']['owner_id'] = 'user-1'
        email_router.trigger_send('camp-1', user_id='user-1')
    assert caught.value.status_code == 400 and 'desktop app' in caught.value.detail


def test_the_upfront_check_names_the_reason_and_passes_good_lists():
    assert providers.attachment_problem('user-1', [{**FILE, 'size': 1000}]) == ''
    assert 'own folder' in providers.attachment_problem('user-1', [{**FILE, 'path': 'user-2/a/b.pdf'}])
    assert 'not a kind of file' in providers.attachment_problem('user-1', [{**FILE, 'path': 'user-1/a/run.exe', 'name': 'run.exe'}])
    assert 'At most 5' in providers.attachment_problem('user-1', [FILE] * 6)
