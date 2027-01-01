"""
One interface, swappable providers. Add a new provider by implementing
send() — the sender loop doesn't care which one it's talking to.

Two providers today:
  * smtp — the customer's own mailbox or relay (Google Workspace,
    Microsoft 365, Zoho, ...). Every send goes out from a mailbox the
    customer owns, at a human pace.
  * desktop — sends nothing itself: the mail waits in email_relay_queue and
    the customer's desktop app sends it from the mailbox connected THERE.
    Works while this server cannot reach SMTP ports, and the mailbox
    password never reaches this server (see db/migrations/2026-10-10_email_relay.sql).

send() returns the provider's message id. It raises ProviderRateLimited
when the provider or mailbox says "you've hit your limit, try later" —
the campaign loop leaves the recipient pending for that case instead of
marking them failed for good. Any other exception means a real failure.
"""
import ipaddress
import json
import os
import re
import smtplib
import socket
import ssl
import time
from abc import ABC, abstractmethod
from email.message import EmailMessage
from email.utils import formataddr, formatdate, make_msgid
from html import unescape

SUPPORTED_PROVIDERS = ('smtp', 'desktop')

# 25/465/587 are the standard SMTP ports; 2525 is the common alternative
# offered by relays (Brevo, Mailgun, SendGrid, ...) precisely because
# some hosts block the standard three. Anything else is refused so this
# can't be aimed at arbitrary services.
ALLOWED_SMTP_PORTS = (25, 465, 587, 2525)
SMTP_SECURITY_MODES = ('starttls', 'ssl')
SMTP_TIMEOUT_SECONDS = 20


class ProviderRateLimited(Exception):
    """The provider (or the mailbox behind it) refused because a sending
    limit was reached. Temporary, and not the recipient's fault."""


class ProviderUnavailable(ProviderRateLimited):
    """The provider could not be reached at all (timeout, refused, dropped
    connection). Handled like a rate limit: the campaign pauses and tries
    again later, rather than marking every recipient failed."""


class AttachmentsNotSupported(Exception):
    """Files were asked for, but this way of sending cannot carry them. Raised instead of sending the email WITHOUT its files."""


MAX_ATTACHMENTS = 5


def clean_attachments(user_id: str, attachments) -> list:
    """The file list of an email as the relay queue stores it: [{path, name, size, mime}], at most MAX_ATTACHMENTS, every path inside the SENDER'S OWN
    folder of the private bucket (the web app uploads to `<user id>/...`). Anything else is refused: a list must never point at somebody else's files."""
    if not attachments:
        return []
    if not isinstance(attachments, list) or len(attachments) > MAX_ATTACHMENTS:
        raise AttachmentsNotSupported(f"At most {MAX_ATTACHMENTS} files can go with one email.")
    out = []
    for a in attachments:
        path = str(a.get('path') or '') if isinstance(a, dict) else ''
        if not path.startswith(f"{user_id}/") or '..' in path or path.endswith('/') or len(path) > 300:
            raise AttachmentsNotSupported("One of the files is not stored in your own folder, so the email was not sent.")
        out.append({'path': path, 'name': str(a.get('name') or 'file')[:120], 'size': int(a.get('size') or 0), 'mime': str(a.get('mime') or '')[:100]})
    return out


# ───────────────────────── files on mail the SERVER sends ─────────────────────────
# (the web app uploads them to the private bucket, see db/migrations/2026-12-07_b_relay_attachments.sql). The relay carries files too, by handing the list to the
# desktop app; this is the part for mail that leaves from here. The same rules as the desktop engine's library (raptor/outreach/attachments.py): a short list of
# document and picture types, and the first bytes must match the file's name.

ATTACHMENT_BUCKET = 'relay-attachments'
GATEWAY_DEFAULT_KB = 600                        # a FREE Cloudflare Worker may use only a few milliseconds of CPU, which a larger message can exceed
GATEWAY_CEILING_KB = 2048                       # the Worker takes at most 3 MB of request, and a file grows by a third once it is text
DIRECT_MAX_BYTES = 10 * 1024 * 1024
_CACHE_SECONDS = 600
_CACHE_MAX_BYTES = 30 * 1024 * 1024
_file_cache: dict = {}                          # path -> (when, bytes): one campaign sends the same file to many people

