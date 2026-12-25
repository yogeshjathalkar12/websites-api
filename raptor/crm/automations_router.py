"""
automations_router.py — CRM Automation Engine

This is a background worker, not a normal request-path router. There's no
signed-in user calling it -- a cron job hits POST /run on a schedule (every
15-60 minutes; see the setup notes inside crm.html), it evaluates every
active rule in the `automations` table across every user, and fires
whichever ones match.

What each trigger_type checks:
  contact_no_reply -> hot/active contacts with no interaction in
                       >= trigger_days -- including contacts that have
                       never had one logged, but only once they've existed
                       long enough (a lead added minutes ago doesn't
                       immediately count as "gone quiet")
  deal_stalled      -> deals in one of the organization's open stages that
                       haven't moved in >= trigger_days
  deal_won          -> deals in one of its won stages that were closed since
                       the rule was created, fired exactly once per deal

  contact_created   -> contacts added since the rule counts, trigger_days after they were added
  deal_created      -> the same for deals
  deal_in_stage     -> deals moved into the stage `trigger_value` since the rule was made, and there for trigger_days
  task_overdue      -> open tasks that fell due since the rule was made, trigger_days after their due date
                       (these four act once per record). A rule counts from when it was made, switched on again or had its
                       "when" changed (`counts_from`). `conditions` may narrow any rule: min_value (deals), status
                       (contacts), tag (both).

  contact_score     -> a contact's lead score reaches `trigger_value` (once per contact; the first run only notes those already
                       there: 2026-11-29_c_score_trigger.sql)

...and one of these actions per match:
  log_note        -> inserts an 'interactions' row (type='note') and bumps
                      the contact's last_interaction_at
  create_reminder -> adds a task, due now, for whoever the contact or deal is
                      assigned to (it shows under Tasks)
  webhook         -> POSTs a JSON payload to action_webhook_url (e.g. a Zapier/Make hook): which rule, which record, the
                      record's own fields and, for a deal or task with a contact, that contact
  assign          -> gives the record to the person in `action_value`, if they are active in the organization
  set_status      -> sets the contact's status to `action_value`
  add_tag         -> adds the tag `action_value` to the contact or deal
  notify          -> a notification to whoever the record is assigned to

Every fire is written to 'automation_runs'. That table does double duty:
it's the audit trail ("prove this is really running"), and it's the
de-duplication mechanism -- a rule won't fire again for the same
contact/deal until trigger_days has passed since it last fired for that
target. deal_won is the one exception: since "won" doesn't naturally
expire, it only ever fires once per deal, checked against automation_runs
directly rather than a time window.

Auth: protected by a single shared secret (X-Automation-Secret header,
compared with hmac.compare_digest to avoid timing attacks), not a user
JWT -- there is no user in a cron job. It talks to Supabase with the
service_role key so it can see every user's rows to evaluate triggers.
NEVER expose that key to a browser -- it bypasses every RLS policy in the
project. Because of that, this router also can't rely on `default
auth.uid()` on any insert (that only resolves for authenticated user
sessions, not service-role calls) -- every insert below sets owner_id
explicitly from the row it's acting on.
"""

import os
import hmac
import logging
import re
import socket
import ipaddress
from urllib.parse import urlparse
from typing import Optional
from datetime import datetime, timedelta, timezone

import requests
from fastapi import APIRouter, HTTPException, Header
from supabase import create_client, Client

from raptor.crm import booking_mail_router, task_digest
from raptor import competitor_watch
from raptor import chat_alerts
from raptor import signal_watch
from raptor.crm import weekly_email
from raptor.cloud_sync import router as cloud_sync
from raptor.crm.scoring import score_contact

logger = logging.getLogger("automations_router")
router = APIRouter()

