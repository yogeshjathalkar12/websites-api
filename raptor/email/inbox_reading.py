"""inbox_reading.py - what one message in an inbox says. COPIED from raptor/outreach/mailbox.py of the desktop engine, so the server and the PC read an
answer, an opt-out and a bounce the same way. Change both together. Pure: bytes in, answer out."""
import email
import email.policy
import re
from email.message import EmailMessage

from . import addresses, reply_signals
from .addresses import getaddresses, parseaddr
from .providers import _html_to_text

_BAD_ADDRESS_RE = re.compile(
    r"\b5\.1\.[0-69]\b|user unknown|unknown user|no such (user|recipient|mailbox)|does not exist|"
    r"mailbox (unavailable|not found|disabled)|invalid (recipient|address)|recipient address rejected|"
    r"address rejected|account (has been )?disabled", re.I)

_SENDER_BLOCKED_RE = re.compile(
    r"\b5\.1\.[78]\b|bad outbound sender|\b5\.7\.(501|502|503|508|509|606|60[7-9]|6[1-4][0-9]|705|708)\b|"
    r"(sender|your (account|mailbox|domain|ip)|sending|outbound)[^.\n]{0,40}\b(blocked|suspended|disabled|blacklisted|not allowed)", re.I)

_AUTO_SUBJECT_RE = re.compile(r'^\s*(automatic reply|auto[- ]?reply|out of office|autoreply|undeliverable|delivery status)', re.I)

_OUT_OF_OFFICE_WORDS = re.compile(r"out\s+of\s+(the\s+)?office|auto[\s-]?(reply|response)|automatic\s+(reply|response)|on\s+leave|away\s+(until|from)|vacation|annual\s+leave", re.I)


def read_email(raw: bytes) -> EmailMessage:
    """An inbox message whose headers can all be read. Python's mail library raises on some malformed ones ("From: Ann <ann@"), and one such email,
    normal in spam, used to stop the inbox for good."""
    msg = email.message_from_bytes(raw, policy=email.policy.default)
    plain = None
    for name in list(dict.fromkeys(msg.keys())):
        try:
            [str(v) for v in msg.get_all(name, [])]
        except Exception:
            plain = plain or email.message_from_bytes(raw)
            text = re.sub(r'\s+', ' ', str(plain.get(name) or ''))
            if name.lower() in ('from', 'to', 'cc', 'reply-to', 'sender'):
                text = ', '.join(re.findall(r'[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+', text))
            del msg[name]
            try:
                msg[name] = text
                str(msg[name])
            except Exception:
                del msg[name]
    return msg


def _is_automatic(msg) -> bool:
    auto = (msg.get('Auto-Submitted') or '').strip().lower()
    if auto and auto != 'no':
        return True
    if (msg.get('Precedence') or '').strip().lower() in ('bulk', 'junk', 'auto_reply', 'list'):
        return True
    if msg.get('X-Autoreply') or msg.get('X-Autorespond') or msg.get('X-Auto-Response-Suppress'):
        return True
    return bool(_AUTO_SUBJECT_RE.match(str(msg.get('Subject') or '')))


def _top_of_message(msg) -> str:
    """The reply text the person actually typed: no quoted history."""
    try:
        part = msg.get_body(preferencelist=('plain',))
        text = part.get_content() if part else ''
    except Exception:
        text = ''
    if not str(text).strip():                      # some mail programs send only the HTML version
        try:
            part = msg.get_body(preferencelist=('html',))
            html = re.sub(r'(?is)<(blockquote|div[^>]*class=["\'][^"\']*gmail_quote)[^>]*>.*', '', str(part.get_content())) if part else ''
            text = _html_to_text(html)
        except Exception:
            text = ''
    lines = []
    for line in str(text).splitlines():
        stripped = line.strip()
        if stripped.startswith('>') or re.match(r'^(on .+ wrote:|-{2,}\s*original message|from:\s)', stripped, re.I):
            break
        lines.append(line)
    return '\n'.join(lines).strip()[:2000]


def _bounce_recipients(msg) -> list:
    """Addresses that HARD-bounced according to a delivery status report."""
    failed = []
    found_report = False
    for part in msg.walk():
        if part.get_content_type() == 'message/delivery-status':
            found_report = True
            for block in part.get_payload():
                action = str(block.get('Action') or '').strip().lower()
                status = str(block.get('Status') or '').strip()
                recipient = str(block.get('Final-Recipient') or block.get('Original-Recipient') or '')
                addr = recipient.split(';', 1)[-1].strip().lower()
                if action == 'failed' and status.startswith('5') and addr:
                    failed.append(addr)
    if failed or found_report:
        return failed
    header = str(msg.get('X-Failed-Recipients') or '')
    named = [a.lower() for _n, a in getaddresses([header]) if a]
    if named:
        return named
    # An older mail server that only writes it in words: a permanent refusal, not "delayed, will keep trying".
    text = _top_of_message(msg)
    if not re.search(r'\b5\d\d[ \-#]|\b5\.\d{1,3}\.\d{1,3}\b', text) or re.search(r'will (keep|continue|retry|be retried)|still trying|delayed', text, re.I):
        return []
    return [addresses.tidy(a) for a in re.findall(r'[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+', text)][:5]


def _looks_like_bounce(msg) -> bool:
    sender = parseaddr(str(msg.get('From') or ''))[1].lower()
    local = sender.split('@', 1)[0]
    if local in ('mailer-daemon', 'postmaster'):
        return True
    return msg.get_content_type() == 'multipart/report' and 'delivery-status' in str(msg.get_param('report-type') or '').lower()


def understand(msg) -> dict:
    """-> {kind: complaint | bounce | optout | away | reply | nothing, emails: [who it is about], ids: [our emails it answers], until}"""
    complainer = reply_signals.complaint_recipient(msg)
    if complainer:
        return {'kind': 'complaint', 'emails': [complainer], 'ids': []}
    if _looks_like_bounce(msg):
        return {'kind': 'bounce', 'emails': _bounce_recipients(msg), 'ids': []}
    sender = addresses.tidy(parseaddr(msg.get('From'))[1])
    ids = re.findall(r'<[^<>\s]+>', f"{msg.get('In-Reply-To') or ''} {msg.get('References') or ''}")[-30:]
    about = {'emails': [sender] if sender else [], 'ids': ids}
    subject, text = str(msg.get('Subject') or ''), _top_of_message(msg)
    if _is_automatic(msg):
        if reply_signals.wants_no_more_mail(subject, text, strict=True):
            return {'kind': 'optout', **about}
        back = reply_signals.return_date(f"{subject}\n{text}") if _OUT_OF_OFFICE_WORDS.search(f"{subject}\n{text}") else None
        return {'kind': 'away', 'until': back, **about} if back else {'kind': 'nothing', **about}
    return {'kind': 'optout' if reply_signals.wants_no_more_mail(subject, text) else 'reply', **about}
