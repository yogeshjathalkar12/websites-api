"""A mailbox that works while its owner's PC is off (raptor/email/away.py), against real IMAP and SMTP servers on this computer. The database is a stand-in;
its own rules are tested in the desktop repository (tests/test_mail_when_pc_off_sql.py)."""
import email
import email.policy
import os
import re
import socket
import socketserver
import threading
from datetime import datetime, timedelta, timezone

import pytest
from cryptography.fernet import Fernet
from fastapi import HTTPException

os.environ.setdefault('EMAIL_KEY_ENCRYPTION_SECRET', Fernet.generate_key().decode())

from raptor.email import away, inbox_reading, key_vault, providers  # noqa: E402
from tests.test_smtp_live_protocol import _start, certs, trust_test_cert  # noqa: E402,F401

ME, PW, NOW = 'me@example.com', 'right-password', datetime.now(timezone.utc)


class Imap(socketserver.ThreadingTCPServer):
    allow_reuse_address = daemon_threads = True

    def __init__(self, tls, mails, breaks=''):
        super().__init__(('127.0.0.1', 0), ImapHandler)
        self.tls, self.mails, self.breaks, self.seen = tls, mails, breaks, []
        threading.Thread(target=self.serve_forever, daemon=True).start()


class ImapHandler(socketserver.StreamRequestHandler):
    def handle(self):
        srv, sock = self.server, self.server.tls.wrap_socket(self.request, server_side=True)
        read, say = sock.makefile('rb'), lambda b: sock.sendall(b if isinstance(b, bytes) else b.encode())
        say('* OK ready\r\n')
        try:
            for line in read:
                tag, cmd = line.decode().rstrip('\r\n').split(' ', 1)
                srv.seen.append(re.sub(r'^LOGIN .*', 'LOGIN', cmd))
                if cmd.startswith('CAPABILITY'):
                    say(f'* CAPABILITY IMAP4rev1\r\n{tag} OK done\r\n')
                elif cmd.startswith('LOGIN'):
                    say(f'{tag} OK done\r\n' if PW in cmd else f'{tag} NO [AUTHENTICATIONFAILED] Invalid credentials\r\n')
                elif cmd.startswith(('EXAMINE', 'SELECT')):
                    say(f'* {len(srv.mails)} EXISTS\r\n* OK [UIDVALIDITY 7] ok\r\n{tag} OK [READ-ONLY]\r\n')
                elif cmd.startswith('UID SEARCH'):
                    if srv.breaks == 'search':
                        return
                    first = int(re.search(r'UID (\d+):', cmd.replace('UID SEARCH', '')).group(1))
                    uids = [u for u in srv.mails if u >= first] or list(srv.mails)[-1:]        # "n:*" always names the last one
                    say(f"* SEARCH {' '.join(map(str, uids))}\r\n{tag} OK done\r\n")
                elif cmd.startswith('UID FETCH'):
                    uid = int(cmd.split()[2])
                    when, raw = srv.mails[uid]
                    say(f'* 1 FETCH (UID {uid} INTERNALDATE "{when.strftime("%d-%b-%Y %H:%M:%S +0000")}" BODY[]<0> {{{len(raw)}}}\r\n'.encode() + raw + f')\r\n{tag} OK done\r\n'.encode())
                elif cmd.startswith('LOGOUT'):
                    return say(f'* BYE\r\n{tag} OK done\r\n')
        except OSError:
            pass


def msg(sender, subject, body, **headers):
    top = ''.join(f"{k.replace('_', '-')}: {v}\r\n" for k, v in headers.items())
    return f'From: {sender}\r\nTo: {ME}\r\nSubject: {subject}\r\n{top}\r\n{body}\r\n'.encode()


BOUNCE = (b'From: Mail Delivery System <mailer-daemon@example.com>\r\nSubject: Undeliverable: Hello\r\nMIME-Version: 1.0\r\nContent-Type: multipart/report; report-type=delivery-status; boundary=b\r\n\r\n'
          b'--b\r\nContent-Type: text/plain\r\n\r\nNo such user\r\n--b\r\nContent-Type: message/delivery-status\r\n\r\nReporting-MTA: dns; x\r\n\r\nFinal-Recipient: rfc822; gone@client.test\r\nAction: failed\r\nStatus: 5.1.1\r\n\r\n--b--\r\n')