# ── Config ────────────────────────────────────────────────────────────
# Deliberately capable of using a separate Supabase project from
# raptor_auth's, per crm.html's setup notes -- but it reads the SAME env
# var names (SUPABASE_URL/SUPABASE_KEY) that raptor_auth.py already uses,
# which is a collision, not a coincidence to leave alone: if CRM data
# lives in the same project as the rest of Raptor (the common case), this
# just works with the env vars you've already set. If it's a genuinely
# different project, set CRM_SUPABASE_URL / CRM_SUPABASE_KEY and those
# take priority -- so both setups are supported without one silently
# overwriting the other's config.
SUPABASE_URL = os.environ.get("CRM_SUPABASE_URL") or os.environ.get("SUPABASE_URL")
SUPABASE_KEY = os.environ.get("CRM_SUPABASE_KEY") or os.environ.get("SUPABASE_KEY")  # service_role key -- not anon
AUTOMATION_CRON_SECRET = os.environ.get("AUTOMATION_CRON_SECRET")

supabase: Optional[Client] = None
if SUPABASE_URL and SUPABASE_KEY:
    supabase = create_client(SUPABASE_URL, SUPABASE_KEY)
else:
    logger.warning(
        "automations_router: SUPABASE_URL / SUPABASE_KEY not set -- "
        "endpoints will return 500 until the backend is configured."
    )

MAX_TARGETS_PER_RULE = 500      # safety cap so one runaway rule can't process forever
WEBHOOK_TIMEOUT_SECONDS = 10
DEFAULT_TRIGGER_DAYS = 3
NEW_TRIGGERS = ("contact_created", "deal_created", "deal_in_stage", "task_overdue")
VALID_TRIGGER_TYPES = ("contact_no_reply", "deal_stalled", "deal_won", "contact_score") + NEW_TRIGGERS
MAX_SCORED = 50_000                      # contacts looked at for one score rule
VALID_ACTION_TYPES = ("log_note", "create_reminder", "webhook", "assign", "set_status", "add_tag", "notify")
CONTACT_STATUSES = ("new", "cold", "active", "hot")


# ── Guards ────────────────────────────────────────────────────────────
def _require_supabase():
    if not supabase:
        raise HTTPException(
            status_code=500,
            detail="Automation engine is not configured: SUPABASE_URL / SUPABASE_KEY missing.",
        )


def _verify_secret(secret: Optional[str]):
    if not AUTOMATION_CRON_SECRET:
        raise HTTPException(status_code=500, detail="AUTOMATION_CRON_SECRET is not set on the server.")
    # constant-time compare -- a plain `!=` here leaks timing information
    # an attacker could use to guess the secret one character at a time.
    if not secret or not hmac.compare_digest(secret, AUTOMATION_CRON_SECRET):
        raise HTTPException(status_code=401, detail="Invalid or missing X-Automation-Secret header.")


def _utcnow_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _cutoff_iso(days: int) -> str:
    return (datetime.now(timezone.utc) - timedelta(days=max(1, days))).isoformat()


def _is_safe_webhook_url(url: str) -> bool:
    """
    SSRF guard. action_webhook_url is set by a signed-in CRM user through
    the app, but once saved it fires unattended on every cron tick with no
    further review -- so without this check, a rule could point the
    webhook at an internal-only service or a cloud metadata endpoint
    (e.g. 169.254.169.254) and this server would dutifully POST to it on
    a schedule forever. Reject anything that doesn't resolve to a public,
    routable address.
    """
    try:
        parsed = urlparse(url)
        if parsed.scheme not in ("http", "https") or not parsed.hostname:
            return False
        for info in socket.getaddrinfo(parsed.hostname, None):
            ip = ipaddress.ip_address(info[4][0])
            if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_multicast or ip.is_reserved or ip.is_unspecified:
                return False
        return True
    except Exception:
        return False


# ── De-duplication ───────────────────────────────────────────────────
def _already_ran_recently(automation_id: str, contact_id: Optional[str], deal_id: Optional[str], since_iso: Optional[str],
                          task_id: Optional[str] = None) -> bool:
    """True if this rule already fired for this exact target since `since_iso`.
    `since_iso=None` means "ever" -- used for one-shot triggers like deal_won."""
    query = supabase.table("automation_runs").select("id").eq("automation_id", automation_id)
    if task_id:
        query = query.eq("task_id", task_id)
    else:
        if contact_id:
            query = query.eq("contact_id", contact_id)
        if deal_id:
            query = query.eq("deal_id", deal_id)
    if since_iso:
        query = query.gte("ran_at", since_iso)
    try:
        resp = query.limit(1).execute()
        return bool(resp.data)
    except Exception:
        logger.exception("Dedup check failed for automation %s", automation_id)
        return True  # fail safe: skip rather than risk a duplicate/spammy action


