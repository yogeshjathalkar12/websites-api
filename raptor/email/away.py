"""
away.py - a mailbox goes on working while its owner's PC is off (database: 2027-01-08_a_mail_when_pc_off.sql in the desktop repository).

Off for everybody until they switch it on. Then, once the PC has not been heard from for 15 minutes, the scheduled run (raptor/tick.py) does two things for
that mailbox, in this order:
  1. reads the inbox (IMAP, only reads, never marks or deletes): an answer stops the follow-ups to that person, "stop" and bounces put them on the do-not-email
     list, an out-of-office answer makes them wait. The words of the answers are not stored; the PC reads them itself when it is back.
  2. sends ONE waiting email. Only emails that were already written go out. Which one, and whether any may (hours, daily limit, opt-outs, a stop by Shoonya),
     is decided in the database by mail_away_claim(), on a row the PC cannot take at the same time.
If the inbox cannot be read, nothing is sent: somebody may have answered.
"""
import imaplib
import logging
import re
import socket
import ssl
import time
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage
from email.utils import formataddr, formatdate, make_msgid

from fastapi import APIRouter, Body, Depends, HTTPException

from raptor.utility.raptor_auth import get_current_user, pro_required, supabase
from . import company_mail, inbox_reading, key_vault, providers

log = logging.getLogger(__name__)
router = APIRouter()

SECONDS_PER_RUN = 35            # of the scheduled run's 80; who is left is first next time
IMAP_PORT = 993
IMAP_TIMEOUT = 15
MESSAGES_PER_READ = 60
BYTES_PER_MESSAGE = 200_000     # the top of a message is enough to understand it
OVERLAP_MINUTES = 20            # mail that arrived just before the PC went quiet is looked at again
MONTHS = ('Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun', 'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec')         # IMAP wants the English names
OPT_OUT_LINE = "If you'd rather not hear from me, just reply STOP and I won't email you again."


class InboxRefused(Exception):
    """The mail server does not accept the sign-in: a person has to do something."""


class InboxUnreachable(Exception):
    """Not now; tried again at the next run."""


def _rpc(name: str, **args):
    return supabase.rpc(name, args).execute().data


def _not_installed(err: Exception) -> bool:
    text = str(err)
    return 'PGRST202' in text or '42883' in text or 'Could not find the function' in text


# ───────────── reading ─────────────

def open_inbox(account: dict, password: str):
    config = account.get('smtp_config') or {}
    host, user = str(config.get('imap_host') or ''), str(config.get('username') or account.get('from_email') or '')
    if not host:
        raise InboxRefused("The inbox server of this mailbox is not filled in.")
    try:
        providers._assert_public_host(host)
    except ValueError as err:
        raise InboxUnreachable(str(err)) from err
    try:
        conn = imaplib.IMAP4_SSL(host, IMAP_PORT, ssl_context=ssl.create_default_context(), timeout=IMAP_TIMEOUT)
    except (OSError, socket.timeout, imaplib.IMAP4.error) as err:
        raise InboxUnreachable(f"Could not reach {host}.") from err
    try:
        conn.login(user, password)
        return conn
    except imaplib.IMAP4.error as err:
        _leave(conn)
        if re.search(r'unavailable|temporar|try again|too many|in use|limit', str(err), re.I):
            raise InboxUnreachable("The inbox server is busy.") from err
        raise InboxRefused("Your inbox did not accept the sign-in. The app password has probably changed: connect the mailbox again in Email > Mailbox.") from err
    except OSError as err:
        raise InboxUnreachable(f"The connection to {host} was lost.") from err


def _leave(conn) -> None:
    try:
        conn.logout()
    except Exception:
        pass