_ATTACHMENT_TYPES = {
    'pdf': ('application/pdf', 'pdf'),
    'doc': ('application/msword', 'ole'), 'xls': ('application/vnd.ms-excel', 'ole'), 'ppt': ('application/vnd.ms-powerpoint', 'ole'),
    'docx': ('application/vnd.openxmlformats-officedocument.wordprocessingml.document', 'zip'),
    'xlsx': ('application/vnd.openxmlformats-officedocument.spreadsheetml.sheet', 'zip'),
    'pptx': ('application/vnd.openxmlformats-officedocument.presentationml.presentation', 'zip'),
    'csv': ('text/csv', 'text'), 'txt': ('text/plain', 'text'),
    'png': ('image/png', 'png'), 'jpg': ('image/jpeg', 'jpg'), 'jpeg': ('image/jpeg', 'jpg'), 'gif': ('image/gif', 'gif'), 'webp': ('image/webp', 'webp'),
}


def _looks_like(kind: str, data: bytes) -> bool:
    if kind == 'pdf':
        return b'%PDF-' in data[:1024]
    if kind == 'ole':
        return data[:8] == bytes.fromhex('d0cf11e0a1b11ae1')
    if kind == 'zip':
        return data[:4] == b'PK\x03\x04'
    if kind == 'png':
        return data[:8] == b'\x89PNG\r\n\x1a\n'
    if kind == 'jpg':
        return data[:3] == b'\xff\xd8\xff'
    if kind == 'gif':
        return data[:6] in (b'GIF87a', b'GIF89a')
    if kind == 'webp':
        return data[:4] == b'RIFF' and data[8:12] == b'WEBP'
    return b'\x00' not in data[:4096]            # text


def _safe_filename(name: str) -> str:
    base = re.sub(r'[\x00-\x1f\x7f"<>|*?:]', '', str(name or '').replace('\\', '/').split('/')[-1]).strip(' .')
    return base[:120] or 'file'


def _server_file_limit() -> int:
    """Total size of the files of one email. Through the gateway it is MAIL_GATEWAY_MAX_FILE_KB (default 600; raise it on a paid Worker, never above 2048)."""
    if not gateway_configured():
        return DIRECT_MAX_BYTES
    try:
        kb = int(os.environ.get('MAIL_GATEWAY_MAX_FILE_KB') or GATEWAY_DEFAULT_KB)
    except ValueError:
        kb = GATEWAY_DEFAULT_KB
    return max(50, min(kb, GATEWAY_CEILING_KB)) * 1024


def _mb(n: int) -> str:
    return f"{n / (1024 * 1024):.1f} MB" if n >= 1024 * 1024 else f"{max(1, round(n / 1024))} KB"


def _is_missing(err: Exception) -> bool:
    text = f"{getattr(err, 'status', '')} {getattr(err, 'code', '')} {err}".lower()
    return 'not found' in text or '404' in text or 'no such' in text


def _remember_file(path: str, data: bytes) -> None:
    now = time.time()
    for key in [k for k, (at, _) in _file_cache.items() if now - at > _CACHE_SECONDS]:
        _file_cache.pop(key, None)
    if sum(len(v) for _, v in _file_cache.values()) + len(data) > _CACHE_MAX_BYTES:
        _file_cache.clear()
    _file_cache[path] = (now, data)


def fetch_attachment(client, path: str) -> bytes:
    """The bytes of one stored file (`client`: the database client, or a function that gives it, called only when the file is not already remembered). A file that is gone raises AttachmentsNotSupported (the email must not go out without it); a storage hiccup raises
    ProviderUnavailable (the campaign waits and tries again; nobody is marked failed for it)."""
    hit = _file_cache.get(path)
    if hit and time.time() - hit[0] <= _CACHE_SECONDS:
        return hit[1]
    try:
        data = (client() if callable(client) else client).storage.from_(ATTACHMENT_BUCKET).download(path)
    except Exception as err:
        if _is_missing(err):
            raise AttachmentsNotSupported("One of the files is no longer stored, so the email was not sent.") from err
        raise ProviderUnavailable(f"Could not fetch the files for the email: {err}") from err
    if not isinstance(data, (bytes, bytearray)) or not data:
        raise AttachmentsNotSupported("One of the files is empty or missing, so the email was not sent.")
    data = bytes(data)
    _remember_file(path, data)
    return data


