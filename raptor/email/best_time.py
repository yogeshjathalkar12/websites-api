"""
best_time.py - at which hour does this person usually read? (database: 2027-01-05_a_mixed_sequences.sql, function email_reading_hours)

A campaign or sequence can be told to send to each person at their own best hour. What counts: when they answered (3), clicked (2) or opened (1) during
the last 180 days, in the mailbox's time zone. Opens are estimates (some mail programs fetch the picture by themselves), which is why one open decides nothing:
  - with 3 points or more a person's own hours decide;
  - with fewer, the hours of everybody this company writes to, once there are 30 signs;
  - with fewer than that, there is no best hour and the email simply goes out.
Always inside the mailbox's sending hours, never more than a day later, and asked once per email: nobody can be put off again and again.
"""
from datetime import datetime, timedelta, timezone

from raptor.utility.raptor_auth import supabase
from .warmup import _account_zoneinfo

PERSON_POINTS = 3
EVERYBODY_SIGNS = 30
CHUNK = 200


def best_hour(own: dict, everybody: dict, signs: int, start: int, end: int):
    """The hour (0-23) or None when too little is known."""
    own = {int(h): float(w) for h, w in (own or {}).items()}
    everybody = {int(h): float(w) for h, w in (everybody or {}).items()}
    hours = range(start, end + 1)
    if sum(own.get(h, 0) for h in hours) >= PERSON_POINTS:
        pick, tie = own, everybody
    elif signs >= EVERYBODY_SIGNS and any(everybody.get(h) for h in hours):
        pick, tie = everybody, {}
    else:
        return None
    # the hours next to it count half, so a habit around 10 beats a single late evening
    near = lambda table, h: table.get(h, 0) + 0.5 * (table.get(h - 1, 0) + table.get(h + 1, 0))
    return max(hours, key=lambda h: (near(pick, h), pick.get(h, 0), near(tie, h), -h))


def next_time(account: dict, hour: int, now: datetime) -> datetime:
    """The next moment it is that hour on the mailbox's clock: now, when it already is."""
    local = now.astimezone(_account_zoneinfo(account))
    if local.hour == hour:
        return now
    slot = local.replace(hour=hour, minute=0, second=0, microsecond=0)
    if slot <= local:
        slot += timedelta(days=1)
    return slot.astimezone(timezone.utc)


def times_for(account: dict, emails: list, now: datetime = None) -> dict:
    """email (small letters) -> when to send. Whoever is missing in the answer can be sent to now. A failed look-up never holds anybody up."""
    now = now or datetime.now(timezone.utc)
    wanted = list(dict.fromkeys(str(e).strip().lower() for e in emails if str(e).strip()))
    out = {}
    for i in range(0, len(wanted), CHUNK):
        part = wanted[i:i + CHUNK]
        try:
            known = supabase.rpc('email_reading_hours', {'p_account': account['id'], 'p_emails': part}).execute().data or {}
        except Exception as err:
            print(f"Could not look up the reading hours: {type(err).__name__}")
            return out
        for email in part:
            hour = best_hour((known.get('people') or {}).get(email), known.get('all'), int(known.get('signals') or 0),
                             account['business_hours_start'], account['business_hours_end'])
            if hour is not None:
                out[email] = next_time(account, hour, now)
    return out