# ── Finding targets ──────────────────────────────────────────────────
def _not_deleted(rows) -> list:
    """Leaves out records in the recycle bin (2026-11-28_e_trash.sql). This job reads with the service key, which sees them; before that
    database update there is no `deleted_at` and everything stays."""
    return [r for r in (rows or []) if not r.get("deleted_at")]


# The stages an organization has when it never changed them (raptor-app/src/lib/pipelineStages.ts).
DEFAULT_STAGE_KEYS = {"open": ["lead", "meeting", "negotiation"], "won": ["won"]}


def _stage_keys(owner_id: str, kind: str) -> list:
    """The keys of one organization's stages of a kind ('open' or 'won'). A company renames and adds stages, so the keys are read
    from its pipeline. One that has no stages saved yet uses the defaults. A failed read raises: guessing could act on the wrong deals."""
    rows = supabase.table("pipeline_stages").select("key, type").eq("owner_id", owner_id).execute().data or []
    if not rows:
        return list(DEFAULT_STAGE_KEYS[kind])
    return [r["key"] for r in rows if r.get("type") == kind]


def _find_quiet_contacts(rule: dict, cutoff: str) -> list:
    """hot/active contacts who've gone quiet for >= trigger_days -- including
    contacts that have never had a first interaction logged, but only once
    they've existed at least that long (a lead added 10 minutes ago
    shouldn't immediately get flagged as having "gone quiet")."""
    resp = (
        supabase.table("contacts")
        .select("*")
        .eq("owner_id", rule["owner_id"])
        .in_("status", ["hot", "active"])
        .or_(f"last_interaction_at.lt.{cutoff},last_interaction_at.is.null")
        .limit(MAX_TARGETS_PER_RULE)
        .execute()
    )
    contacts = _not_deleted(resp.data)
    cutoff_dt = datetime.fromisoformat(cutoff)
    out = []
    for c in contacts:
        if not c.get("last_interaction_at"):
            created_at = datetime.fromisoformat(c["created_at"].replace("Z", "+00:00"))
            if created_at > cutoff_dt:
                continue  # too new to count as "gone quiet" yet
        out.append(c)
    return out


def _find_stalled_deals(rule: dict, cutoff: str) -> list:
    """open deals stuck in the same stage for >= trigger_days. Whitelisting the
    in-progress stages (rather than excluding won/lost) means a future stage
    that isn't really "in progress" won't accidentally count as stalled."""
    open_keys = _stage_keys(rule["owner_id"], "open")
    if not open_keys:
        return []
    resp = (
        supabase.table("deals")
        .select("*")
        .eq("owner_id", rule["owner_id"])
        .in_("stage", open_keys)
        .lt("updated_at", cutoff)
        .limit(MAX_TARGETS_PER_RULE)
        .execute()
    )
    return _not_deleted(resp.data)


def _find_won_deals(rule: dict) -> list:
    """deals won since the rule was created -- de-duped against automation_runs, not a time window. Deals won before there was a rule
    (or imported already won, with no close date) are left alone: switching a rule on must not act on the whole history at once."""
    won_keys = _stage_keys(rule["owner_id"], "won")
    if not won_keys:
        return []
    query = (
        supabase.table("deals")
        .select("*")
        .eq("owner_id", rule["owner_id"])
        .in_("stage", won_keys)
    )
    if _counts_from(rule):
        query = query.gte("closed_at", _counts_from(rule))
    resp = query.order("closed_at", desc=True).limit(MAX_TARGETS_PER_RULE).execute()
    return [{**d, "is_won": True} for d in _not_deleted(resp.data)]


def _counts_from(rule: dict) -> Optional[str]:
    """Since when things count for a rule: set by the database when it is switched on again or its "when" changes
    (2026-11-28_k_automations.sql), otherwise when it was made."""
    return rule.get("counts_from") or rule.get("created_at")