def read_replies(job: dict, conn) -> dict:
    """Everything that came in since the PC went quiet. -> {read, acted, more}; more = there is still unread mail, so nothing may be sent yet."""
    user, since = job['user_id'], datetime.fromisoformat(str(job['away_since']).replace('Z', '+00:00')) - timedelta(minutes=OVERLAP_MINUTES)
    counts = {'read': 0, 'acted': 0, 'more': False}
    try:
        if conn.select('INBOX', readonly=True)[0] != 'OK':
            raise InboxUnreachable("The inbox could not be opened.")
        validity = (conn.response('UIDVALIDITY')[1] or [None])[0]
        validity = validity.decode() if isinstance(validity, bytes) else (validity or '')
        last = int(job.get('imap_uid') or 0) if (job.get('imap_validity') or '') == validity else 0
        # the day before, because a server counts days in its own time zone
        before = since - timedelta(days=1)
        day = f"{before.day:02d}-{MONTHS[before.month - 1]}-{before.year}"
        typ, data = conn.uid('SEARCH', None, 'UID', f'{last + 1}:*', 'SINCE', day)
        if typ != 'OK':
            raise InboxUnreachable("The inbox could not be searched.")
        uids = sorted(u for u in (int(x) for x in ((data or [b''])[0] or b'').split()) if u > last)
        counts['more'] = len(uids) > MESSAGES_PER_READ
        for uid in uids[:MESSAGES_PER_READ]:
            typ, data = conn.uid('FETCH', str(uid), f'(INTERNALDATE BODY.PEEK[]<0.{BYTES_PER_MESSAGE}>)')
            found = next((d for d in data or [] if isinstance(d, tuple)), None) if typ == 'OK' else None
            if found:
                arrived = imaplib.Internaldate2tuple(b' '.join(x if isinstance(x, bytes) else x[0] for x in data if x))
                if not arrived or datetime.fromtimestamp(time.mktime(arrived), timezone.utc) >= since:
                    counts['read'] += 1
                    counts['acted'] += _act_on(user, found[1])
            last = uid
            _rpc('mail_away_read', p_user=user, p_uid=last, p_validity=validity)
        return counts
    except (OSError, imaplib.IMAP4.error) as err:
        raise InboxUnreachable("The connection to the inbox was lost.") from err


def _act_on(user: str, raw: bytes) -> int:
    try:
        heard = inbox_reading.understand(inbox_reading.read_email(raw))
    except Exception:
        log.warning("One inbox message could not be understood and is skipped")
        return 0
    if heard['kind'] == 'nothing' or not (heard['emails'] or heard['ids']):
        return 0
    ours = _rpc('mail_away_match', p_user=user, p_ids=heard['ids'], p_emails=heard['emails']) or []
    if not ours:
        return 0                                      # not about anything we sent
    until = heard.get('until')
    people = {p['email']: p.get('company') or '' for p in (ours if heard['kind'] == 'bounce' else ours[:1])}
    if heard['kind'] == 'optout':                     # also the address they wrote from
        people.update({e: '' for e in heard['emails'] if e not in people})
    for email, company in people.items():
        _rpc('mail_away_event', p_user=user, p_kind=heard['kind'], p_email=email, p_company=company, p_until=until.isoformat() if until else None)
    return 1


# ───────────── sending ─────────────

def build_message(account: dict, mail: dict) -> EmailMessage:
    """The email as the PC would have sent it (raptor/outreach/mailbox.py build_message): the same closing lines and the same way to opt out."""
    address, name, signature = account['from_email'], account.get('from_name') or '', str((account.get('smtp_config') or {}).get('signature') or '')
    line = lambda text: re.sub(r'[\r\n]+', ' ', str(text or '')).strip()          # noqa: E731
    msg = EmailMessage()
    msg['Subject'] = line(mail['subject'])[:200]
    msg['From'] = formataddr((line(name), address))
    msg['To'] = mail['to_email']
    msg['Date'] = formatdate(localtime=False)
    msg['Message-ID'] = make_msgid(domain=address.split('@')[-1])
    if mail.get('in_reply_to'):
        msg['In-Reply-To'] = msg['References'] = line(mail['in_reply_to'])
    msg['List-Unsubscribe'] = f"<mailto:{address}?subject=unsubscribe>"
    footer = ['', '--', name] + ([signature] if signature else []) + [OPT_OUT_LINE]
    html = mail.get('body_html') or ''
    msg.set_content((mail.get('body') or providers._html_to_text(html)).rstrip() + '\n' + '\n'.join(footer) + '\n')
    if html:
        if 'unsubscribe' not in html.lower():
            from html import escape
            html += '<div style="margin-top:1.2em;color:#777;font-size:12px">--<br>' + '<br>'.join(escape(x) for x in footer[2:]) + '</div>'
        msg.add_alternative(html, subtype='html')
    return msg


