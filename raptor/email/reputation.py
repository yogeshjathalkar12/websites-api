"""
reputation.py — domain/reputation monitoring. Everything else in this
service (warmup pacing, suppression, business hours, the shared daily
cap) exists to PROTECT deliverability; this module is the part that
actually checks whether it's working.

Two kinds of checks, deliberately run at different cadences:
  - Send health (bounce_rate, complaint_rate) — computed from this
    account's own email_events, cheap, no network calls beyond the DB.
  - Domain authentication + blocklist (spf, dmarc, dkim, blocklist) —
    real DNS lookups. Heavier, and these don't change minute to minute,
    so /reputation-tick in router.py should run once or twice a day,
    not on the same 1-3 minute rhythm as /tick.

No new dependency for DNS: TXT lookups (SPF/DMARC/DKIM) go through
Google's public DNS-over-HTTPS JSON API via stdlib urllib rather than
adding a DNS library. Blocklist
checking (Spamhaus DBL) is a plain A-record lookup, which stdlib socket
already handles natively — resolves = listed, NXDOMAIN = not listed.

Alerting reuses the existing `notifications` table rather than
inventing a new mechanism, and only fires on a genuine STATUS
TRANSITION (see check_and_store) — a persistent problem shouldn't spam
a fresh notification every single tick.
"""
import json
import socket
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone

from raptor.utility.raptor_auth import supabase
from .warmup import SENT_EVENT_TYPES

BOUNCE_WARNING_PCT = 2.0    # Google/Yahoo bulk-sender guidance treats ~2%+ as a warning sign
BOUNCE_CRITICAL_PCT = 5.0   # sustained 5%+ risks throttling/blocking from major providers
COMPLAINT_WARNING_PCT = 0.1
COMPLAINT_CRITICAL_PCT = 0.3

STATUS_RANK = {'ok': 0, 'not_applicable': 0, 'unknown': 0, 'warning': 1, 'critical': 2}


def _rate_status(rate: float, warning: float, critical: float) -> str:
    if rate >= critical:
        return 'critical'
    if rate >= warning:
        return 'warning'
    return 'ok'


def check_send_health(account_id: str, window_days: int = 7) -> dict:
    since = (datetime.now(timezone.utc) - timedelta(days=window_days)).isoformat()

    events = (
        supabase.table('email_events')
        .select('event_type')
        .eq('account_id', account_id)
        .gte('created_at', since)
        .execute()
        .data
    ) or []

    counts: dict = {}
    for e in events:
        counts[e['event_type']] = counts.get(e['event_type'], 0) + 1

    sent = sum(counts.get(t, 0) for t in SENT_EVENT_TYPES)
    bounced = counts.get('bounced', 0)
    complained = counts.get('complained', 0)
    bounce_rate = round((bounced / sent) * 100, 2) if sent else 0.0
    complaint_rate = round((complained / sent) * 100, 2) if sent else 0.0

    return {
        'bounce_rate': {
            'status': _rate_status(bounce_rate, BOUNCE_WARNING_PCT, BOUNCE_CRITICAL_PCT) if sent else 'ok',
            'detail': f"{bounce_rate}% bounce rate over the last {window_days}d ({bounced}/{sent} sent)",
        },
        'complaint_rate': {
            'status': _rate_status(complaint_rate, COMPLAINT_WARNING_PCT, COMPLAINT_CRITICAL_PCT) if sent else 'ok',
            'detail': f"{complaint_rate}% complaint rate over the last {window_days}d ({complained}/{sent} sent)",
        },
    }


def _domain_of(email: str) -> str:
    return (email or '').split('@')[-1].strip().lower()


def _doh_txt_lookup(hostname: str):
    """The TXT records, [] when the name really has none, None when the lookup itself failed: a DNS hiccup must never be
    shown to somebody as a missing record."""
    try:
        url = 'https://dns.google/resolve?' + urllib.parse.urlencode({'name': hostname, 'type': 'TXT'})
        # nosec B310 - the URL is built above with a fixed https:// scheme and host
        with urllib.request.urlopen(url, timeout=5) as resp:  # nosec B310
            data = json.loads(resp.read())
        if data.get('Status') not in (0, 3):  # 0 = answered, 3 = no such name; anything else is the resolver's trouble
            return None
        answers = data.get('Answer') or []
        return [a['data'].strip('"') for a in answers if a.get('type') == 16]  # DNS type 16 = TXT
    except Exception as err:
        print(f"DNS TXT lookup failed: {type(err).__name__}")
        return None


_NO_SUCH_NAME = {getattr(socket, n) for n in ('EAI_NONAME', 'EAI_NODATA') if hasattr(socket, n)}


def _is_domain_blocklisted(domain: str):
    """Returns True/False, or None if the check itself failed (network
    issue) — deliberately distinct from a confirmed 'not listed', so a
    transient DNS failure never gets reported as a false-positive clean
    bill of health."""
    try:
        answer = socket.gethostbyname(f"{domain}.dbl.spamhaus.org")
        # 127.0.1.x = listed. 127.255.255.x = Spamhaus refuses to answer this server (public resolver, too many questions): says nothing about the domain.
        return True if answer.startswith('127.0.1.') and answer != '127.0.1.255' else None
    except socket.gaierror as err:
        return False if err.errno in _NO_SUCH_NAME else None  # only "no such name" means not listed; a timeout does not
    except Exception as err:
        print(f"Blocklist check failed: {type(err).__name__}")
        return None