class DB:
    """The database: one mailbox, the people we wrote to, and what was asked of it."""

    def __init__(self, waiting=(), known=('ann@client.test', 'gone@client.test')):
        self.account = {'id': 'acc', 'owner_id': 'u1', 'provider': 'desktop', 'from_email': ME, 'from_name': 'Priya', 'encrypted_api_key': key_vault.encrypt_key(PW),
                        'smtp_config': {'host': 'localhost', 'imap_host': 'localhost', 'username': ME, 'security': 'starttls', 'signature': 'Acme'}}
        self.waiting, self.known, self.calls, self.jobs = list(waiting), known, [], 1
        self.job = {'user_id': 'u1', 'account_id': 'acc', 'imap_uid': 0, 'imap_validity': None, 'away_since': (NOW - timedelta(hours=1)).isoformat()}

    def rpc(self, name, args):
        self.calls.append((name, args))
        if name == 'mail_away_due':
            self.jobs -= 1
            data = [self.job] if self.jobs >= 0 else []
        elif name == 'mail_away_match':
            data = [{'email': e, 'company': 'Client'} for e in self.known if e in args['p_emails'] or f'<{e}>' in args['p_ids']]
        elif name == 'mail_away_claim':
            data = self.waiting.pop(0) if self.waiting else None
        else:
            data = None
        return type('Q', (), {'execute': lambda s: type('R', (), {'data': data})()})()

    def table(self, _):
        db = self

        class T:
            one = False

            def __getattr__(self, name):
                def step(*a, **k):
                    self.one = self.one or name == 'single'
                    return self
                return step

            def execute(self):
                return type('R', (), {'data': dict(db.account) if self.one else [dict(db.account)]})()
        return T()

    def said(self, name):
        return [a for n, a in self.calls if n == name]


@pytest.fixture
def world(monkeypatch, certs, trust_test_cert):  # noqa: F811
    opened, lookup = [], socket.getaddrinfo
    monkeypatch.setattr(socket, 'getaddrinfo', lambda *a, **k: [x for x in lookup(*a, **k) if x[0] == socket.AF_INET])         # trying IPv6 first costs 2 s each time on Windows
    monkeypatch.setattr(providers, 'smtp_enabled', lambda: True)
    monkeypatch.setattr(providers, 'gateway_configured', lambda: False)

    def start(mails=(), waiting=(), breaks='', **kw):
        db = DB(waiting, **kw)
        imap, smtp = Imap(certs[0], {i + 1: m for i, m in enumerate(mails)}, breaks), _start(certs, False)
        opened.extend([imap, smtp])
        db.account['smtp_config']['port'] = smtp.port
        monkeypatch.setattr(away, 'IMAP_PORT', imap.server_address[1])
        monkeypatch.setattr(away, 'supabase', db)
        return db, imap, smtp
    yield start
    for s in opened:
        s.shutdown(), s.server_close()


MAIL = {'id': 'q1', 'to_email': 'bob@client.test', 'subject': 'Hello again', 'body': 'Hi Bob', 'body_html': None, 'in_reply_to': '<first@example.com>', 'from_pc': True}