def _when(text) -> datetime:
    """A database time as a datetime, whatever number of decimals it was written with."""
    text = str(text or "").replace("Z", "+00:00")
    return datetime.fromisoformat(re.sub(r"\.(\d+)", lambda m: "." + m.group(1)[:6].ljust(6, "0"), text, count=1))


def _find_deals_in_stage(rule: dict, stage: str, since: str, older_than: str) -> list:
    """Deals that moved into `stage` after the rule counts (or were added straight into it), and have been there long enough. The move is
    read from the record history: a deal that was only edited while already sitting in the stage does not count."""
    moves = (supabase.table("record_history").select("record_id, created_at").eq("org_id", rule["owner_id"]).eq("table_name", "deals")
             .eq("changes->stage->>to", stage).gte("created_at", since).order("created_at", desc=True)
             .limit(MAX_TARGETS_PER_RULE).execute().data or [])
    reached: dict = {}
    for move in moves:
        reached.setdefault(move["record_id"], move["created_at"])          # newest first

    def in_stage():
        return supabase.table("deals").select("*").eq("owner_id", rule["owner_id"]).eq("stage", stage)

    found = {d["id"]: d for d in (in_stage().gte("created_at", since).order("created_at", desc=True)
                                  .limit(MAX_TARGETS_PER_RULE).execute().data or [])}
    rest = [i for i in reached if i not in found]
    for start in range(0, len(rest), 100):                                 # a web address holds only so many ids
        for d in in_stage().in_("id", rest[start:start + 100]).execute().data or []:
            found[d["id"]] = d
    limit = _when(older_than)
    return [d for d in _not_deleted(list(found.values())) if _when(reached.get(d["id"]) or d.get("created_at")) < limit]


def _find_new_since_rule(rule: dict, trigger: str) -> list:
    """The records of the four newer triggers: things that happened after the rule was made, `trigger_days` old (0 = at once)."""
    older_than = (datetime.now(timezone.utc) - timedelta(days=max(0, rule.get("trigger_days") or 0))).isoformat()
    since = _counts_from(rule)
    if not since:
        return []                          # without knowing when the rule was made, nothing counts as new
    if trigger == "deal_in_stage":
        stage = rule.get("trigger_value")
        return _find_deals_in_stage(rule, stage, since, older_than) if stage else []
    table, moment = {"contact_created": ("contacts", "created_at"), "deal_created": ("deals", "created_at"),
                     "task_overdue": ("tasks", "due_at")}[trigger]
    query = supabase.table(table).select("*").eq("owner_id", rule["owner_id"]).gte(moment, since).lt(moment, older_than)
    if trigger == "task_overdue":
        query = query.is_("done_at", "null")
    return _not_deleted(query.order(moment, desc=True).limit(MAX_TARGETS_PER_RULE).execute().data)


def _meets_conditions(rule: dict, target_type: str, target: dict) -> bool:
    wanted = rule.get("conditions") or {}
    if wanted.get("min_value") not in (None, "") and target_type == "deal":
        try:
            if float(target.get("value") or 0) < float(wanted["min_value"]):
                return False
        except (TypeError, ValueError):
            return False
    if wanted.get("status") and target_type == "contact" and target.get("status") != wanted["status"]:
        return False
    if wanted.get("tag") and target_type in ("contact", "deal"):
        if str(wanted["tag"]).lower() not in [str(t).lower() for t in (target.get("tags") or [])]:
            return False
    return True


def _is_active_member(org_id: str, user_id: str) -> bool:
    rows = supabase.table("org_members").select("user_id, status").eq("org_id", org_id).eq("user_id", user_id).execute().data or []
    return any(r.get("status") == "active" for r in rows)


