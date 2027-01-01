"""raptor/tick.py - ONE scheduled call that keeps everything moving while nobody has Raptor open.

Until now these only ran when someone's browser or desktop asked: the WhatsApp and text messages the CRM queued (the web app called /crm/dispatch
whenever a tab was open) and the campaigns, WhatsApp and text sequences (each had its own /tick that nothing called), and since 2027-01-05 the email sequences, triggers, follow-ups and A/B
winners. This module runs them from one
endpoint, so ONE scheduler entry is enough: the database's own clock (db/migrations/2027-01-05_c_scheduled_run.sql, every ten minutes) and, as a spare,
the website repository's `raptor-tick` workflow, which GitHub starts only every few hours. Two runs never overlap.

NOT in here on purpose: the CRM automations (`crm-automations.yml`, hourly) and the connections' refresh (`connections-refresh.yml`) already have a scheduler
of their own, and running them from here as well would run them twice.

  POST /api/raptor/tick        header X-Automation-Secret = AUTOMATION_CRON_SECRET (the same secret the individual /tick routes already use)

Rules: every step runs on its own (one failing never stops the rest), the whole call keeps inside a time budget (what is left is reported as
deferred and done next time), and the answer holds COUNTS ONLY: the scheduler's log is public in a public repository, so it must never contain a name,
an address, a message or an error text.
"""
import hmac
import logging
import os
import threading
import time

from fastapi import APIRouter, Header, HTTPException

log = logging.getLogger(__name__)
router = APIRouter()
_running = threading.Lock()

BUDGET_SECONDS = 80            # Render closes a request after about 100 seconds
OWNERS_PER_STEP = 25           # organizations served per step per call (the queues are served a batch at a time, oldest first)
RELAY_FILE_DAYS = 7
EMAILS_PER_STEP = 15           # emails one step may send in one call: sending takes a second or two each, and the next call goes on


def _check_secret(secret):
    expected = os.environ.get('AUTOMATION_CRON_SECRET')
    if not expected:
        raise HTTPException(status_code=500, detail="AUTOMATION_CRON_SECRET is not set on the server.")
    if not secret or not hmac.compare_digest(secret.encode(), expected.encode()):
        raise HTTPException(status_code=401, detail="Invalid or missing X-Automation-Secret header.")


def _total(value) -> int:
    """The sum of every whole number inside an answer: all a public log may learn about what a step did."""
    if isinstance(value, bool):
        return 0
    if isinstance(value, int):
        return value
    if isinstance(value, dict):
        return sum(_total(v) for v in value.values())
    if isinstance(value, (list, tuple)):
        return sum(_total(v) for v in value)
    return 0


def _db():
    from raptor.utility.raptor_auth import supabase
    return supabase


def owners_with_pending(db, table: str, limit: int = OWNERS_PER_STEP) -> list:
    """The organizations with something waiting in one of the CRM's send queues (deal_whatsapp, deal_sms), oldest waiting first."""
    rows = db.table(table).select('owner_id').eq('status', 'pending').order('created_at').limit(500).execute().data or []
    seen = []
    for r in rows:
        if r.get('owner_id') and r['owner_id'] not in seen:
            seen.append(r['owner_id'])
    return seen[:limit]


# ───────────── the steps ─────────────

def step_whatsapp_crm() -> dict:
    from raptor.whatsapp import router as wa
    out = {}
    for owner in owners_with_pending(_db(), 'deal_whatsapp'):
        try:
            out[owner] = wa._dispatch_crm_whatsapp(owner)
        except Exception:
            log.exception("WhatsApp CRM dispatch failed for one organization")
    return out


def step_sms_crm() -> dict:
    from raptor.sms import engine, router as sms
    out = {}
    for owner in owners_with_pending(_db(), 'deal_sms'):
        try:
            out[owner] = engine.dispatch_crm(sms._db(), org_id=owner, get_secret=sms._secret, public_api=sms._public(), record_for=sms._record_for)
        except Exception:
            log.exception("SMS CRM dispatch failed for one organization")
    return out


def step_whatsapp() -> dict:
    from raptor.whatsapp import router as wa
    return wa.tick()


def step_sms() -> dict:
    from raptor.sms import router as sms
    return sms.tick()