def attachment_problem(user_id, attachments) -> str:
    """Answers BEFORE anything is sent whether the files of a campaign could go out from the server: '' when they look fine, otherwise the plain reason. Checks only
    what the list itself says (own folder, count, allowed types, declared total); the real bytes are checked again at every send."""
    try:
        files = clean_attachments(user_id, attachments)
        limit = _server_file_limit()
        declared = sum(f['size'] for f in files)
        if declared > limit:
            return f"Files sent from the server can be {_mb(limit)} in all, and these are {_mb(declared)}. Send from the desktop app for bigger files."
        for f in files:
            name = _safe_filename(f['name'])
            if (name.rsplit('.', 1)[-1].lower() if '.' in name else '') not in _ATTACHMENT_TYPES:
                return f"{name} is not a kind of file that can be attached."
    except AttachmentsNotSupported as err:
        return str(err)
    return ''


def files_hold_reason(account: dict, attachments) -> str:
    """Why the files of one email cannot go from this account right now ('' = go ahead). Only a server mailbox has a size limit here: the desktop relay has its own."""
    if not attachments or (account or {}).get('provider') != 'smtp' or not account.get('owner_id'):
        return ''
    return attachment_problem(account['owner_id'], attachments)


HOLD_MINUTES = 60      # how long an email whose files cannot go waits before it is tried again


def load_attachments(client, user_id, attachments) -> list:
    """[(file name, mime type, bytes)] for an email the server sends, checked: only the sender's own files, an allowed type whose first bytes match its name,
    and a total size the way this server sends can carry. Anything wrong refuses the email (it is never sent without its files)."""
    if not user_id:
        raise AttachmentsNotSupported("These files cannot be sent because the sender of this account is not known, so the email was not sent.")
    files = clean_attachments(user_id, attachments)
    limit = _server_file_limit()
    declared = sum(f['size'] for f in files)
    if declared > limit:
        raise AttachmentsNotSupported(f"Files sent from the server can be {_mb(limit)} in all, and these are {_mb(declared)}. Send from the desktop app for bigger files.")
    out, total = [], 0
    for f in files:
        name = _safe_filename(f['name'])
        extension = name.rsplit('.', 1)[-1].lower() if '.' in name else ''
        if extension not in _ATTACHMENT_TYPES:
            raise AttachmentsNotSupported(f"{name} is not a kind of file that can be attached.")
        mime, kind = _ATTACHMENT_TYPES[extension]
        data = fetch_attachment(client, f['path'])
        total += len(data)
        if total > limit:
            raise AttachmentsNotSupported(f"Files sent from the server can be {_mb(limit)} in all, and these are {_mb(total)}. Send from the desktop app for bigger files.")
        if not _looks_like(kind, data):
            raise AttachmentsNotSupported(f"{name} is not the kind of file its name says, so the email was not sent.")
        out.append((name, mime, data))
    return out


def gateway_configured() -> bool:
    """True when MAIL_GATEWAY_URL and MAIL_GATEWAY_SECRET are set: the SMTP conversation is then held by the Cloudflare Worker in
    cloudflare/mail-gateway (a free Worker may open mail connections where this host may not) and this server only makes HTTPS calls."""
    return bool(os.environ.get('MAIL_GATEWAY_URL', '').strip() and os.environ.get('MAIL_GATEWAY_SECRET', '').strip())


def smtp_enabled() -> bool:
    """Sending through a customer's own mailbox is OFF unless the server
    opts in with EMAIL_SMTP_ENABLED=true, or a mail gateway is configured
    (then the blocked mail ports do not matter). Many hosts (Render's free
    tier among them) block the outgoing mail ports, and a blocked port ties
    up a worker until the connection times out. Turn the flag on only where
    outgoing SMTP works."""
    return gateway_configured() or os.environ.get('EMAIL_SMTP_ENABLED', '').strip().lower() in ('1', 'true', 'yes', 'on')


def _gateway_call(path: str, payload: dict) -> dict:
    """One call to the mail gateway Worker. Returns its answer ({ok, code, detail, stage}). Raises ProviderUnavailable when the gateway itself
    cannot be reached or does not answer properly (never marks a recipient failed for that)."""
    import requests
    base = os.environ.get('MAIL_GATEWAY_URL', '').strip().rstrip('/')
    try:
        res = requests.post(base + path, data=json.dumps(payload), timeout=SMTP_TIMEOUT_SECONDS + 25,
                            headers={'Content-Type': 'application/json', 'X-Gateway-Secret': os.environ.get('MAIL_GATEWAY_SECRET', '').strip()})
    except requests.RequestException as err:
        lost = ProviderUnavailable(f"The mail gateway could not be reached ({err.__class__.__name__}).")
        lost.maybe_sent = not isinstance(err, requests.ConnectTimeout)          # the answer got lost, perhaps not the email
        raise lost from err
    if res.status_code == 401:
        raise ProviderUnavailable("The mail gateway refused this server (its secret does not match). Check MAIL_GATEWAY_SECRET.")
    try:
        answer = res.json()
    except ValueError:
        raise ProviderUnavailable("The mail gateway gave an answer this server could not read.")
    if not isinstance(answer, dict) or 'ok' not in answer:
        raise ProviderUnavailable("The mail gateway gave an answer this server could not read.")
    return answer