def _change_record(rule: dict, target_type: str, target: dict, label: str) -> Optional[str]:
    """assign, set_status and add_tag: one update of the record. None when it does not apply. When the record is already that way, a
    once-per-record rule still notes it, so that undoing it by hand later is not overruled."""
    once = rule["trigger_type"] in NEW_TRIGGERS or rule["trigger_type"] == "contact_score"
    action, value = rule["action_type"], (rule.get("action_value") or "").strip()
    if not value:
        return None
    contact_id = target["id"] if target_type == "contact" else target.get("contact_id")
    if action == "set_status":
        if value not in CONTACT_STATUSES or not contact_id:
            return None
        supabase.table("contacts").update({"status": value}).eq("id", contact_id).eq("owner_id", target["owner_id"]).execute()
        return f"Set the status for {label} to {value}"
    table = {"contact": "contacts", "deal": "deals", "task": "tasks"}[target_type]
    if action == "assign":
        if not _is_active_member(target["owner_id"], value):
            return None
        if target.get("assignee_id") == value:
            return f"{label} was already assigned" if once else None
        supabase.table(table).update({"assignee_id": value}).eq("id", target["id"]).eq("owner_id", target["owner_id"]).execute()
        return f"Assigned {label}"
    tags = list(target.get("tags") or [])
    if target_type == "task" or "tags" not in target:
        return None
    if value.lower() in [str(t).lower() for t in tags]:
        return f'{label} already had the tag "{value[:40]}"' if once else None
    if len(tags) >= 20:
        return None
    supabase.table(table).update({"tags": tags + [value[:40]]}).eq("id", target["id"]).eq("owner_id", target["owner_id"]).execute()
    return f'Added the tag "{value[:40]}" to {label}'


# What a webhook is told about a record: the fields a person sees in the CRM, nothing internal.
WEBHOOK_FIELDS = {
    "contact": ("id", "name", "email", "phone", "status", "job_title", "company_id", "assignee_id", "tags", "custom_fields", "created_at"),
    "deal": ("id", "title", "value", "currency", "amount", "stage", "expected_close", "contact_id", "company_id", "assignee_id", "tags", "custom_fields", "created_at", "closed_at"),
    "task": ("id", "title", "notes", "due_at", "done_at", "contact_id", "deal_id", "assignee_id"),
}


def _webhook_view(kind: str, row: dict) -> dict:
    return {k: row[k] for k in WEBHOOK_FIELDS[kind] if k in row}


def _webhook_contact(owner_id: str, contact_id: str) -> Optional[dict]:
    try:
        rows = supabase.table("contacts").select("*").eq("owner_id", owner_id).eq("id", contact_id).limit(1).execute().data or []
    except Exception:
        logger.info("the contact of a webhook could not be read")
        return None
    rows = _not_deleted(rows)
    return _webhook_view("contact", rows[0]) if rows else None


# ── Executing actions ────────────────────────────────────────────────
def _render_message(template: Optional[str], target_type: str, target: dict) -> str:
    if template:
        return template
    if target_type == "contact":
        return f"Automated follow-up: {target.get('name', 'this contact')} has gone quiet."
    title = target.get("title", "this deal")
    if target.get("is_won"):
        return f"Deal won: {title}."
    return f"Deal stalled: {title} hasn't moved stage in a while."