def check_domain_authentication(account: dict) -> dict:
    domain = _domain_of(account.get('from_email', ''))
    results = {}

    spf_records = _doh_txt_lookup(domain)
    unread = {'status': 'unknown', 'detail': 'The lookup did not answer. It is tried again later.'}
    has_spf = any(r.lower().startswith('v=spf1') for r in spf_records or [])
    results['spf'] = {
        'status': 'ok' if has_spf else 'warning',
        'detail': 'SPF record found' if has_spf else f'No SPF (v=spf1) TXT record found on {domain} — receiving servers can\'t verify you\'re allowed to send as this domain',
    }

    if spf_records is None:
        results['spf'] = dict(unread)

    dmarc_records = _doh_txt_lookup(f"_dmarc.{domain}")
    has_dmarc = any(r.lower().startswith('v=dmarc1') for r in dmarc_records or [])
    results['dmarc'] = {
        'status': 'ok' if has_dmarc else 'warning',
        'detail': 'DMARC record found' if has_dmarc else f'No DMARC (v=DMARC1) TXT record found on _dmarc.{domain}',
    }

    if dmarc_records is None:
        results['dmarc'] = dict(unread)

    # A DKIM record lives under a selector that depends on the mail provider
    # (Google, Microsoft and Zoho all differ), so there is no generic lookup.
    results['dkim'] = {
        'status': 'not_applicable',
        'detail': "DKIM can't be checked automatically for your own mailbox. Check it in your mail provider's admin settings.",
    }

    listed = _is_domain_blocklisted(domain)
    if listed is None:
        results['blocklist'] = {'status': 'unknown', 'detail': 'Blocklist check failed (network issue) — try again later'}
    else:
        results['blocklist'] = {
            'status': 'critical' if listed else 'ok',
            'detail': f'{domain} IS listed on Spamhaus DBL — this will badly hurt deliverability' if listed else f'{domain} is not on the Spamhaus Domain Block List',
        }

    return results


def run_full_check(account: dict) -> dict:
    checks = dict(check_send_health(account['id']))
    checks.update(check_domain_authentication(account))
    return checks


def _notify_owner(owner_id: str, check_type: str, new_status: str, detail: str) -> None:
    label = check_type.replace('_', ' ')
    if new_status == 'critical':
        ntype, title = 'alert', f"Deliverability alert: {label}"
    elif new_status == 'warning':
        ntype, title = 'warning', f"Deliverability warning: {label}"
    else:
        ntype, title = 'success', f"Resolved: {label}"

    supabase.table('notifications').insert({
        'owner_id': owner_id,
        'type': ntype,
        'display_mode': 'inbox',
        'title': title,
        'body': detail,
        'action_label': 'Review',
        'action_url': '/email/analytics',
    }).execute()


def check_and_store(account: dict) -> dict:
    """Runs every check for one account, persists current status to
    email_reputation_status (upserted, one row per account+check_type),
    and notifies the account owner only on a genuine transition — never
    on a repeat 'still critical' tick, which would just be alert spam."""
    checks = run_full_check(account)

    existing = {
        r['check_type']: r['status']
        for r in (
            supabase.table('email_reputation_status')
            .select('check_type, status')
            .eq('account_id', account['id'])
            .execute()
            .data
        ) or []
    }

    for check_type, result in checks.items():
        new_status = result['status']
        old_status = existing.get(check_type)
        if new_status == 'unknown' and old_status not in (None, 'unknown'):
            continue  # could not look this time: keep what was known, and never tell somebody it is solved

        if old_status is not None and old_status != new_status:
            went_worse = STATUS_RANK.get(new_status, 0) > STATUS_RANK.get(old_status, 0)
            resolved = STATUS_RANK.get(new_status, 0) == 0 and STATUS_RANK.get(old_status, 0) > 0
            if went_worse or resolved:
                _notify_owner(account['owner_id'], check_type, new_status, result['detail'])

        supabase.table('email_reputation_status').upsert({
            'account_id': account['id'],
            'check_type': check_type,
            'status': new_status,
            'detail': result['detail'],
            'checked_at': datetime.now(timezone.utc).isoformat(),
        }, on_conflict='account_id,check_type').execute()

    return checks


def check_due(limit: int = 5, hours: int = 24, now=None) -> dict:
    """The few mailboxes whose check is the oldest, each at most once a day: small enough for the ten-minute scheduled run (raptor/tick.py).
    The mailbox's owner gets a notice when something turned worse, and Shoonya's private page shows it (2027-01-04_a_mail_health.sql)."""
    now = now or datetime.now(timezone.utc)
    accounts = supabase.table('email_accounts').select('*').order('created_at').limit(1000).execute().data or []
    rows = supabase.table('email_reputation_status').select('account_id, checked_at').eq('check_type', 'spf').limit(1000).execute().data or []
    last = {r['account_id']: datetime.fromisoformat(r['checked_at'].replace('Z', '+00:00')) for r in rows}
    never = datetime.min.replace(tzinfo=timezone.utc)
    due = sorted((a for a in accounts if last.get(a['id'], never) < now - timedelta(hours=hours)), key=lambda a: last.get(a['id'], never))
    done = 0
    for account in due[:limit]:
        try:
            check_and_store(account)
            done += 1
        except Exception as err:
            print(f"Reputation check failed for one account: {type(err).__name__}")
    return {'checked': done}


def check_all_accounts() -> dict:
    accounts = supabase.table('email_accounts').select('*').execute().data or []
    results = {}
    for account in accounts:
        try:
            results[account['id']] = check_and_store(account)
        except Exception as err:
            print(f"Reputation check failed for account {account['id']}: {err}")
    return {'checked': len(results), 'accounts': results}