def _gateway_failure(answer: dict, host: str, port: int) -> Exception:
    """The same exceptions the direct SMTP path raises, built from the gateway's {stage, code, detail}."""
    stage, code, detail = answer.get('stage'), int(answer.get('code') or 0), str(answer.get('detail') or '')
    if stage == 'auth':
        return RuntimeError("The mail server rejected the username or password. "
                            "Gmail and Microsoft accounts usually need an app password, not your normal password.")
    if stage == 'tls':
        return RuntimeError(f"Secure connection to {host}:{port} failed ({detail}). Check the connection type matches the port.")
    if stage == 'connect':
        return ProviderUnavailable(f"{_connect_hint(host, port)} ({detail})")
    if _looks_rate_limited(code, detail):
        return ProviderRateLimited(f"{code} {detail}")
    if 400 <= code < 500:
        return ProviderUnavailable(f"The mail server asked to try again later: {code} {detail}")      # a temporary refusal is never the recipient's fault
    return RuntimeError(f"Mail server refused the message: {code} {detail}")


class EmailProvider(ABC):
    @abstractmethod
    def send(self, from_email: str, from_name: str, to: str, subject: str, html: str, attachments=None) -> str:
        """Returns the provider's message ID. `attachments` is only for senders that can carry files (the desktop relay); the others refuse them."""
        ...


# ---------------------------------------------------------------------------
# SMTP
# ---------------------------------------------------------------------------

def _assert_public_host(host: str) -> None:
    """Refuse to connect to anything that isn't on the public internet.
    The server opens this connection on the customer's behalf, so an
    unchecked host would let anyone probe internal addresses (localhost,
    cloud metadata, private networks) through us."""
    try:
        infos = socket.getaddrinfo(host, None, proto=socket.IPPROTO_TCP)
    except socket.gaierror:
        raise ValueError(f"We couldn't find a mail server called '{host}'. Check the host name.")
    for info in infos:
        ip = ipaddress.ip_address(info[4][0].split('%')[0])
        if getattr(ip, 'ipv4_mapped', None):
            ip = ip.ipv4_mapped
        if not ip.is_global:
            raise ValueError("That mail server address isn't allowed. Use your provider's public SMTP host name.")


def validate_smtp_config(config: dict) -> dict:
    """Checks and normalises the non-secret SMTP settings. The password is
    NOT part of this (it's encrypted separately and never stored here).
    Raises ValueError with a message that is safe to show to the user."""
    if not isinstance(config, dict):
        raise ValueError("SMTP settings are missing.")

    host = str(config.get('host', '')).strip().lower()
    if not host or len(host) > 253 or not re.fullmatch(r'[a-z0-9]([a-z0-9.\-]*[a-z0-9])?', host) or '.' not in host:
        raise ValueError("Enter your mail server's host name, like smtp.gmail.com.")

    security = str(config.get('security', 'starttls')).strip().lower()
    if security not in SMTP_SECURITY_MODES:
        raise ValueError("Choose a connection type: STARTTLS (usually port 587) or SSL/TLS (usually port 465).")

    default_port = 465 if security == 'ssl' else 587
    try:
        port = int(config.get('port') or default_port)
    except (TypeError, ValueError):
        raise ValueError("The port must be a number.")
    if port not in ALLOWED_SMTP_PORTS:
        raise ValueError(f"Port {port} isn't supported. Use one of: {', '.join(str(p) for p in ALLOWED_SMTP_PORTS)}.")

    username = str(config.get('username', '')).strip()
    if not username or len(username) > 320:
        raise ValueError("Enter the username for your mail account (often your full email address).")

    _assert_public_host(host)
    return {'host': host, 'port': port, 'username': username, 'security': security}


_LIMIT_HINTS = re.compile(
    r"quota|too many|throttl|rate.?limit|sending limit|limit(ed)? exceeded|"
    r"exceeded (the )?(daily|sending|rate|user|message|recipient)",
    re.IGNORECASE,
)
_LIMIT_CODES = (421, 452, 454)


