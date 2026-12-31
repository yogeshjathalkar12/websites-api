"""
contact_rules.py - may this person be emailed AGAIN yet? One answer for campaigns, their follow-ups, sequences and triggers.

A person who was emailed by ONE of them in the last N days is not emailed by ANOTHER: the second one waits and goes out later. N is chosen by the
person: each campaign, sequence and trigger has its own (`days_between`), and where none was chosen the mailbox's number is used. 0 = no wait.

  * the same flow may go on: step 2 of the same sequence, a campaign's own follow-up;
  * receipts and other transactional mail never wait, and do not make other mail wait;
  * a trigger that answers something the person just did (signed up, bought, left a full cart) does not wait, unless days were chosen for it.

Who was emailed is one database function (`email_recent_contact`, db/migrations/2027-01-01_a_email_days_between.sql). It looks at every mailbox of the
same person, at emails sent from the CRM's deal cards and, where that table exists, at what the PC app sent. Until that file has been run the accounts
have no `days_between` column: nothing waits and everything works as before.
"""
from datetime import datetime, timedelta, timezone

from raptor.utility.raptor_auth import supabase

MAX_DAYS = 365
CHUNK = 100                              # people asked about in one request
RECHECK = timedelta(hours=3)             # a waiting person is looked at again after this, so a changed number of days soon counts
LATE_AFTER = timedelta(days=3)           # "your cart is waiting" makes no sense a week later: a trigger email that cannot go within this is dropped
# Events that ARE something the person did: the email is an answer to it.
PERSON_CAUSED = ('signup', 'purchase', 'cart_abandoned', 'replied', 'meeting_booked', 'form_submitted')


def _days(value):
    return value if isinstance(value, int) and not isinstance(value, bool) and 0 <= value <= MAX_DAYS else None


def installed(account: dict) -> bool:
    return 'days_between' in (account or {})


def days_for(account: dict, flow_row: dict = None) -> int:
    """The number for one campaign, sequence or trigger: its own, else the mailbox's. 0 while the database part is not there."""
    if not installed(account):
        return 0
    own = _days((flow_row or {}).get('days_between'))
    return own if own is not None else _days(account.get('days_between')) or 0


def days_for_trigger(account: dict, trigger: dict) -> int:
    if _days(trigger.get('days_between')) is None and str(trigger.get('event_key') or '').strip().lower() in PERSON_CAUSED:
        return 0
    return days_for(account, trigger)


def _when(value):
    t = datetime.fromisoformat(str(value).replace('Z', '+00:00'))
    return t if t.tzinfo else t.replace(tzinfo=timezone.utc)


def waiting(account: dict, flow: str, days: int, emails: list, now: datetime = None) -> dict:
    """{email (lower case): the moment they may be emailed by `flow`} for those another flow emailed in the last `days` days. When the question
    cannot be answered right now everyone asked about waits a little: too late is better than too often."""
    now = now or datetime.now(timezone.utc)
    wanted = list(dict.fromkeys(str(e or '').strip().lower() for e in emails if e))
    if days <= 0 or not wanted:
        return {}
    out = {}
    for i in range(0, len(wanted), CHUNK):
        part = wanted[i:i + CHUNK]
        try:
            rows = supabase.rpc('email_recent_contact', {
                'p_account': account['id'], 'p_flow': flow, 'p_emails': part, 'p_since': (now - timedelta(days=days)).isoformat(),
            }).execute().data or []
        except Exception as err:
            print(f"Could not ask who was emailed recently ({flow}): {type(err).__name__}")
            out.update({email: now + timedelta(minutes=10) for email in part})
            continue
        for row in rows:
            until = _when(row['contacted_at']) + timedelta(days=days)
            if until > now and until > out.get(row['email'], now):
                out[row['email']] = until
    return out


def look_again_at(until: datetime, now: datetime = None) -> str:
    return min(until, (now or datetime.now(timezone.utc)) + RECHECK).isoformat()