def _execute_action(rule: dict, target_type: str, target: dict) -> Optional[str]:
    """Performs the rule's action for one matched target. Each branch catches
    its own errors and returns None on failure rather than raising -- one bad
    row (e.g. a stale foreign key) shouldn't abort the rest of the batch."""
    owner_id = target["owner_id"]
    contact_id = target["id"] if target_type == "contact" else target.get("contact_id")
    deal_id = target["id"] if target_type == "deal" else target.get("deal_id")
    task_id = target["id"] if target_type == "task" else None
    label = target.get("name") or target.get("title") or "this record"
    message = _render_message(rule.get("action_message"), target_type, target)
    action_taken = None

    if rule["action_type"] == "log_note":
        if not contact_id:
            return None  # a deal with no linked contact has nothing to attach a note to
        try:
            supabase.table("interactions").insert({
                "owner_id": owner_id, "contact_id": contact_id, "type": "note", "content": message,
            }).execute()
            supabase.table("contacts").update({
                "last_interaction_at": _utcnow_iso(),
            }).eq("id", contact_id).eq("owner_id", owner_id).execute()
        except Exception:
            logger.exception("log_note failed for automation %s / contact %s", rule["id"], contact_id)
            return None
        action_taken = f'Logged a note on {label}: "{message}"'

    elif rule["action_type"] == "create_reminder":
        if target_type == "task":
            return None  # a task about an overdue task would itself fall overdue, and so on without end
        try:
            supabase.table("tasks").insert({
                "owner_id": owner_id, "assignee_id": target.get("assignee_id") or owner_id,
                "contact_id": contact_id, "deal_id": deal_id, "title": message[:200],
                "notes": f'{label}. Added by the automation "{rule.get("name") or "unnamed"}".', "due_at": _utcnow_iso(),
            }).execute()
        except Exception:
            logger.exception("create_reminder failed for automation %s / target %s", rule["id"], target.get("id"))
            return None
        action_taken = f"Added a task for {label}"

    elif rule["action_type"] == "webhook":
        url = (rule.get("action_webhook_url") or "").strip()
        if not _is_safe_webhook_url(url):
            logger.warning("Skipped webhook for automation %s: URL failed safety check (%r)", rule["id"], url)
            return None
        try:
            payload = {
                "automation": rule["name"], "trigger_type": rule["trigger_type"],
                "target_type": target_type, "subject": label,
                "contact_id": contact_id, "deal_id": deal_id, "task_id": task_id, "fired_at": _utcnow_iso(),
                "record": _webhook_view(target_type, target),
            }
            if target_type != "contact" and contact_id:
                payload["contact"] = _webhook_contact(owner_id, contact_id)
            r = requests.post(url, json=payload, timeout=WEBHOOK_TIMEOUT_SECONDS)
            action_taken = f"Called webhook for {label} -> {r.status_code}"
        except requests.RequestException:
            logger.exception("webhook call failed for automation %s -> %s", rule["id"], url)
            return None

    elif rule["action_type"] in ("assign", "set_status", "add_tag"):
        try:
            action_taken = _change_record(rule, target_type, target, label)
        except Exception:
            logger.exception("%s failed for automation %s / target %s", rule["action_type"], rule["id"], target.get("id"))
            return None
        if not action_taken:
            return None

    elif rule["action_type"] == "notify":
        link = {"contact": f"/crm/contacts?open={contact_id}", "deal": f"/crm/pipeline?open={deal_id}", "task": f"/crm/tasks?open={task_id}"}[target_type]
        try:
            supabase.table("notifications").insert({
                "owner_id": target.get("assignee_id") or owner_id, "type": "info", "display_mode": "inbox",
                "title": (rule.get("name") or "Automation")[:200], "body": f"{label}: {message}"[:300], "action_label": "Open", "action_url": link,
            }).execute()
        except Exception:
            logger.exception("notify failed for automation %s / target %s", rule["id"], target.get("id"))
            return None
        action_taken = f"Notified about {label}"

    else:
        return None

    try:
        supabase.table("automation_runs").insert({
            "owner_id": owner_id, "automation_id": rule["id"],
            "contact_id": contact_id, "deal_id": deal_id, "action_taken": action_taken,
            **({"task_id": task_id} if task_id else {}),
        }).execute()
    except Exception:
        logger.exception("Failed to log automation_run for automation %s", rule["id"])
    return action_taken


# ── Per-rule evaluation ──────────────────────────────────────────────
def _every(build, most: int) -> list:
    """Every row of a query, a thousand at a time (the database answers no more than that at once)."""
    rows: list = []
    while len(rows) < most:
        page = build().order("id").range(len(rows), len(rows) + 999).execute().data or []
        rows.extend(page)
        if len(page) < 1000:
            break
    return rows[:most]


def _process_score(rule: dict, dry_run: bool) -> list:
    try:
        wanted = float(str(rule.get("trigger_value")).strip())
    except ValueError:
        return []
    owner = rule["owner_id"]
    rules = supabase.table("lead_score_rules").select("field, op, value, points").eq("owner_id", owner).execute().data or []
    if not rules:
        return []
    contacts = _not_deleted(_every(lambda: supabase.table("contacts").select("*, companies(name)").eq("owner_id", owner), MAX_SCORED))
    there = [c for c in contacts if score_contact(c, rules) >= wanted]
    done = {r.get("contact_id") for r in _every(lambda: supabase.table("automation_runs").select("id, contact_id").eq("automation_id", rule["id"]), 200_000)}

    if not rule.get("baseline_at"):
        # the first run: those already at the score are noted, not acted on
        if not dry_run:
            rows = [{"owner_id": owner, "automation_id": rule["id"], "contact_id": c["id"], "action_taken": "Already at the score when the rule started"}
                    for c in there if c["id"] not in done]
            for start in range(0, len(rows), 500):
                supabase.table("automation_runs").insert(rows[start:start + 500]).execute()
            supabase.table("automations").update({"baseline_at": _utcnow_iso()}).eq("id", rule["id"]).execute()
        return []

    fired = []
    for contact in [c for c in there if c["id"] not in done and _meets_conditions(rule, "contact", c)][:MAX_TARGETS_PER_RULE]:
        if dry_run:
            fired.append({"contact_id": contact["id"], "name": contact.get("name")})
            continue
        result = _execute_action(rule, "contact", contact)
        if result:
            fired.append({"contact_id": contact["id"], "action": result})
    return fired