def step_email() -> dict:
    from raptor.email import router as email
    return email.tick()


def step_email_pc_off() -> dict:
    """Answers and waiting emails of people whose PC is off and who asked for that (raptor/email/away.py)."""
    from raptor.email import away
    return away.run()


def _sequences_ready() -> bool:
    """The email sequences, triggers and follow-ups run from here only once 2027-01-05_a_mixed_sequences.sql is in: that file first pauses the ones that had
    been stuck for days, so that nobody is emailed out of the blue."""
    try:
        _db().table('email_sequences').select('stop_on_reply').limit(1).execute()
        return True
    except Exception as err:
        if '42703' in str(err) or 'stop_on_reply' in str(err):
            return False
        raise


def step_email_triggers() -> dict:
    from raptor.email import triggers
    return triggers.process_due_trigger_events(limit=EMAILS_PER_STEP) if _sequences_ready() else {}


def step_email_sequences() -> dict:
    from raptor.email import sequences
    return sequences.process_due_sequence_steps(limit=EMAILS_PER_STEP) if _sequences_ready() else {}


def step_email_followups() -> dict:
    from raptor.email import branching
    return branching.process_due_followups(limit=EMAILS_PER_STEP) if _sequences_ready() else {}


def step_ab_tests() -> dict:
    from raptor.email import ab_testing
    return ab_testing.check_and_finalize_due_tests() if _sequences_ready() else {}


def step_red_alert() -> dict:
    """A notice for Shoonya when a company's mailbox or domain gets into trouble."""
    from raptor.email import health_alert
    return health_alert.check_due()


def step_relay_files() -> dict:
    """Deletes files that went with web-written email and were never collected (db/migrations/2026-12-07_b_relay_attachments.sql)."""
    db = _db()
    names = [n if isinstance(n, str) else next(iter(n.values()), '') for n in (db.rpc('relay_purge_attachments', {'p_days': RELAY_FILE_DAYS}).execute().data or [])]
    names = [n for n in names if n]
    if names:
        db.storage.from_('relay-attachments').remove(names)
    return {'removed': len(names)}


def step_mail_health() -> dict:
    """Looks at the sending domains of a few mailboxes connected on the web, each once a day, and tells the owner when something turned worse."""
    from raptor.email import reputation
    return reputation.check_due()


def step_good_bad() -> dict:
    """Good news and bad news of every company, each told once (raptor/good_bad.py)."""
    from raptor import good_bad
    return good_bad.run()


def step_push() -> dict:
    """Alerts for phones that were not reached at once (raptor/push.py)."""
    from raptor import push
    return {'sent': push.run()['sent']}


# Order matters a little: what people are waiting on right now first, housekeeping last.
STEPS = [
    ('push', step_push), ('whatsapp_crm', step_whatsapp_crm), ('sms_crm', step_sms_crm), ('email_pc_off', step_email_pc_off), ('email', step_email), ('email_triggers', step_email_triggers),
    ('email_sequences', step_email_sequences), ('email_followups', step_email_followups), ('ab_tests', step_ab_tests), ('whatsapp', step_whatsapp), ('sms', step_sms),
    ('relay_files', step_relay_files), ('mail_health', step_mail_health), ('red_alert', step_red_alert), ('good_bad', step_good_bad),
]


def run_all(steps=None, budget: float = BUDGET_SECONDS, clock=time.monotonic) -> dict:
    """Runs the steps in order. -> {name: {ok: True, items: n} | {ok: False} | {deferred: True}}: counts and flags only."""
    started = clock()
    report = {}
    for name, fn in steps if steps is not None else STEPS:
        if clock() - started > budget:
            report[name] = {'deferred': True}
            continue
        try:
            report[name] = {'ok': True, 'items': _total(fn())}
        except Exception:
            log.exception("The scheduled step '%s' failed", name)
            report[name] = {'ok': False}
    return report


@router.post("/tick")
def tick(x_automation_secret: str = Header(None)):
    _check_secret(x_automation_secret)
    if not _running.acquire(blocking=False):           # the other clock was first
        return {'another_run': {'deferred': True}}
    try:
        return run_all()
    finally:
        _running.release()