def test_reads_first_then_sends_one(world):
    db, imap, smtp = world([(NOW, msg('Ann <ann@client.test>', 'Re: Hello', 'Yes, tell me more'))], [MAIL, {**MAIL, 'id': 'q2'}])
    assert away.run() == {'mailboxes': 1, 'answers': 1, 'sent': 1}
    names = [n for n, _ in db.calls]
    assert names.index('mail_away_event') < names.index('mail_away_read') < names.index('mail_away_claim') < names.index('mail_away_done')
    assert db.said('mail_away_event')[0] | {} == {'p_user': 'u1', 'p_kind': 'reply', 'p_email': 'ann@client.test', 'p_company': 'Client', 'p_until': None}
    assert db.said('mail_away_read') == [{'p_user': 'u1', 'p_uid': 1, 'p_validity': '7'}]
    got = email.message_from_bytes(smtp.messages[0]['raw'], policy=email.policy.default)
    assert smtp.messages[0]['to'] == ['bob@client.test'] and len(smtp.messages) == 1
    assert got['Message-ID'] == db.said('mail_away_done')[0]['p_message_id'] and got['In-Reply-To'] == '<first@example.com>' and got['List-Unsubscribe'] == f'<mailto:{ME}?subject=unsubscribe>'
    assert got.get_content().splitlines() == ['Hi Bob', '', '--', 'Priya', 'Acme', away.OPT_OUT_LINE]
    assert not any(c.startswith(('SELECT', 'UID STORE', 'STORE')) or 'BODY[' in c.replace('BODY.PEEK[', '') for c in imap.seen)        # the mailbox is never changed


@pytest.mark.parametrize('raw,kind,who', [
    (msg('ann@client.test', 'Re: Hello', 'STOP'), 'optout', 'ann@client.test'),
    (BOUNCE, 'bounce', 'gone@client.test'),
    (msg('Ann <ann@client.test>', 'Automatic reply: Hello', f"I am out of office until {(NOW + timedelta(days=12)).strftime('%d %B %Y')}.", Auto_Submitted='auto-replied'), 'away', 'ann@client.test'),
    (msg('ann.private@home.test', 'Re: Hello', 'Sounds good', References='<x@y> <ann@client.test>'), 'reply', 'ann@client.test')])
def test_what_an_answer_means(world, raw, kind, who):
    db, *_ = world([(NOW, raw)])
    away.run()
    assert [(e['p_kind'], e['p_email']) for e in db.said('mail_away_event')][:1] == [(kind, who)]


def test_strangers_old_mail_and_what_was_read_before_are_left_alone(world):
    db, *_ = world([(NOW, msg('ann@client.test', 'Re', 'read before')), (NOW - timedelta(hours=5), msg('ann@client.test', 'Re', 'the PC saw this')), (NOW, msg('news@shop.test', 'Sale', 'Buy'))], [MAIL])
    db.job.update(imap_uid=1, imap_validity='7')
    assert away.run()['sent'] == 1 and not db.said('mail_away_event')


@pytest.mark.parametrize('case', ['wrong password', 'connection lost', 'too much unread'])
def test_nothing_is_sent_when_the_inbox_was_not_read_to_the_end(world, monkeypatch, case):
    monkeypatch.setattr(away, 'MESSAGES_PER_READ', 1)
    mails = [(NOW, msg('a@b.test', 'x', 'y'))] * (2 if case == 'too much unread' else 1)
    db, _, smtp = world(mails, [MAIL], breaks='search' if case == 'connection lost' else '')
    if case == 'wrong password':
        db.account['encrypted_api_key'] = key_vault.encrypt_key('old')
    away.run()
    assert smtp.messages == [] and not db.said('mail_away_claim')
    assert len(db.said('mail_away_problem')) == (case == 'wrong password')                    # the person is told, once, by the database


@pytest.mark.parametrize('error,maybe,status,problem', [
    (providers.ProviderUnavailable('The mail gateway could not be reached.'), False, 'later', False), (providers.ProviderUnavailable('lost'), True, 'unknown', False),
    (providers.ProviderRateLimited('slow down'), False, 'later', False), (RuntimeError('550 5.1.1 user unknown'), False, 'failed', False),
    (RuntimeError('550 5.1.8 bad outbound sender'), False, 'later', True)])
def test_when_sending_goes_wrong(world, monkeypatch, error, maybe, status, problem):
    db, *_ = world([], [MAIL])
    error.maybe_sent = maybe
    monkeypatch.setattr(providers.SmtpProvider, 'send_message', lambda *a: (_ for _ in ()).throw(error))
    assert away.run()['sent'] == 0
    d = db.said('mail_away_done')[0]
    assert d['p_status'] == status and bool(d.get('p_invalid')) == ('unknown' in str(error)) and bool(db.said('mail_away_problem')) == problem