def _process_rule(rule: dict, dry_run: bool = False) -> list:
    if rule["trigger_type"] == "contact_score":
        return _process_score(rule, dry_run)
    if rule["trigger_type"] in NEW_TRIGGERS:
        return _process_new_trigger(rule, dry_run)
    trigger_days = rule.get("trigger_days") or DEFAULT_TRIGGER_DAYS
    cutoff = _cutoff_iso(trigger_days)
    fired = []

    if rule["trigger_type"] == "contact_no_reply":
        for contact in [c for c in _find_quiet_contacts(rule, cutoff) if _meets_conditions(rule, "contact", c)]:
            if _already_ran_recently(rule["id"], contact["id"], None, cutoff):
                continue
            if dry_run:
                fired.append({"contact_id": contact["id"], "name": contact.get("name")})
            else:
                result = _execute_action(rule, "contact", contact)
                if result:
                    fired.append({"contact_id": contact["id"], "action": result})

    elif rule["trigger_type"] == "deal_stalled":
        for deal in [d for d in _find_stalled_deals(rule, cutoff) if _meets_conditions(rule, "deal", d)]:
            if _already_ran_recently(rule["id"], None, deal["id"], cutoff):
                continue
            if dry_run:
                fired.append({"deal_id": deal["id"], "title": deal.get("title")})
            else:
                result = _execute_action(rule, "deal", deal)
                if result:
                    fired.append({"deal_id": deal["id"], "action": result})

    elif rule["trigger_type"] == "deal_won":
        for deal in [d for d in _find_won_deals(rule) if _meets_conditions(rule, "deal", d)]:
            if _already_ran_recently(rule["id"], None, deal["id"], None):
                continue
            if dry_run:
                fired.append({"deal_id": deal["id"], "title": deal.get("title")})
            else:
                result = _execute_action(rule, "deal", deal)
                if result:
                    fired.append({"deal_id": deal["id"], "action": result})

    return fired


def _process_new_trigger(rule: dict, dry_run: bool) -> list:
    trigger = rule["trigger_type"]
    target_type = {"contact_created": "contact", "task_overdue": "task"}.get(trigger, "deal")
    fired = []
    for target in _find_new_since_rule(rule, trigger):
        if not _meets_conditions(rule, target_type, target):
            continue
        ids = {"contact_id": target["id"] if target_type == "contact" else None, "deal_id": target["id"] if target_type == "deal" else None,
               "task_id": target["id"] if target_type == "task" else None}
        if _already_ran_recently(rule["id"], ids["contact_id"], ids["deal_id"], None, ids["task_id"]):
            continue
        if dry_run:
            fired.append({f"{target_type}_id": target["id"], "name": target.get("name") or target.get("title")})
            continue
        result = _execute_action(rule, target_type, target)
        if result:
            fired.append({f"{target_type}_id": target["id"], "action": result})
    return fired


# ── Endpoints ─────────────────────────────────────────────────────────
@router.get("/status")
def status():
    return {"tool": "crm-automation-engine", "status": "operational" if supabase else "not_configured"}


