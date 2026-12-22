"""The server sends through the Cloudflare mail gateway when MAIL_GATEWAY_URL and MAIL_GATEWAY_SECRET are set (cloudflare/mail-gateway/worker.js).
The gateway is replaced by stand-in answers here; the Worker's own protocol code is tested by cloudflare/mail-gateway/worker.test.mjs."""
import json

import pytest

from raptor.email import providers

CONFIG = {'host': 'smtp.gmail.com', 'port': 587, 'username': 'me@gmail.com', 'security': 'starttls', 'password': 'app-password'}


class Reply:
    def __init__(self, data, status=200):
        self._data, self.status_code = data, status

    def json(self):
        if isinstance(self._data, Exception):
            raise self._data
        return self._data


@pytest.fixture
def gateway(monkeypatch):
    monkeypatch.setenv('MAIL_GATEWAY_URL', 'https://gw.example.workers.dev/')
    monkeypatch.setenv('MAIL_GATEWAY_SECRET', 'secret-value')
    monkeypatch.setattr(providers, '_assert_public_host', lambda host: None)
    sent = []
    answer = {'value': Reply({'ok': True, 'code': 250, 'detail': 'queued'})}

    def post(url, data=None, timeout=None, headers=None):
        sent.append({'url': url, 'payload': json.loads(data), 'headers': headers, 'timeout': timeout})
        return answer['value']
    import requests
    monkeypatch.setattr(requests, 'post', post)
    # a direct SMTP connection must never be attempted while a gateway is configured
    monkeypatch.setattr(providers.smtplib, 'SMTP', lambda *a, **k: (_ for _ in ()).throw(AssertionError('direct SMTP used')))
    monkeypatch.setattr(providers.smtplib, 'SMTP_SSL', lambda *a, **k: (_ for _ in ()).throw(AssertionError('direct SMTP used')))
    return sent, answer


def provider():
    return providers.SmtpProvider(dict(CONFIG))


def test_a_configured_gateway_switches_smtp_on_and_nothing_else_does(monkeypatch):
    monkeypatch.delenv('MAIL_GATEWAY_URL', raising=False)
    monkeypatch.delenv('MAIL_GATEWAY_SECRET', raising=False)
    monkeypatch.delenv('EMAIL_SMTP_ENABLED', raising=False)
    assert providers.gateway_configured() is False and providers.smtp_enabled() is False
    monkeypatch.setenv('MAIL_GATEWAY_URL', 'https://gw.example.workers.dev')
    assert providers.gateway_configured() is False                       # a URL without the secret is not enough
    monkeypatch.setenv('MAIL_GATEWAY_SECRET', 's')
    assert providers.gateway_configured() is True and providers.smtp_enabled() is True


def test_sending_posts_one_message_to_the_gateway_and_returns_its_message_id(gateway):
    sent, _ = gateway
    message_id = provider().send('me@gmail.com', 'Ravi', 'buyer@acme.com', 'Quick question', '<p>Hello <a href="https://x.test/u">unsubscribe</a></p>')
    call = sent[0]
    assert call['url'] == 'https://gw.example.workers.dev/send' and call['headers']['X-Gateway-Secret'] == 'secret-value'
    assert call['payload']['to'] == ['buyer@acme.com'] and call['payload']['from'] == 'me@gmail.com' and call['payload']['password'] == 'app-password'
    assert (call['payload']['host'], call['payload']['port'], call['payload']['security']) == ('smtp.gmail.com', 587, 'starttls')
    assert 'Subject: Quick question' in call['payload']['message'] and f'Message-ID: {message_id}' in call['payload']['message']
    assert 'text/html' in call['payload']['message'] and 'text/plain' in call['payload']['message']


def test_checking_a_mailbox_signs_in_through_the_gateway_without_sending(gateway):
    sent, answer = gateway
    provider().check_connection()
    assert sent[0]['url'].endswith('/verify') and 'message' not in sent[0]['payload']
    answer['value'] = Reply({'ok': False, 'stage': 'auth', 'code': 535, 'detail': 'no'})
    with pytest.raises(RuntimeError, match='rejected the username or password'):
        provider().check_connection()


@pytest.mark.parametrize('answer, error, text', [
    ({'ok': False, 'stage': 'auth', 'code': 535, 'detail': 'x'}, RuntimeError, 'rejected the username or password'),
    ({'ok': False, 'stage': 'tls', 'code': 0, 'detail': 'no STARTTLS'}, RuntimeError, 'Secure connection'),
    ({'ok': False, 'stage': 'connect', 'code': 0, 'detail': 'timed out'}, providers.ProviderUnavailable, 'Could not reach'),
    ({'ok': False, 'stage': 'rcpt', 'code': 550, 'detail': 'no such user'}, RuntimeError, 'refused the message: 550'),
    ({'ok': False, 'stage': 'data', 'code': 421, 'detail': 'too many messages, slow down'}, providers.ProviderRateLimited, '421'),
    ({'ok': False, 'stage': 'data', 'code': 552, 'detail': 'Daily user sending quota exceeded'}, providers.ProviderRateLimited, 'quota'),
    ({'ok': False, 'stage': 'rcpt', 'code': 450, 'detail': 'mailbox busy'}, providers.ProviderUnavailable, 'try again later'),
])
def test_each_gateway_failure_becomes_the_same_error_the_direct_path_raises(gateway, answer, error, text):
    _, state = gateway
    state['value'] = Reply(answer)
    with pytest.raises(error, match=text):
        provider().send('me@gmail.com', 'Ravi', 'buyer@acme.com', 'Hi', '<p>Hi</p>')


def test_a_gateway_that_is_down_or_misconfigured_never_marks_a_recipient_failed(gateway, monkeypatch):
    import requests
    _, state = gateway
    state['value'] = Reply({}, status=401)
    with pytest.raises(providers.ProviderUnavailable, match='secret'):
        provider().send('me@gmail.com', 'R', 'b@acme.com', 'Hi', '<p>Hi</p>')
    state['value'] = Reply(ValueError('not json'))
    with pytest.raises(providers.ProviderUnavailable, match='could not read'):
        provider().send('me@gmail.com', 'R', 'b@acme.com', 'Hi', '<p>Hi</p>')
    monkeypatch.setattr(requests, 'post', lambda *a, **k: (_ for _ in ()).throw(requests.ConnectionError('down')))
    with pytest.raises(providers.ProviderUnavailable, match='could not be reached'):
        provider().send('me@gmail.com', 'R', 'b@acme.com', 'Hi', '<p>Hi</p>')


def test_files_are_refused_when_the_sender_of_the_mailbox_is_not_known(gateway):
    with pytest.raises(providers.AttachmentsNotSupported):
        provider().send('me@gmail.com', 'R', 'b@acme.com', 'Hi', '<p>Hi</p>', attachments=[{'path': 'x/y', 'name': 'a.pdf'}])
