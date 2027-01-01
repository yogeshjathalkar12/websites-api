"""raptor/tick.py - ONE scheduled call that keeps everything moving while nobody has Raptor open.

Until now these only ran when someone's browser or desktop asked: the WhatsApp and text messages the CRM queued (the web app called /crm/dispatch
whenever a tab was open) and the campaigns, WhatsApp and text sequences (each had its own /tick that nothing called). This module runs them from one
endpoint, so ONE scheduler entry (the website repository's `raptor-tick` workflow) is enough.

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
import time

from fastapi import APIRouter, Header, HTTPException

log = logging.getLogger(__name__)
router = APIRouter()

BUDGET_SECONDS = 80            # Render closes a request after about 100 seconds
OWNERS_PER_STEP = 25           # organizations served per step per call (the queues are served a batch at a time, oldest first)
RELAY_FILE_DAYS = 7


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


# Order matters a little: what people are waiting on right now first, housekeeping last.
STEPS = [
    ('whatsapp_crm', step_whatsapp_crm), ('sms_crm', step_sms_crm), ('email', step_email), ('whatsapp', step_whatsapp), ('sms', step_sms),
    ('relay_files', step_relay_files), ('mail_health', step_mail_health),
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
    return run_all()