@router.post("/run")
def run_automations(
    dry_run: bool = False,
    x_automation_secret: Optional[str] = Header(default=None, alias="X-Automation-Secret"),
):
    """
    Evaluate every active rule across every user and fire the ones whose
    conditions are met. Call this on a schedule -- see the setup notes in
    crm.html for how to wire up a cron trigger.

    ?dry_run=true runs the same matching logic without writing anything
    (no notes, reminders, webhooks, or run-log entries), so a rule can be
    sanity-checked before it's trusted to run for real.
    """
    _verify_secret(x_automation_secret)
    _require_supabase()

    # A rule is on unless its switch (`enabled`) was turned off: the same reading the CRM screen uses.
    resp = supabase.table("automations").select("*").execute()
    rules = [r for r in (resp.data or []) if r.get("enabled") is not False]

    summary = {
        "rules_checked": len(rules), "rules_fired": 0, "actions_taken": 0,
        "dry_run": dry_run, "details": [], "errors": [],
    }

    for rule in rules:
        try:
            fired = _process_rule(rule, dry_run=dry_run)
            if fired:
                summary["rules_fired"] += 1
                summary["actions_taken"] += len(fired)
                summary["details"].append({"automation_id": rule["id"], "name": rule["name"], "matches": fired})
            if not dry_run:
                supabase.table("automations").update({"last_run_at": _utcnow_iso()}).eq("id", rule["id"]).execute()
        except Exception as exc:
            logger.exception("Automation rule %s failed", rule.get("id"))
            summary["errors"].append({"automation_id": rule.get("id"), "name": rule.get("name"), "error": str(exc)})

    if not dry_run:
        summary["task_reminders"] = _database_job("task_reminders_run")
        summary["emptied_from_bin"] = _database_job("crm_trash_purge_old")
        summary["booking_emails"] = booking_mail_router.flush_due()          # reminders, and anything the booking page missed
        summary["task_summaries"] = task_digest.run()                        # the daily email, to those who switched it on
        summary["weekly_reports"] = _contained(weekly_email.run)              # Monday's results, likewise
        summary["competitor_watch"] = _contained(competitor_watch.watch)     # competitors' public pages, for those who switched it on
        summary["competitor_digest"] = _contained(competitor_watch.digest)   # the weekly competitor email, likewise
        summary["chat_alerts"] = _contained(chat_alerts.send_updates)          # new updates to Slack or Teams, likewise
        summary["company_signals"] = _contained(signal_watch.watch)           # watched companies' public pages, likewise
        summary["cloud_sync"] = _contained(cloud_sync.tick)                  # connected mail and calendars (nothing while closed)

    return summary


def _contained(job):
    """A job that must never stop the automation run."""
    try:
        return job()
    except Exception:
        logger.exception("%s did not run", getattr(job, "__name__", "a job"))
        return 0


def _database_job(name: str) -> int:
    """An hourly job the database does itself, for everyone: due task reminders (2026-11-28_c_task_reminders.sql) and clearing old items
    from the recycle bin (2026-11-28_e_trash.sql). 0 when that database part is not installed or the call fails: these must never stop
    the automation run."""
    try:
        return int(supabase.rpc(name, {}).execute().data or 0)
    except Exception as exc:
        logger.info("%s did not run: %s", name, exc)
        return 0


@router.post("/{automation_id}/run-now")
def run_single_automation(
    automation_id: str,
    dry_run: bool = False,
    x_automation_secret: Optional[str] = Header(default=None, alias="X-Automation-Secret"),
):
    """Manually trigger one rule immediately -- for testing a rule (active or
    not) right after creating it, without waiting for the next cron tick."""
    _verify_secret(x_automation_secret)
    _require_supabase()

    resp = supabase.table("automations").select("*").eq("id", automation_id).maybe_single().execute()
    rule = resp.data
    if not rule:
        raise HTTPException(status_code=404, detail="Automation not found.")
    if rule["trigger_type"] not in VALID_TRIGGER_TYPES or rule["action_type"] not in VALID_ACTION_TYPES:
        raise HTTPException(status_code=400, detail="Rule has an unrecognized trigger_type or action_type.")

    fired = _process_rule(rule, dry_run=dry_run)
    if not dry_run:
        supabase.table("automations").update({"last_run_at": _utcnow_iso()}).eq("id", rule["id"]).execute()

    return {"automation_id": automation_id, "name": rule["name"], "matches": fired, "dry_run": dry_run}