def send_one(user: str, account: dict, password: str) -> int:
    mail = _rpc('mail_away_claim', p_user=user)
    if not mail:
        return 0
    done = lambda status, **more: _rpc('mail_away_done', p_id=mail['id'], p_status=status, **more)       # noqa: E731
    later = lambda minutes: (datetime.now(timezone.utc) + timedelta(minutes=minutes)).isoformat()         # noqa: E731
    try:
        msg = build_message(account, mail)
        sender = providers.SmtpProvider({**(account.get('smtp_config') or {}), 'password': password}, user_id=user)
    except Exception as err:
        done('failed', p_error=f"This email could not be put together ({type(err).__name__}).")
        return 0
    try:
        sent_as = sender.send_message(account['from_email'], mail['to_email'], msg)
    except Exception as err:
        text = str(err)
        if getattr(err, 'maybe_sent', False):
            done('unknown', p_message_id=msg['Message-ID'], p_error="The connection was lost while this email was being sent, so it may or may not have arrived. It is not sent again by itself.")
        elif 'rejected the username or password' in text:
            done('later', p_error=text, p_retry_at=later(15))
            _rpc('mail_away_problem', p_user=user, p_problem="Your mail server did not accept the sign-in. The app password has probably changed: connect the mailbox again in Email > Mailbox.")
        elif inbox_reading._SENDER_BLOCKED_RE.search(text):
            done('later', p_error=text, p_retry_at=later(240))
            _rpc('mail_away_problem', p_user=user, p_problem="Your mail provider refuses to send for your mailbox. Sign in to it on the web to see why.")
        elif isinstance(err, providers.ProviderUnavailable):
            done('later', p_error=text, p_retry_at=later(15))
        elif isinstance(err, (providers.ProviderRateLimited, ValueError)):
            done('later', p_error=text, p_retry_at=later(60))
        else:
            done('failed', p_error=text, p_invalid=bool(inbox_reading._BAD_ADDRESS_RE.search(text)))
        return 0
    done('sent', p_message_id=sent_as)
    if not mail.get('from_pc', True):                 # the PC never had this one, so it cannot put it in the company inbox
        company_mail.record_server_mail({**account, 'provider': 'smtp'}, mail['to_email'], mail['subject'], mail.get('body_html') or '', mail['id'], 'relay')
    return 1


# ───────────── the scheduled step ─────────────

def one_mailbox(job: dict) -> dict:
    account = supabase.table('email_accounts').select('*').eq('id', job['account_id']).eq('owner_id', job['user_id']).single().execute().data
    password = key_vault.decrypt_key(account['encrypted_api_key'])
    try:
        conn = open_inbox(account, password)
        try:
            counts = read_replies(job, conn)
        finally:
            _leave(conn)
    except InboxRefused as err:
        _rpc('mail_away_problem', p_user=job['user_id'], p_problem=str(err))
        return {}
    except InboxUnreachable:
        return {}
    sent = send_one(job['user_id'], account, password) if providers.smtp_enabled() and not counts['more'] else 0
    return {'answers': counts['acted'], 'sent': sent}


def run(seconds: float = SECONDS_PER_RUN, clock=time.monotonic) -> dict:
    """Counts only: the scheduler's log is public."""
    started, total = clock(), {'mailboxes': 0, 'answers': 0, 'sent': 0}
    while clock() - started < seconds:
        try:
            jobs = _rpc('mail_away_due', p_limit=1)
        except Exception as err:
            if _not_installed(err):
                return {}
            raise
        if not jobs:
            break
        total['mailboxes'] += 1
        try:
            for name, n in one_mailbox(jobs[0]).items():
                total[name] += n
        except Exception as err:
            log.error("A mailbox could not be served while its PC is off: %s", type(err).__name__)       # no address, no words
    return total


# ───────────── the switch ─────────────

@router.get("/away", dependencies=[Depends(pro_required)])
def can_do():
    """Can this server send from people's own mailboxes? Without that it can only read the answers."""
    return {'sends': providers.smtp_enabled()}


@router.post("/away/on", dependencies=[Depends(pro_required)])
def switch_on(payload: dict = Body(...), user_id: str = Depends(get_current_user)):
    """Switched on only after the server itself signed in to the inbox and, where it can send, to the mail server."""
    if payload.get('agreed') is not True:
        raise HTTPException(status_code=400, detail="Please confirm first.")
    address = str(payload.get('address') or '').strip().lower()
    rows = supabase.table('email_accounts').select('*').eq('owner_id', user_id).eq('provider', 'desktop').order('created_at', desc=True).execute().data or []
    account = next((r for r in rows if str(r.get('from_email') or '').strip().lower() == address and r.get('encrypted_api_key') and (r.get('smtp_config') or {}).get('host')), None)
    if not account:
        raise HTTPException(status_code=404, detail="This mailbox is not saved on your account yet. Connect it again in the PC app, Email > Mailbox.")
    password = key_vault.decrypt_key(account['encrypted_api_key'])
    if password.startswith('oauth2:'):
        raise HTTPException(status_code=400, detail="A mailbox connected with the Google or Microsoft sign-in button cannot do this yet. It works with an app password.")
    try:
        _leave(open_inbox(account, password))
        if providers.smtp_enabled():
            providers.SmtpProvider({**account['smtp_config'], 'password': password}).check_connection()
    except (InboxRefused, InboxUnreachable, ValueError, RuntimeError, providers.ProviderRateLimited) as err:
        raise HTTPException(status_code=400, detail=f"Not switched on. {err}")
    try:
        _rpc('mail_away_on', p_user=user_id, p_address=account['from_email'])
    except Exception as err:
        if _not_installed(err):
            raise HTTPException(status_code=503, detail="This is not available yet.")
        raise
    return {'on': True, 'sends': providers.smtp_enabled()}