def _looks_rate_limited(code: int, message: str) -> bool:
    return code in _LIMIT_CODES or bool(_LIMIT_HINTS.search(message or ''))


def _connect_hint(host: str, port: int) -> str:
    hint = f"Could not reach {host}:{port}."
    if port in (25, 465, 587):
        hint += (" If this service runs on a hosting plan that blocks outgoing mail ports,"
                 " use port 2525 (if your provider offers it) or a plan that allows SMTP.")
    return hint


def _html_to_text(html: str) -> str:
    """A plain-text alternative part. Mail with only an HTML part scores
    worse with spam filters than mail that also carries plain text."""
    text = re.sub(r'(?is)<(script|style).*?</\1>', '', html)
    text = re.sub(r'(?is)<a\s[^>]*href=["\']([^"\']+)["\'][^>]*>(.*?)</a>', r'\2 (\1)', text)
    text = re.sub(r'(?i)<br\s*/?>|</p>|</div>|</h[1-6]>|</li>', '\n', text)
    text = re.sub(r'<[^>]+>', '', text)
    text = unescape(text)
    text = re.sub(r'[ \t]+', ' ', text)
    return re.sub(r'\n\s*\n\s*\n+', '\n\n', text).strip()


class SmtpProvider(EmailProvider):
    def __init__(self, config: dict, user_id=None, db=None):
        """config: host, port, username, security ('starttls' | 'ssl') and
        password (already decrypted, held only in memory). user_id: the account's owner, whose own folder of the file bucket the email's files must be in."""
        missing = [k for k in ('host', 'port', 'username', 'security', 'password') if not config.get(k)]
        if missing:
            raise ValueError(f"SMTP account is missing: {', '.join(missing)}.")
        self.config = config
        self.user_id = user_id
        self._db = db

    def _storage_client(self):
        if self._db is not None:
            return self._db
        from raptor.utility.raptor_auth import supabase  # imported late: keeps this module importable without a database
        if not supabase:
            raise ProviderUnavailable("The database is not reachable right now, so the files could not be fetched.")
        return supabase

    def _connect(self):
        host, port = self.config['host'], int(self.config['port'])
        _assert_public_host(host)  # again at send time, not only at save time
        context = ssl.create_default_context()  # verifies the server certificate
        try:
            if self.config['security'] == 'ssl':
                server = smtplib.SMTP_SSL(host, port, timeout=SMTP_TIMEOUT_SECONDS, context=context)
            else:
                server = smtplib.SMTP(host, port, timeout=SMTP_TIMEOUT_SECONDS)
                server.ehlo()
                server.starttls(context=context)
                server.ehlo()
            server.login(self.config['username'], self.config['password'])
            return server
        except smtplib.SMTPAuthenticationError:
            raise RuntimeError("The mail server rejected the username or password. "
                               "Gmail and Microsoft accounts usually need an app password, not your normal password.")
        except ssl.SSLError as err:
            raise RuntimeError(f"Secure connection to {host}:{port} failed ({err.reason or err}). "
                               "Check the connection type matches the port.")
        except (OSError, smtplib.SMTPConnectError, smtplib.SMTPServerDisconnected) as err:
            raise ProviderUnavailable(f"{_connect_hint(host, port)} ({err})")

    def _gateway_target(self) -> dict:
        host = self.config['host']
        _assert_public_host(host)
        return {'host': host, 'port': int(self.config['port']), 'security': self.config['security'],
                'username': self.config['username'], 'password': self.config['password']}

    def check_connection(self) -> None:
        """Logs in and disconnects without sending anything."""
        if gateway_configured():
            target = self._gateway_target()
            answer = _gateway_call('/verify', target)
            if not answer.get('ok'):
                raise _gateway_failure(answer, target['host'], target['port'])
            return
        server = self._connect()
        try:
            server.quit()
        except smtplib.SMTPException:
            pass

    def send(self, from_email: str, from_name: str, to: str, subject: str, html: str, attachments=None) -> str:
        parts = load_attachments(self._storage_client, self.user_id, attachments) if attachments else []
        msg = EmailMessage()
        msg['Subject'] = subject
        msg['From'] = formataddr((from_name, from_email))
        msg['To'] = to
        msg['Date'] = formatdate(localtime=False)
        msg['Message-ID'] = make_msgid(domain=from_email.split('@')[-1])
        msg.set_content(_html_to_text(html))
        msg.add_alternative(html, subtype='html')
        for file_name, mime, data in parts:
            main, _, sub = mime.partition('/')
            msg.add_attachment(data, maintype=main, subtype=sub, filename=file_name)
        return self.send_message(from_email, to, msg)

    def send_message(self, from_email: str, to: str, msg: EmailMessage) -> str:
        """Sends a finished message. An error that may have come AFTER the server took the email carries `maybe_sent = True`."""
        if gateway_configured():
            target = self._gateway_target()
            answer = _gateway_call('/send', {**target, 'from': from_email, 'to': [to], 'message': msg.as_string()})
            if not answer.get('ok'):
                failure = _gateway_failure(answer, target['host'], target['port'])
                failure.maybe_sent = answer.get('stage') == 'data' and not int(answer.get('code') or 0)
                raise failure
            return msg['Message-ID']

        server = self._connect()
        try:
            server.send_message(msg, from_addr=from_email, to_addrs=[to])
        except smtplib.SMTPResponseException as err:
            detail = err.smtp_error.decode('utf-8', 'replace') if isinstance(err.smtp_error, bytes) else str(err.smtp_error)
            if _looks_rate_limited(err.smtp_code, detail):
                raise ProviderRateLimited(f"{err.smtp_code} {detail}") from err
            raise RuntimeError(f"Mail server refused the message: {err.smtp_code} {detail}") from err
        except (smtplib.SMTPException, OSError) as err:
            lost = RuntimeError(f"Mail server error: {err}")
            lost.maybe_sent = isinstance(err, (smtplib.SMTPServerDisconnected, OSError)) and not isinstance(err, (smtplib.SMTPRecipientsRefused, smtplib.SMTPSenderRefused))
            raise lost from err
        finally:
            try:
                server.quit()
            except (smtplib.SMTPException, OSError):
                pass
        return msg['Message-ID']