def test_a_connection_lost_after_the_text_went_out_is_marked(world, monkeypatch):
    import requests
    monkeypatch.setattr(providers, 'gateway_configured', lambda: True)
    monkeypatch.setenv('MAIL_GATEWAY_URL', 'https://gateway.test')
    monkeypatch.setenv('MAIL_GATEWAY_SECRET', 's' * 40)
    for error, maybe in ((requests.ReadTimeout(), True), (requests.ConnectTimeout(), False)):
        monkeypatch.setattr(requests, 'post', lambda *a, _e=error, **k: (_ for _ in ()).throw(_e))
        with pytest.raises(providers.ProviderUnavailable) as got:
            providers.SmtpProvider({'host': 'smtp.x.test', 'port': 587, 'username': ME, 'password': PW, 'security': 'starttls'}).send(ME, 'P', 'b@c.test', 'S', '<p>x</p>')
        assert got.value.maybe_sent is maybe


def test_html_mail_gets_the_closing_lines_unless_it_has_its_own():
    acc = DB().account
    with_own = away.build_message(acc, {**MAIL, 'body': None, 'body_html': '<p>Hi</p><a href="u">Unsubscribe</a>'})
    without = away.build_message({**acc, 'from_name': '<b>P'}, {**MAIL, 'body_html': '<p>Hi</p>', 'subject': 'a\r\nBcc: x@y.z'})
    html = lambda m: m.get_body(preferencelist=('html',)).get_content()          # noqa: E731
    assert 'reply STOP' not in html(with_own) and 'Hi' in with_own.get_body(preferencelist=('plain',)).get_content()
    assert 'reply STOP' in html(without) and '&lt;b&gt;P' in html(without) and without['Bcc'] is None


def test_the_switch(world):
    db, imap, smtp = world()
    with pytest.raises(HTTPException) as no:
        away.switch_on({'address': ME}, 'u1')
    assert no.value.status_code == 400 and not db.calls
    assert away.switch_on({'address': ME.upper(), 'agreed': True}, 'u1') == {'on': True, 'sends': True}
    assert 'LOGIN' in imap.seen and 'AUTH' in smtp.commands and smtp.messages == [] and db.said('mail_away_on') == [{'p_user': 'u1', 'p_address': ME}]
    db.account['encrypted_api_key'] = key_vault.encrypt_key('old')
    with pytest.raises(HTTPException) as no:
        away.switch_on({'address': ME, 'agreed': True}, 'u1')
    assert 'Not switched on' in no.value.detail and len(db.said('mail_away_on')) == 1
    with pytest.raises(HTTPException) as no:
        away.switch_on({'address': 'other@x.test', 'agreed': True}, 'u1')
    assert no.value.status_code == 404


def test_before_the_database_is_ready_nothing_happens(world, monkeypatch):
    world()
    monkeypatch.setattr(away, '_rpc', lambda *a, **k: (_ for _ in ()).throw(RuntimeError('PGRST202 Could not find the function')))
    assert away.run() == {}


def test_damaged_mail_never_stops_the_reading(world):
    db, *_ = world([(NOW, b'\xff\xfe\x00 From: <<<ann@\r\n\r\n\x80'), (NOW, msg('ann@client.test', 'Re', 'Interested'))])
    away.run()
    assert [e['p_kind'] for e in db.said('mail_away_event')] == ['reply']


def test_the_copied_reader_is_the_same_as_the_desktops():
    import pathlib
    home = os.environ.get('RAPTOR_DESKTOP_REPO')
    if not home:
        pytest.skip('set RAPTOR_DESKTOP_REPO to compare')
    theirs = (pathlib.Path(home) / 'raptor/outreach/mailbox.py').read_text(encoding='utf-8')
    ours = pathlib.Path(inbox_reading.__file__).read_text(encoding='utf-8')
    for name in ('read_email', '_is_automatic', '_top_of_message', '_bounce_recipients', '_looks_like_bounce'):
        body = re.search(rf'^def {name}\(.*?(?=^\S)', ours + '\nX', re.S | re.M).group(0).strip()
        assert body in theirs, name
