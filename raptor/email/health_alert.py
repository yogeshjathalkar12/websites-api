"""
health_alert.py - tells Shoonya when a company's email turns red (database: 2027-01-05_b_red_alert.sql).

The figures are the ones of the private page (mail_health_figures). The rules below are the page's own "needs action" rules, written in the web app's
src/lib/mailHealth.ts (reasons() with level 'act'): change both together; tests/test_health_alert.py keeps the numbers equal. "Could not check" is never red.
Who is told, and that it happens once per company, is decided in the database (mail_health_alert).
"""
import time

MIN_EMAILS, BOUNCE_ACT, COMPLAINT_ACT = 20, 5, 0.3
CHECK_EVERY = 3600
_last = 0.0


def red_reasons(h: dict) -> list:
    out = []
    n = lambda key: h.get(key) or 0
    share = lambda part, of: 100 * part / of if of else 0
    if h.get('listed'):
        out.append('The domain is on a blocklist.')
    paused = h.get('paused') or []
    if 'blocked' in paused:
        out.append('Their email provider blocked the mailbox.')
    if 'bounces' in paused:
        out.append('Raptor stopped sending: too many bounces.')
    week = n('sent_7') >= MIN_EMAILS
    sent, bounced, when = (n('sent_7'), n('bounced_7'), '7 days') if week else (n('sent_30'), n('bounced_30'), '30 days')
    if sent >= MIN_EMAILS and bounced >= 3 and share(bounced, sent) >= BOUNCE_ACT:
        out.append(f"{share(bounced, sent):.1f}% of their emails bounced ({bounced} of {sent}, {when}).")
    if n('complaints_30') >= 2 and share(n('complaints_30'), n('sent_30')) >= COMPLAINT_ACT:
        out.append(f"{n('complaints_30')} people marked an email as spam (30 days).")
    broken = [name for key, name in (('mx', 'MX'), ('spf', 'SPF')) if h.get(key) == 'fail']
    if broken and n('sent_30') >= MIN_EMAILS:
        out.append(f"Their domain set-up is broken: {', '.join(broken)}.")
    return out


def check_due(db=None, now: float = None) -> dict:
    """At most once an hour: the scheduled run comes more often than the figures change."""
    global _last
    now = time.time() if now is None else now
    if now - _last < CHECK_EVERY:
        return {}
    if db is None:
        from raptor.utility.raptor_auth import supabase as db
    try:
        figures = db.rpc('mail_health_figures', {}).execute().data or {}
    except Exception as err:
        if 'PGRST202' in str(err) or '42883' in str(err) or 'Could not find the function' in str(err):
            return {}                      # the SQL is not run yet
        raise
    reds = [{'id': c['id'], 'name': c['name'], 'why': ' '.join(why)} for c in figures.get('companies') or [] if (why := red_reasons(c))]
    told = db.rpc('mail_health_alert', {'p_reds': reds}).execute().data or 0
    _last = now
    return {'told': told}