# ---------------------------------------------------------------------------
# Desktop relay
# ---------------------------------------------------------------------------

class DesktopRelayProvider(EmailProvider):
    """"Sending" here means queueing: the row is picked up by the account
    owner's desktop app (relay_claim), which sends it from its own mailbox
    under its own warm-up, daily-cap, opening-hours and suppression rules.
    Because it is just another provider, campaigns, sequences, triggers and
    follow-ups all work through it unchanged, tracking links and unsubscribe
    link included (they were rendered into `html` before this is called).

    The row expires 48 hours after it was queued (column default): an email
    nobody could send in that time is never sent late. The returned id is the
    queue row's id, stored by the callers as provider_message_id, which is how
    later results (failed, bounced, replied) find their way back."""

    def __init__(self, account: dict, db=None):
        missing = [k for k in ('id', 'owner_id') if not account.get(k)]
        if missing:
            raise ValueError(f"Desktop account is missing: {', '.join(missing)}.")
        self.account_id = account['id']
        self.user_id = account['owner_id']
        self._db = db

    def _client(self):
        if self._db is not None:
            return self._db
        from raptor.utility.raptor_auth import supabase  # imported late: keeps this module importable without a database
        if not supabase:
            raise ProviderUnavailable("The database is not reachable right now, so the email could not be queued.")
        return supabase

    def send(self, from_email: str, from_name: str, to: str, subject: str, html: str, attachments=None) -> str:
        row = {
            'user_id': self.user_id,
            'account_id': self.account_id,
            'to_email': to,
            'subject': subject,
            'body_html': html,
        }
        files = clean_attachments(self.user_id, attachments)
        if files:
            row['attachments'] = files          # the desktop downloads them from the private bucket and its engine checks them again
        try:
            resp = self._client().table('email_relay_queue').insert(row).execute()
        except ProviderRateLimited:
            raise
        except Exception as err:
            raise ProviderUnavailable(f"Could not queue the email for the desktop app: {err}") from err
        if not resp.data:
            raise ProviderUnavailable("Could not queue the email for the desktop app.")
        return str(resp.data[0]['id'])


def get_provider(account: dict) -> EmailProvider:
    """`account` is the email_accounts row with the secret already
    decrypted into account['api_key'] (see sending.get_ready_provider).
    For SMTP that secret is the mailbox password."""
    if account['provider'] == 'smtp':
        config = dict(account.get('smtp_config') or {})
        config['password'] = account.get('api_key')
        return SmtpProvider(config, user_id=account.get('owner_id'))
    if account['provider'] == 'desktop':
        return DesktopRelayProvider(account)
    raise ValueError(f"Unknown provider: {account['provider']}")
