"""
router.py — WhatsApp automation: broadcasts, drip sequences, trigger-based
auto-reply, all three sharing the same account/warmup/suppression
foundation as the email module.

PHASE 1 ADDITION (CRM linkage): every send/receive path now also calls
_log_interaction(), which writes into the shared `interactions` table
IF AND ONLY IF the whatsapp_contacts row for that phone/account has a
crm_contact_id (set by the sync_whatsapp_contact_from_crm trigger on the
contacts table — see phase1_crm_linkage_migration.sql). No crm_contact_id
means the number isn't a known CRM contact, so nothing is logged — this
keeps cold-broadcast noise out of the CRM timeline.

Broadcast creation and sequence/step/trigger CRUD are plain Supabase
inserts from the frontend (RLS-protected, no credentials involved) — only
things that touch the Meta access token or actually send a message go
through this router. Same division of labor as the email module.

SEND RULE, enforced by which function you call, not by convention: any
business-initiated send (a broadcast, a sequence step) uses send_template()
— Meta requires a pre-approved template for anything outside the 24h
customer-service window, which a cold broadcast always is. Only a
trigger-based auto-reply or a manual agent reply from the CRM — both fire
in response to (or during) an inbound conversation window — use send_text().

Endpoints:
  POST /accounts                    — create, access_token encrypted server-side
  POST /broadcasts/{id}/send        — one batch right now
  POST /crm/dispatch                — sends the WhatsApp messages the CRM pipeline queued (button / automatic mode)
  POST /sequences/{id}/enroll       — add contacts to a running sequence
  POST /reply                       — manual free-text reply from the CRM ContactPanel
  POST /send-now                    — one message delivered immediately to any number (free text inside the 24h window, or an approved template)
  GET  /files/{event_id}            — a short-lived link to a photo, voice note or document somebody sent
  POST /suggest                     — a suggested answer and next step for one chat (never sent from here)
  POST /tick                        — cron-only, advances broadcasts + due sequence steps
  GET  /webhook                     — Meta's one-time verification handshake
  POST /webhook                     — inbound messages: opt-out keywords, trigger matching, status updates
"""
import json
import os
import re
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import httpx
from fastapi import APIRouter, BackgroundTasks, HTTPException, Depends, Body, Request, Header
from fastapi.responses import PlainTextResponse

from raptor.utility.raptor_auth import get_current_user, supabase, pro_required, _billing_user_id
from raptor.utility.paging import all_rows
from . import key_vault
from . import flow_engine
from . import inbox
from . import template_media
from .providers import get_provider, list_templates
from .warmup import todays_allowed_volume
from .security import signature_matches, META_APP_SECRET, META_WEBHOOK_VERIFY_TOKEN

router = APIRouter()

BATCH_SIZE = 5
LOCK_STALE_MINUTES = 2
AUTOMATION_CRON_SECRET = os.environ.get('AUTOMATION_CRON_SECRET')
OPT_OUT_KEYWORDS = {'stop', 'unsubscribe', 'opt out', 'optout'}


@router.get("/status")
def status():
    return {"tool": "whatsapp-automation", "status": "operational"}


@router.post("/accounts", dependencies=[Depends(pro_required)])
def create_account(payload: dict = Body(...), user_id: str = Depends(get_current_user)):
    required = ['label', 'phone_number_id', 'waba_id', 'access_token']
    missing = [f for f in required if not str(payload.get(f, '')).strip()]
    if missing:
        raise HTTPException(status_code=400, detail=f"Missing required field(s): {', '.join(missing)}")

    row = {
        'owner_id': user_id,
        'label': payload['label'].strip(),
        'phone_number_id': payload['phone_number_id'].strip(),
        'waba_id': payload['waba_id'].strip(),
        'encrypted_access_token': key_vault.encrypt_key(payload['access_token'].strip()),
        'catalog_id': (payload.get('catalog_id') or '').strip() or None,
    }
    taken = supabase.table('whatsapp_accounts').select('owner_id').eq('phone_number_id', row['phone_number_id']).execute().data or []
    if taken:
        where = "another Raptor account" if any(t.get('owner_id') != user_id for t in taken) else "this account"
        raise HTTPException(status_code=409, detail=f"That WhatsApp number is already connected to {where}.")
    _prove_number(row['phone_number_id'], payload['access_token'].strip())
    app_secret = str(payload.get('app_secret') or '').strip()
    if app_secret:
        row['encrypted_app_secret'] = key_vault.encrypt_key(app_secret)
    resp = supabase.table('whatsapp_accounts').insert(row).execute()
    if not resp.data:
        raise HTTPException(status_code=500, detail="Could not save this account.")
    account = resp.data[0]
    account.pop('encrypted_access_token', None)
    account.pop('encrypted_app_secret', None)
    return account


def _prove_number(phone_number_id: str, access_token: str) -> None:
    """Asks Meta for this number with this token, so nobody can connect (and receive the messages of) a number that is not theirs."""
    if not phone_number_id.isdigit():
        raise HTTPException(status_code=400, detail="The Phone Number ID is made of digits only. Copy it from your Meta app.")
    try:
        res = httpx.get(f"https://graph.facebook.com/v21.0/{phone_number_id}", params={'fields': 'id'},
                        headers={'Authorization': f'Bearer {access_token}'}, timeout=15)
    except httpx.HTTPError:
        raise HTTPException(status_code=502, detail="Could not reach Meta to check the number. Try again in a minute.")
    if res.status_code != 200 or str((res.json() or {}).get('id')) != phone_number_id:
        raise HTTPException(status_code=400, detail="Meta did not confirm that this access token can use that Phone Number ID. Check both.")


def _own_account(account_id: str, user_id: str) -> dict:
    found = supabase.table('whatsapp_accounts').select('*').eq('id', account_id).limit(1).execute().data
    if not found:
        raise HTTPException(status_code=404, detail="WhatsApp account not found.")
    if found[0]['owner_id'] != user_id:
        raise HTTPException(status_code=403, detail="You don't own this WhatsApp account.")
    return found[0]


@router.post("/accounts/{account_id}/app-secret", dependencies=[Depends(pro_required)])
def save_app_secret(account_id: str, payload: dict = Body(...), user_id: str = Depends(get_current_user)):
    """The App Secret of the Meta app the customer made for this number. Without it their replies and STOP messages cannot be checked."""
    _own_account(account_id, user_id)
    secret = str(payload.get('app_secret') or '').strip()
    if len(secret) < 16:
        raise HTTPException(status_code=400, detail="Paste the App Secret from your Meta app (App settings, Basic).")
    try:
        supabase.table('whatsapp_accounts').update({'encrypted_app_secret': key_vault.encrypt_key(secret)}).eq('id', account_id).execute()
    except Exception:
        raise HTTPException(status_code=503, detail="The database is not updated for this yet.")
    return {'saved': True}


@router.post("/accounts/{account_id}/access-token", dependencies=[Depends(pro_required)])
def save_access_token(account_id: str, payload: dict = Body(...), user_id: str = Depends(get_current_user)):
    """A new access token for a connected number whose old one stopped working. Its chats, broadcasts and sequences stay. Meta is asked first, so a token
    that cannot use this number never replaces one that can."""
    account = _own_account(account_id, user_id)
    token = str(payload.get('access_token') or '').strip()
    if len(token) < 20 or re.search(r'\s', token):
        raise HTTPException(status_code=400, detail="Paste the whole access token from Meta, without spaces.")
    _prove_number(account['phone_number_id'], token)
    supabase.table('whatsapp_accounts').update({'encrypted_access_token': key_vault.encrypt_key(token)}).eq('id', account_id).eq('owner_id', user_id).execute()
    return {'saved': True}


@router.get("/webhook-info", dependencies=[Depends(pro_required)])
def webhook_info():
    return {'path': '/webhook', 'verify_token': META_WEBHOOK_VERIFY_TOKEN or ''}


@router.get("/accounts/{account_id}/templates", dependencies=[Depends(pro_required)])
def approved_templates(account_id: str, user_id: str = Depends(get_current_user)):
    """The number's approved message templates, read from Meta, so that nobody has to type a name exactly. Only what the forms need."""
    account = _own_account(account_id, user_id)
    try:
        return {'templates': list_templates(account['waba_id'], key_vault.decrypt_key(account['encrypted_access_token']))}
    except Exception as err:
        raise HTTPException(status_code=502, detail=f"Meta did not give the list of templates: {_meta_error_text(err)}")


def _wa_phone(raw, country_code: str = '91') -> str | None:
    """A phone number as WhatsApp wants it (digits with the country code). The same rule as crm_wa_phone in the database."""
    text = str(raw or '').strip()
    digits = re.sub(r'\D', '', text)
    if not digits:
        return None
    cc = re.sub(r'\D', '', str(country_code or '')) or '91'
    if text.startswith('+'):
        pass
    elif digits.startswith('00'):
        digits = digits[2:]
    elif len(digits) == 10:
        digits = cc + digits
    elif digits.startswith('0') and len(digits) == 11:
        digits = cc + digits[1:]
    return digits if 8 <= len(digits) <= 15 else None


@router.post("/accounts/{account_id}/contacts", dependencies=[Depends(pro_required)])
def add_contacts(account_id: str, payload: dict = Body(...), user_id: str = Depends(get_current_user)):
    """Puts people into this number's WhatsApp list, which is what broadcasts and sequences send to. The web app reads them from the CRM with
    the person's own sign-in. Body: {"consent": true, "country_code": "91", "contacts": [{phone, first_name, last_name, tags, crm_contact_id}]}"""
    _own_account(account_id, user_id)
    if payload.get('consent') is not True:
        raise HTTPException(status_code=400, detail="Confirm that these people agreed to receive WhatsApp messages from you.")
    people = payload.get('contacts')
    if not isinstance(people, list) or len(people) > 5000:
        raise HTTPException(status_code=400, detail="Send between 1 and 5,000 contacts at a time.")
    people = [x for x in people if isinstance(x, dict)]
    # A link to a CRM contact is only kept when that contact belongs to the caller's own company.
    asked = [str(x['crm_contact_id']) for x in people if x.get('crm_contact_id')]
    mine = set()
    if asked:
        owners = {user_id, _billing_user_id(user_id)}
        for i in range(0, len(asked), 200):
            rows = supabase.table('contacts').select('id, owner_id').in_('id', asked[i:i + 200]).execute().data or []
            mine.update(r['id'] for r in rows if r.get('owner_id') in owners)
    # A database rule copies every CRM contact with a phone into this list without asking anybody, so being in the list is not consent.
    # Broadcasts and sequences only go to rows marked here, where the person confirming them said these people agreed.
    now_iso = datetime.now(timezone.utc).isoformat()
    existing: dict = {}
    for row in all_rows(lambda: supabase.table('whatsapp_contacts').select('id, phone, tags, consented_at').eq('account_id', account_id)):
        key = _wa_phone(row['phone'], payload.get('country_code'))
        if key:
            existing.setdefault(key, []).append(row)
    new, seen, confirmed, already, unusable = [], set(), 0, 0, 0
    for person in people:
        phone = _wa_phone(person.get('phone'), payload.get('country_code'))
        if not phone:
            unusable += 1
            continue
        if phone in seen:
            continue
        seen.add(phone)
        tags = [str(t).strip()[:40] for t in (person.get('tags') or []) if str(t).strip()][:20]
        rows = existing.get(phone)
        if rows:
            row = next((r for r in rows if r.get('consented_at')), None) or next((r for r in rows if r['phone'] == phone), rows[0])
            if row.get('consented_at') and set(tags) <= set(row.get('tags') or []):
                already += 1
                continue
            values = {'consented_at': row.get('consented_at') or now_iso, 'tags': sorted(set(row.get('tags') or []) | set(tags))[:20]}
            if not any(r['phone'] == phone for r in rows):
                values['phone'] = phone          # stored the way WhatsApp reports it, so a STOP from this number matches
            supabase.table('whatsapp_contacts').update(values).eq('id', row['id']).execute()
            confirmed += 1
            continue
        link = str(person.get('crm_contact_id') or '')
        new.append({'account_id': account_id, 'phone': phone,
                    'first_name': str(person.get('first_name') or '').strip()[:200] or None,
                    'last_name': str(person.get('last_name') or '').strip()[:200] or None,
                    'tags': tags, 'crm_contact_id': link if link in mine else None, 'consented_at': now_iso})
    for i in range(0, len(new), 500):
        supabase.table('whatsapp_contacts').insert(new[i:i + 500]).execute()
    return {'added': len(new), 'confirmed': confirmed, 'already_there': already, 'without_usable_phone': unusable, 'total': len(set(existing) | seen)}


def _within_business_hours(account: dict) -> bool:
    now_hour = datetime.now(timezone.utc).hour
    return account['business_hours_start'] <= now_hour <= account['business_hours_end']


def _already_sent_today(account_id: str) -> int:
    today_start = datetime.now(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0).isoformat()
    result = (
        supabase.table('whatsapp_events')
        .select('id', count='exact')
        .eq('account_id', account_id)
        .eq('event_type', 'sent')
        .gte('created_at', today_start)
        .execute()
    )
    return result.count or 0


def _decrypted_provider(account: dict):
    token = key_vault.decrypt_key(account['encrypted_access_token'])
    return get_provider({'phone_number_id': account['phone_number_id'], 'access_token': token})


def _try_acquire_lock(table: str, row_id: str) -> bool:
    stale_cutoff = (datetime.now(timezone.utc) - timedelta(minutes=LOCK_STALE_MINUTES)).isoformat()
    now_iso = datetime.now(timezone.utc).isoformat()
    resp = supabase.table(table).update({'locked_at': now_iso}).eq('id', row_id).or_(f'locked_at.is.null,locked_at.lt.{stale_cutoff}').execute()
    return bool(resp.data)


def _release_lock(table: str, row_id: str) -> None:
    supabase.table(table).update({'locked_at': None}).eq('id', row_id).execute()


# ---------------------------------------------------------------------------
# CRM linkage helpers (Phase 1)
# ---------------------------------------------------------------------------

def _crm_contact_id_for(account_id: str, phone: str) -> str | None:
    """Looks up whether this account+phone pair is linked to a CRM contact.
    Returns None for numbers that aren't (e.g. a cold broadcast target with
    no matching CRM record) — callers use this to decide whether to log."""
    try:                                     # by the number itself, however it was typed into the CRM (2026-12-31_b_whatsapp_daily.sql)
        found = supabase.rpc('wa_contact_for', {'p_account': account_id, 'p_phone': phone}).execute().data
        if found:
            return found
    except Exception as err:
        if not inbox.not_installed(err):
            print(f"Contact lookup failed: {type(err).__name__}")
    row = (
        supabase.table('whatsapp_contacts')
        .select('crm_contact_id')
        .eq('account_id', account_id)
        .eq('phone', phone)
        .limit(1)
        .execute()
        .data
    )
    return row[0]['crm_contact_id'] if row and row[0].get('crm_contact_id') else None


def _touch_conversation(account_id: str, phone: str, direction: str, preview: str,
                         crm_contact_id: str | None = None, agent_id: str | None = None) -> str:
    """Upserts the whatsapp_conversations thread for this account+phone and
    returns its id, so the caller can stamp it onto the whatsapp_events row.

    Status rules (Phase 2, no AI flow engine yet — that's Phase 4):
      inbound  -> bumps unread_count; 'resolved' or new conversation reopens
                  to 'waiting' (needs a human to look at it)
      outbound with agent_id -> a human just replied: status 'human', and
                  claims the conversation if nobody has yet
      outbound without agent_id -> an automated send (trigger/broadcast/
                  sequence). If it was 'waiting', this means a trigger just
                  auto-handled it, so it flips back to 'bot'.
    """
    now_iso = datetime.now(timezone.utc).isoformat()
    preview = (preview or '')[:180]
    existing = (
        supabase.table('whatsapp_conversations')
        .select('*')
        .eq('account_id', account_id)
        .eq('contact_phone', phone)
        .limit(1)
        .execute()
        .data
    )

    if existing:
        conv = existing[0]
        updates: dict = {'last_message_at': now_iso, 'last_message_preview': preview}
        if crm_contact_id and not conv.get('crm_contact_id'):
            updates['crm_contact_id'] = crm_contact_id

        if direction == 'inbound':
            updates['unread_count'] = (conv.get('unread_count') or 0) + 1
            if conv['status'] in ('resolved', 'bot'):
                updates['status'] = 'waiting'
        else:
            updates['unread_count'] = 0
            if agent_id:
                updates['status'] = 'human'
                if not conv.get('assigned_agent_id'):
                    updates['assigned_agent_id'] = agent_id
            elif conv['status'] == 'waiting':
                updates['status'] = 'bot'

        supabase.table('whatsapp_conversations').update(updates).eq('id', conv['id']).execute()
        return conv['id']

    row = {
        'account_id': account_id,
        'contact_phone': phone,
        'crm_contact_id': crm_contact_id,
        'last_message_at': now_iso,
        'last_message_preview': preview,
        'unread_count': 1 if direction == 'inbound' else 0,
        'status': 'waiting' if direction == 'inbound' else ('human' if agent_id else 'bot'),
        'assigned_agent_id': agent_id,
    }
    resp = supabase.table('whatsapp_conversations').insert(row).execute()
    return resp.data[0]['id']


def _log_interaction(crm_contact_id: str | None, direction: str, content: str) -> None:
    """Writes a WhatsApp message into the shared `interactions` table so it
    shows up on the CRM contact timeline, and bumps last_interaction_at.
    No-op if crm_contact_id is None (not a known CRM contact)."""
    if not crm_contact_id:
        return
    try:
        supabase.table('interactions').insert({
            'contact_id': crm_contact_id,
            'type': 'whatsapp',
            'direction': direction,
            'content': content or '[template message]',
        }).execute()
        supabase.table('contacts').update({
            'last_interaction_at': datetime.now(timezone.utc).isoformat()
        }).eq('id', crm_contact_id).execute()
    except Exception as err:
        # Never let CRM logging break a send/receive path.
        print(f"Failed to log CRM interaction for contact {crm_contact_id}: {err}")


def _template_extra(provider, account: dict, media, folder: str = None) -> dict:
    """What a template with a picture, video or document needs besides its words: {} for a template without one. Raises MediaProblem."""
    return {'header': template_media.header(supabase, provider, account, media, folder, _meta_error_text)} if media else {}


# ---------------------------------------------------------------------------
# Broadcasts
# ---------------------------------------------------------------------------

NO_WA_RECIPIENTS = ("Nobody in this broadcast's audience is confirmed as having agreed to your messages, so nothing was sent. Use the button "
                    "\"Add my CRM contacts\" to confirm them, or check the audience tag.")


def _ensure_broadcast_audience(broadcast: dict) -> bool:
    """The list of people a broadcast goes to, written the first time it is sent. False when there is nobody."""
    if supabase.table('whatsapp_broadcast_recipients').select('id').eq('broadcast_id', broadcast['id']).limit(1).execute().data:
        return True

    def query():
        q = supabase.table('whatsapp_contacts').select('id, consented_at').eq('account_id', broadcast['account_id'])
        return q.contains('tags', [broadcast['audience_tag']]) if broadcast.get('audience_tag') else q

    rows = [{'broadcast_id': broadcast['id'], 'contact_id': r['id'], 'status': 'pending'} for r in all_rows(query) if r.get('consented_at')]
    for i in range(0, len(rows), 500):
        supabase.table('whatsapp_broadcast_recipients').insert(rows[i:i + 500]).execute()
    return bool(rows)


def _send_broadcast_batch(broadcast_id: str, resume: bool = False) -> dict:
    if not _try_acquire_lock('whatsapp_broadcasts', broadcast_id):
        return {'skipped': 'locked_by_another_run'}
    try:
        broadcast = supabase.table('whatsapp_broadcasts').select('*, whatsapp_accounts(*)').eq('id', broadcast_id).single().execute().data
        if not broadcast:
            return {'skipped': 'not_found'}
        account = broadcast['whatsapp_accounts']

        if broadcast['status'] == 'done':
            return {'skipped': 'already_done'}
        if broadcast['status'] == 'paused' and not resume:
            return {'skipped': 'paused'}
        if not _within_local_hours(account, datetime.now(timezone.utc)):
            return {'skipped': 'outside_business_hours'}

        allowed_today = todays_allowed_volume(account)
        sent_today = _already_sent_today(account['id'])
        remaining = allowed_today - sent_today
        if remaining <= 0:
            return {'skipped': 'daily_cap_reached'}

        if not _ensure_broadcast_audience(broadcast):
            return {'skipped': 'no_recipients', 'detail': NO_WA_RECIPIENTS}

        suppressed = {r['phone'] for r in all_rows(lambda: supabase.table('whatsapp_suppressions').select('phone').eq('account_id', account['id']))}

        take = min(BATCH_SIZE, remaining)
        query = supabase.table('whatsapp_broadcast_recipients').select('*, whatsapp_contacts(*)').eq('broadcast_id', broadcast_id).eq('status', 'pending')
        recipients = query.limit(take).execute().data

        if not recipients:
            supabase.table('whatsapp_broadcasts').update({'status': 'done'}).eq('id', broadcast_id).execute()
            return {'skipped': 'no_pending_recipients', 'marked_done': True}

        provider = _decrypted_provider(account)
        try:                                      # before anybody is sent anything: without its file Meta would refuse every single message
            extra = _template_extra(provider, account, broadcast.get('header_media'))
        except template_media.MediaProblem as err:
            return {'skipped': 'media_problem', 'detail': str(err)}
        supabase.table('whatsapp_broadcasts').update({'status': 'sending'}).eq('id', broadcast_id).execute()

        sent, failed, skipped = 0, 0, 0
        for recipient in recipients:
            contact = recipient['whatsapp_contacts']
            # a row can be written straight into the database: never send to a contact that belongs to another account
            if contact.get('account_id', account['id']) != account['id']:
                supabase.table('whatsapp_broadcast_recipients').update({'status': 'skipped_suppressed'}).eq('id', recipient['id']).execute()
                skipped += 1
                continue
            if contact['phone'] in suppressed or _wa_phone(contact['phone']) in suppressed:
                supabase.table('whatsapp_broadcast_recipients').update({'status': 'skipped_suppressed'}).eq('id', recipient['id']).execute()
                skipped += 1
                continue
            try:
                params = [contact.get('first_name') or 'there'] if broadcast.get('template_params_use_name') else []
                message_id = provider.send_template(contact['phone'], broadcast['template_name'], broadcast.get('template_language', 'en_US'), params, **extra)
                supabase.table('whatsapp_broadcast_recipients').update({'status': 'sent', 'provider_message_id': message_id, 'sent_at': datetime.now(timezone.utc).isoformat()}).eq('id', recipient['id']).execute()
                preview = f"[Broadcast] {broadcast['template_name']}"
                conversation_id = _touch_conversation(account['id'], contact['phone'], 'outbound', preview, contact.get('crm_contact_id'))
                supabase.table('whatsapp_events').insert({'account_id': account['id'], 'contact_phone': contact['phone'], 'direction': 'outbound', 'event_type': 'sent', 'provider_message_id': message_id, 'conversation_id': conversation_id}).execute()
                _log_interaction(contact.get('crm_contact_id'), 'outbound', f"[Broadcast: {broadcast['name']}] template '{broadcast['template_name']}'")
                sent += 1
            except Exception as err:
                supabase.table('whatsapp_broadcast_recipients').update({'status': 'failed'}).eq('id', recipient['id']).execute()
                failed += 1
                print(f"Failed to send to {contact['phone']}: {err}")

        return {'sent': sent, 'failed': failed, 'skipped_suppressed': skipped}
    finally:
        _release_lock('whatsapp_broadcasts', broadcast_id)


@router.post("/broadcasts/{broadcast_id}/send", dependencies=[Depends(pro_required)])
def trigger_broadcast(broadcast_id: str, user_id: str = Depends(get_current_user)):
    broadcast = supabase.table('whatsapp_broadcasts').select('*, whatsapp_accounts(owner_id)').eq('id', broadcast_id).single().execute().data
    if not broadcast:
        raise HTTPException(status_code=404, detail="Broadcast not found.")
    if broadcast['whatsapp_accounts']['owner_id'] != user_id:
        raise HTTPException(status_code=403, detail="You don't own this broadcast's account.")
    out = _send_broadcast_batch(broadcast_id, resume=True)       # a person pressed Send: a paused one goes on
    if out.get('skipped') in ('no_recipients', 'media_problem'):
        raise HTTPException(status_code=400, detail=out['detail'])
    return out


# ---------------------------------------------------------------------------
# CRM pipeline: the WhatsApp button and automatic mode
# ---------------------------------------------------------------------------
# The database decides WHETHER a deal's contact gets a message (db/migrations/2026-10-14_crm_whatsapp.sql: modes, consent,
# skip rules) and queues it as a deal_whatsapp row with status 'pending'. Sending needs the encrypted access token, which only
# lives here, so this function does it: the web app calls POST /crm/dispatch whenever a message is waiting.
#
# Rules on top of the queue: the account's own business hours (in ITS timezone) and daily limit, opt-outs checked again
# right before sending, one claim per message so two open tabs can never send it twice, and a message whose outcome is
# unknown (the process died mid-send) is marked failed instead of being sent again.

CRM_BATCH_SIZE = 5
CRM_MAX_ATTEMPTS = 5
CRM_STALE_SENDING_MINUTES = 10


def _account_zone(account: dict) -> ZoneInfo:
    try:
        return ZoneInfo(account.get('timezone') or 'UTC')
    except (ZoneInfoNotFoundError, KeyError, ValueError):
        return ZoneInfo('UTC')


def _within_local_hours(account: dict, now: datetime) -> bool:
    """Business hours judged on the account's own clock. (The older broadcast code compares them with the UTC hour.)"""
    local_hour = now.astimezone(_account_zone(account)).hour
    return account['business_hours_start'] <= local_hour <= account['business_hours_end']


# The refusals people really meet, in words that say what to do. Anything else is shown as Meta wrote it.
_META_WORDS = {
    '190': "Meta no longer accepts the access token of this WhatsApp number. Open WhatsApp > Connection and paste a new permanent token.",
    '131047': "This person has not written to you in the last 24 hours, so WhatsApp allows only an approved template. Choose a template under What to send.",
    '131030': "This is still a test number at Meta: it can only write to phones on its list of allowed numbers. Add the phone there, or finish the set-up of your own number.",
    '131026': "WhatsApp could not deliver to this number. Check it: it may not be on WhatsApp.",
}


def _meta_error_text(err: Exception) -> str:
    """The reason Meta gave (for example "(#131030) Recipient phone number not in allowed list"), not just "Bad Request"."""
    response = getattr(err, 'response', None)
    if response is not None:
        try:
            detail = response.json().get('error', {})
            message = detail.get('message') or ''
            code = detail.get('code')
            if str(code) in _META_WORDS:
                return _META_WORDS[str(code)]
            if message:
                return (f"(#{code}) {message}" if code else message)[:300]
        except Exception:
            pass
        if response.status_code == 401:
            return _META_WORDS['190']
        return f"WhatsApp refused the message (HTTP {response.status_code})."
    return str(err)[:300] or err.__class__.__name__


def _is_temporary(err: Exception) -> bool:
    """A network problem, Meta being down or rate-limiting: worth trying again. A 4xx other than 429 is a real refusal."""
    response = getattr(err, 'response', None)
    if response is None:
        return isinstance(err, (httpx.TimeoutException, httpx.TransportError))
    return response.status_code == 429 or response.status_code >= 500


def _dispatch_crm_whatsapp(owner_id: str, provider_for=None, now: datetime = None) -> dict:
    provider_for = provider_for or _decrypted_provider
    now = now or datetime.now(timezone.utc)
    table = supabase.table
    result = {'sent': 0, 'failed': 0, 'waiting': 0, 'skipped': 0}

    # A message stuck in 'sending' means the process died mid-send. Whether it went out is unknown, so do not send it again.
    stale = (now - timedelta(minutes=CRM_STALE_SENDING_MINUTES)).isoformat()
    table('deal_whatsapp').update({
        'status': 'failed', 'updated_at': now.isoformat(),
        'error': 'The outcome is unknown (it may or may not have been sent). Check the WhatsApp inbox before retrying.',
    }).eq('owner_id', owner_id).eq('status', 'sending').lt('updated_at', stale).execute()

    rows = (table('deal_whatsapp').select('*').eq('owner_id', owner_id).eq('status', 'pending')
            .order('created_at').limit(CRM_BATCH_SIZE).execute().data) or []

    accounts: dict = {}
    sent_now: dict = {}
    for row in rows:
        def note(text: str, **extra):
            table('deal_whatsapp').update({'error': text, 'updated_at': now.isoformat(), **extra}).eq('deal_id', row['deal_id']).execute()

        account_id = row.get('account_id')
        if account_id not in accounts:
            found = table('whatsapp_accounts').select('*').eq('id', account_id).limit(1).execute().data if account_id else None
            accounts[account_id] = found[0] if found else None
        account = accounts[account_id]
        if not account:
            note('The WhatsApp number for this message is no longer connected.', status='failed')
            result['failed'] += 1
            continue

        blocked = table('whatsapp_suppressions').select('phone').eq('account_id', account['id']).eq('phone', row['to_phone']).limit(1).execute().data
        if blocked:
            note('This person opted out of WhatsApp messages.', status='skipped')
            result['skipped'] += 1
            continue

        if not _within_local_hours(account, now):
            note(f"Waiting for business hours ({account['business_hours_start']:02d}:00 to {account['business_hours_end']:02d}:00 {account.get('timezone') or 'UTC'})")
            result['waiting'] += 1
            continue

        remaining = todays_allowed_volume(account) - _already_sent_today(account['id']) - sent_now.get(account['id'], 0)
        if remaining <= 0:
            note("Today's WhatsApp sending limit is reached; it will go out tomorrow.")
            result['waiting'] += 1
            continue

        # One claim per message: only the caller whose update matches a still-'pending' row may send it.
        claimed = (table('deal_whatsapp').update({'status': 'sending', 'attempts': (row.get('attempts') or 0) + 1, 'error': None, 'updated_at': now.isoformat()})
                   .eq('deal_id', row['deal_id']).eq('status', 'pending').execute().data)
        if not claimed:
            continue

        try:
            provider = provider_for(account)
            message_id = provider.send_template(row['to_phone'], row['template_name'], row.get('template_language') or 'en_US', row.get('params') or [],
                                                **_template_extra(provider, account, row.get('header_media')))
        except Exception as err:
            if (err.again if isinstance(err, template_media.MediaProblem) else _is_temporary(err)) and (row.get('attempts') or 0) + 1 < CRM_MAX_ATTEMPTS:
                note('A temporary problem stopped this message; it will be tried again.', status='pending')
                result['waiting'] += 1
            else:
                note(_meta_error_text(err), status='failed')
                result['failed'] += 1
                print(f"CRM WhatsApp to {row['to_phone']} failed: {err}")
            continue

        table('deal_whatsapp').update({'status': 'sent', 'message_id': message_id, 'sent_at': now.isoformat(), 'error': None,
                                       'updated_at': now.isoformat()}).eq('deal_id', row['deal_id']).execute()
        sent_now[account['id']] = sent_now.get(account['id'], 0) + 1
        result['sent'] += 1
        try:
            preview = f"[CRM] {row['template_name']}"
            conversation_id = _touch_conversation(account['id'], row['to_phone'], 'outbound', preview, row.get('contact_id'))
            table('whatsapp_events').insert({'account_id': account['id'], 'contact_phone': row['to_phone'], 'direction': 'outbound',
                                             'event_type': 'sent', 'provider_message_id': message_id, 'conversation_id': conversation_id}).execute()
            _log_interaction(row.get('contact_id'), 'outbound', f"[WhatsApp from the pipeline] template '{row['template_name']}'")
        except Exception as err:
            print(f"WhatsApp was sent but logging it failed for {row['to_phone']}: {err}")  # the message is out; never undo that

    left = table('deal_whatsapp').select('deal_id', count='exact').eq('owner_id', owner_id).eq('status', 'pending').execute()
    result['pending_left'] = left.count or 0
    return result


@router.post("/crm/dispatch", dependencies=[Depends(pro_required)])
def crm_dispatch(user_id: str = Depends(get_current_user)):
    """Sends the caller's organization's queued CRM WhatsApp messages (a few at a time). Safe to call as often as you like."""
    return _dispatch_crm_whatsapp(_billing_user_id(user_id))


# ---------------------------------------------------------------------------
# Sequences
# ---------------------------------------------------------------------------

@router.post("/sequences/{sequence_id}/enroll", dependencies=[Depends(pro_required)])
def enroll_contacts(sequence_id: str, payload: dict = Body(...), user_id: str = Depends(get_current_user)):
    """Body: {"contact_ids": ["...", "..."]}"""
    sequence = supabase.table('whatsapp_sequences').select('*, whatsapp_accounts(owner_id)').eq('id', sequence_id).single().execute().data
    if not sequence:
        raise HTTPException(status_code=404, detail="Sequence not found.")
    if sequence['whatsapp_accounts']['owner_id'] != user_id:
        raise HTTPException(status_code=403, detail="You don't own this sequence's account.")

    wanted = [str(c) for c in (payload.get('contact_ids') or [])][:5000]
    listed = all_rows(lambda: supabase.table('whatsapp_contacts').select('id, consented_at').eq('account_id', sequence['account_id']))
    own = {r['id'] for r in listed if r.get('consented_at')}
    unconfirmed = {r['id'] for r in listed} - own
    already = {r['contact_id'] for r in all_rows(lambda: supabase.table('whatsapp_sequence_enrollments').select('id, contact_id').eq('sequence_id', sequence_id))}
    now_iso = datetime.now(timezone.utc).isoformat()
    rows = [{'sequence_id': sequence_id, 'contact_id': cid, 'current_step': 0, 'next_send_at': now_iso, 'status': 'active'}
            for cid in dict.fromkeys(wanted) if cid in own and cid not in already]         # somebody else's contact is never enrolled
    for i in range(0, len(rows), 500):
        supabase.table('whatsapp_sequence_enrollments').insert(rows[i:i + 500]).execute()
    return {'enrolled': len(rows), 'already_enrolled': len(already & set(wanted)), 'not_confirmed': len(unconfirmed & set(wanted))}


SEQUENCE_LOOK_AT = 200       # due rows looked at in one run, oldest first, so one customer's waiting rows do not hide the others
SEQUENCE_RETRY_HOURS = 6


def _advance_due_enrollments(now: datetime = None) -> dict:
    now = now or datetime.now(timezone.utc)
    due = (
        supabase.table('whatsapp_sequence_enrollments')
        .select('*, whatsapp_sequences(*, whatsapp_accounts(*)), whatsapp_contacts(*)')
        .eq('status', 'active')
        .lte('next_send_at', now.isoformat())
        .order('next_send_at')
        .limit(SEQUENCE_LOOK_AT)
        .execute()
        .data
    ) or []
    processed, sent, failed, suppressed_count, answered = 0, 0, 0, 0, 0
    sent_now: dict = {}

    def change(enrollment_id, values):
        supabase.table('whatsapp_sequence_enrollments').update(values).eq('id', enrollment_id).execute()

    for enrollment in due:
        sequence = enrollment['whatsapp_sequences']
        account = sequence['whatsapp_accounts']
        contact = enrollment['whatsapp_contacts']
        # a row can be written straight into the database: never send to a contact that belongs to another account
        if contact.get('account_id', account['id']) != account['id']:
            change(enrollment['id'], {'status': 'stopped'})
            continue
        if (sequence.get('status') or 'active') != 'active' or not _within_local_hours(account, now):
            continue
        mine = sent_now.get(account['id'], 0)
        if mine >= BATCH_SIZE or todays_allowed_volume(account) - _already_sent_today(account['id']) <= 0:
            continue
        processed += 1

        forms = list({contact['phone'], _wa_phone(contact['phone']) or contact['phone']})
        if supabase.table('whatsapp_suppressions').select('id').eq('account_id', account['id']).in_('phone', forms).limit(1).execute().data:
            change(enrollment['id'], {'status': 'stopped'})
            suppressed_count += 1
            continue

        # Somebody who answered is talking to a person now: the next ready-made message would only be rude.
        if supabase.table('whatsapp_events').select('id').eq('account_id', account['id']).eq('direction', 'inbound').in_('contact_phone', forms).gte('created_at', enrollment['created_at']).limit(1).execute().data:
            change(enrollment['id'], {'status': 'stopped'})
            answered += 1
            continue

        steps = supabase.table('whatsapp_sequence_steps').select('*').eq('sequence_id', sequence['id']).order('step_order').execute().data
        step_index = enrollment['current_step']
        if step_index >= len(steps):
            change(enrollment['id'], {'status': 'completed'})
            continue
        step = steps[step_index]

        # The step is taken BEFORE it is sent: if the program dies in between, this message is skipped rather than sent twice.
        following = step_index + 1
        claim = {'current_step': following}
        if following < len(steps):
            claim['next_send_at'] = (now + timedelta(hours=steps[following]['delay_hours'])).isoformat()
        else:
            claim['status'] = 'completed'
        taken = (supabase.table('whatsapp_sequence_enrollments').update(claim)
                 .eq('id', enrollment['id']).eq('current_step', step_index).eq('status', 'active').execute().data)
        if not taken:
            continue

        try:
            provider = _decrypted_provider(account)
            message_id = provider.send_template(contact['phone'], step['template_name'], step.get('template_language', 'en_US'),
                                                [contact.get('first_name') or 'there'] if step.get('uses_name') else [],
                                                **_template_extra(provider, account, step.get('header_media')))
        except Exception as err:
            failed += 1
            print(f"Sequence step failed for {contact['phone']}: {err}")
            response = getattr(err, 'response', None)
            refused = (response is not None and 400 <= response.status_code < 500 and response.status_code != 429) or (isinstance(err, template_media.MediaProblem) and not err.again)
            if refused:                 # Meta will not take this one, so trying again only hurts the number
                change(enrollment['id'], {'current_step': step_index, 'status': 'stopped'})
            else:
                change(enrollment['id'], {'current_step': step_index, 'status': 'active',
                                          'next_send_at': (now + timedelta(hours=SEQUENCE_RETRY_HOURS)).isoformat()})
            continue
        sent += 1
        sent_now[account['id']] = mine + 1
        try:
            conversation_id = _touch_conversation(account['id'], contact['phone'], 'outbound', f"[Sequence: {sequence['name']}] step {following}", contact.get('crm_contact_id'))
            supabase.table('whatsapp_events').insert({'account_id': account['id'], 'contact_phone': contact['phone'], 'direction': 'outbound', 'event_type': 'sent', 'provider_message_id': message_id, 'conversation_id': conversation_id}).execute()
            _log_interaction(contact.get('crm_contact_id'), 'outbound', f"[Sequence: {sequence['name']}, step {following}] template '{step['template_name']}'")
        except Exception as err:
            print(f"Sequence message was sent but logging it failed for {contact['phone']}: {err}")

    return {'processed': processed, 'sent': sent, 'failed': failed, 'suppressed': suppressed_count, 'answered': answered}


# ---------------------------------------------------------------------------
# Manual reply from the CRM ContactPanel (Phase 1)
# ---------------------------------------------------------------------------

def _account_for(account_id: str, phone: str, user_id: str) -> tuple:
    """(account, chat) when this person may write to this number from this account: the one who connected it, or anybody of the company who may
    see that chat (the same rule as the inbox)."""
    account = (supabase.table('whatsapp_accounts').select('*').eq('id', account_id).limit(1).execute().data or [None])[0]
    if not account:
        raise HTTPException(status_code=404, detail="WhatsApp account not found.")
    chat = (supabase.table('whatsapp_conversations').select('*').eq('account_id', account_id).eq('contact_phone', phone).limit(1).execute().data or [None])[0]
    if account['owner_id'] != user_id and not (chat and inbox.can_see(supabase, user_id, chat['id'])):
        raise HTTPException(status_code=403, detail="You can only answer chats that are yours or your contacts'.")
    return account, chat


def _window_closed(chat: dict | None) -> bool:
    """WhatsApp's own rule: free text only within 24 hours of their last message. Unknown counts as open (Meta decides)."""
    try:
        return bool(chat and chat.get('last_inbound_at')) and datetime.now(timezone.utc) - datetime.fromisoformat(str(chat['last_inbound_at']).replace('Z', '+00:00')) > timedelta(hours=24)
    except (ValueError, TypeError):
        return False


def _note_sender(message_id: str, account_id: str, user_id: str) -> None:
    """Who of the company wrote it. Separate and best effort: the message has gone out already."""
    try:
        supabase.table('whatsapp_events').update({'sent_by': user_id}).eq('account_id', account_id).eq('provider_message_id', message_id).eq('event_type', 'sent').execute()
    except Exception as err:
        if not inbox.not_installed(err):
            print(f"Could not note the sender: {type(err).__name__}")


def _chat_for(conversation_id: str, user_id: str) -> tuple:
    chat = (supabase.table('whatsapp_conversations').select('*').eq('id', conversation_id).limit(1).execute().data or [None])[0] if conversation_id else None
    account = (supabase.table('whatsapp_accounts').select('*').eq('id', chat['account_id']).limit(1).execute().data or [None])[0] if chat else None
    if not account or (account['owner_id'] != user_id and not inbox.can_see(supabase, user_id, chat['id'])):
        raise HTTPException(status_code=404, detail="That chat was not found.")
    return account, chat


@router.get("/files/{event_id}", dependencies=[Depends(pro_required)])
def message_file(event_id: str, user_id: str = Depends(get_current_user)):
    row = (supabase.table('whatsapp_events').select('id, conversation_id, media').eq('id', event_id).limit(1).execute().data or [None])[0]
    account, _chat = _chat_for(str((row or {}).get('conversation_id') or ''), user_id)
    try:
        media = inbox.keep_file(supabase, event_id, key_vault.decrypt_key(account['encrypted_access_token']))
    except inbox.FileProblem as err:
        raise HTTPException(status_code=404, detail=str(err))
    return inbox.file_link(supabase, media)


SUGGEST_LIMIT, SUGGEST_WINDOW = 40, 600
_suggest_times: dict = {}


@router.post("/suggest", dependencies=[Depends(pro_required)])
def suggest_answer(payload: dict = Body(...), user_id: str = Depends(get_current_user)):
    """Body: {"conversation_id"}. A draft for a person to read, change and send."""
    account, chat = _chat_for(str(payload.get('conversation_id') or ''), user_id)
    now = datetime.now(timezone.utc).timestamp()
    recent = [x for x in _suggest_times.get(user_id, []) if now - x < SUGGEST_WINDOW]
    if len(recent) >= SUGGEST_LIMIT:
        raise HTTPException(status_code=429, detail="That is a lot of suggestions in a short time. Wait a few minutes.")
    _suggest_times[user_id] = recent + [now]
    rows = (supabase.table('whatsapp_events').select('direction, event_type, body_text, message_type, created_at').eq('conversation_id', chat['id'])
            .in_('event_type', ['received', 'sent', 'sent_app']).order('created_at', desc=True).limit(20).execute().data or [])
    talk = [(r['direction'] == 'inbound', r.get('body_text') or f"[{r.get('message_type') or 'message'}]") for r in reversed(rows) if r.get('message_type') != 'reaction']
    if not talk:
        raise HTTPException(status_code=400, detail="There is nothing to answer yet.")
    name = chat.get('wa_name') or ''
    if chat.get('crm_contact_id'):
        found = supabase.table('contacts').select('name').eq('id', chat['crm_contact_id']).limit(1).execute().data
        name = (found[0].get('name') if found else '') or name
    return inbox.suggest(user_id, account.get('label') or '', name, talk, account.get('timezone'))


@router.post("/reply", dependencies=[Depends(pro_required)])
def send_manual_reply(payload: dict = Body(...), user_id: str = Depends(get_current_user)):
    """Body: {"account_id": "...", "phone": "...", "text": "..."}

    Free-text send, same rule as trigger auto-replies: only legal within
    Meta's 24h customer-service window (i.e. the contact messaged recently).
    Meta itself will reject the call if the window has closed — we surface
    that as a normal 400 rather than a 500."""
    account_id = str(payload.get('account_id') or '').strip()
    phone = str(payload.get('phone') or '').strip()
    text = str(payload.get('text') or '').strip()
    if not account_id or not phone or not text:
        raise HTTPException(status_code=400, detail="account_id, phone, and text are all required.")
    if len(text) > 4096:
        raise HTTPException(status_code=400, detail="A WhatsApp message can be up to 4096 characters.")

    account, chat = _account_for(account_id, phone, user_id)
    if _window_closed(chat):
        raise HTTPException(status_code=400, detail="They last wrote more than 24 hours ago, so WhatsApp only allows an approved template now.")

    is_suppressed = supabase.table('whatsapp_suppressions').select('id').eq('account_id', account_id).eq('phone', phone).limit(1).execute().data
    if is_suppressed:
        raise HTTPException(status_code=400, detail="This contact has opted out — cannot send.")

    try:
        provider = _decrypted_provider(account)
        message_id = provider.send_text(phone, text)
    except Exception as err:
        raise HTTPException(status_code=400, detail=_meta_error_text(err))

    crm_contact_id = _crm_contact_id_for(account_id, phone)
    conversation_id = _touch_conversation(account_id, phone, 'outbound', text, crm_contact_id, agent_id=user_id)

    supabase.table('whatsapp_events').insert({
        'account_id': account_id, 'contact_phone': phone, 'direction': 'outbound',
        'event_type': 'sent', 'body_text': text, 'provider_message_id': message_id,
        'conversation_id': conversation_id,
    }).execute()
    _note_sender(message_id, account_id, user_id)

    _log_interaction(crm_contact_id, 'outbound', text)

    return {'ok': True, 'provider_message_id': message_id}


# ---------------------------------------------------------------------------
# Send one message right now (no scheduler, no queue)
# ---------------------------------------------------------------------------

SEND_NOW_LIMIT, SEND_NOW_WINDOW = 30, 600
_send_now_times: dict = {}
_TEMPLATE_NAME = re.compile(r'^[a-z0-9_]{1,512}$')
_LANGUAGE = re.compile(r'^[a-z]{2,3}(_[A-Za-z]{2})?$')


def _send_now_allowed(user_id: str) -> bool:
    now = datetime.now(timezone.utc).timestamp()
    recent = [t for t in _send_now_times.get(user_id, []) if now - t < SEND_NOW_WINDOW]
    if len(recent) >= SEND_NOW_LIMIT:
        _send_now_times[user_id] = recent
        return False
    _send_now_times[user_id] = recent + [now]
    return True


@router.post("/send-now", dependencies=[Depends(pro_required)])
def send_message_now(payload: dict = Body(...), user_id: str = Depends(get_current_user)):
    """One WhatsApp message, delivered immediately, to any number.

    Body: {"account_id", "phone", "text"}                                  free text: Meta only allows it if that person wrote to you
                                                                           in the last 24 hours
       or {"account_id", "phone", "template": {"name", "language", "params": [...], "media": {...}}}   an approved template: works at any time
                                                                           (media: the picture, video or PDF it starts with, uploaded before)

    This is the "I want it delivered now" path: nothing is queued and nothing waits for the tick. Opt-outs are still respected (a person who
    wrote STOP is never messaged), and a person may send up to SEND_NOW_LIMIT of these per SEND_NOW_WINDOW seconds."""
    account_id = str(payload.get('account_id') or '').strip()
    phone = re.sub(r'\D', '', str(payload.get('phone') or ''))
    text = str(payload.get('text') or '').strip()
    template = payload.get('template') if isinstance(payload.get('template'), dict) else None
    if not account_id:
        raise HTTPException(status_code=400, detail="Choose which WhatsApp number to send from.")
    if not 8 <= len(phone) <= 15:
        raise HTTPException(status_code=400, detail="Enter the phone number with its country code, for example 919876543210.")
    if phone.startswith('91') and len(phone) != 12:
        raise HTTPException(status_code=400, detail=f"An Indian number has 10 digits after 91. This one has {len(phone) - 2}.")
    if bool(text) == bool(template):
        raise HTTPException(status_code=400, detail="Send either a text message or an approved template, not both and not neither.")
    if text and len(text) > 4096:
        raise HTTPException(status_code=400, detail="A WhatsApp message can be up to 4096 characters.")
    name = language = None
    params: list = []
    if template:
        name = str(template.get('name') or '').strip()
        language = str(template.get('language') or 'en_US').strip()
        params = template.get('params') if isinstance(template.get('params'), list) else []
        if not _TEMPLATE_NAME.match(name):
            raise HTTPException(status_code=400, detail="Type the template's name exactly as it appears in WhatsApp Manager (lowercase letters, numbers and underscores).")
        if not _LANGUAGE.match(language):
            raise HTTPException(status_code=400, detail="The template language looks like en_US or hi.")
        params = [str(p).strip()[:1024] for p in params][:10]
        if any(not p for p in params):
            raise HTTPException(status_code=400, detail="Fill in every variable of the template.")

    account, _chat = _account_for(account_id, phone, user_id)
    if supabase.table('whatsapp_suppressions').select('id').eq('account_id', account_id).eq('phone', phone).limit(1).execute().data:
        raise HTTPException(status_code=400, detail="This person has opted out, so they cannot be messaged.")
    if not _send_now_allowed(user_id):
        raise HTTPException(status_code=429, detail="That is a lot of messages in a short time. Wait a few minutes.")

    try:
        provider = _decrypted_provider(account)
        extra = _template_extra(provider, account, template.get('media'), folder=user_id) if template else {}
        message_id = provider.send_template(phone, name, language, params, **extra) if template else provider.send_text(phone, text)
    except template_media.MediaProblem as err:
        raise HTTPException(status_code=400, detail=str(err))
    except Exception as err:
        if template:
            why = _meta_error_text(err)
            raise HTTPException(status_code=400, detail=why if why in _META_WORDS.values() else f"Meta did not accept the template. Check its name, language, number of variables and its picture, video or document against WhatsApp Manager, and that it is approved. Meta says: {why}")
        raise HTTPException(status_code=400, detail=_meta_error_text(err))

    shown = f"[Template: {name}] " + ", ".join(params) if template else text
    if extra:
        shown = f"{shown.rstrip()} (with a {template_media.WORDS[template['media']['kind']]})"
    crm_contact_id = _crm_contact_id_for(account_id, phone)
    conversation_id = _touch_conversation(account_id, phone, 'outbound', shown, crm_contact_id, agent_id=user_id)
    supabase.table('whatsapp_events').insert({
        'account_id': account_id, 'contact_phone': phone, 'direction': 'outbound',
        'event_type': 'sent', 'body_text': shown, 'provider_message_id': message_id, 'conversation_id': conversation_id,
    }).execute()
    _log_interaction(crm_contact_id, 'outbound', shown)
    return {'ok': True, 'provider_message_id': message_id, 'mode': 'template' if template else 'text'}


# ---------------------------------------------------------------------------
# Tick (cron)
# ---------------------------------------------------------------------------

def _require_automation_secret(x_automation_secret: str = Header(None)):
    if not AUTOMATION_CRON_SECRET or x_automation_secret != AUTOMATION_CRON_SECRET:
        raise HTTPException(status_code=401, detail="Invalid or missing automation secret.")


@router.post("/tick", dependencies=[Depends(_require_automation_secret)])
def tick():
    active_broadcasts = supabase.table('whatsapp_broadcasts').select('id').eq('status', 'sending').execute().data or []
    broadcast_results = {row['id']: _send_broadcast_batch(row['id']) for row in active_broadcasts}
    sequence_results = _advance_due_enrollments()
    return {'broadcasts_processed': len(active_broadcasts), 'broadcast_results': broadcast_results, 'sequences': sequence_results}


# ---------------------------------------------------------------------------
# Webhook
# ---------------------------------------------------------------------------

@router.get("/webhook")
def verify_webhook(request: Request):
    mode = request.query_params.get('hub.mode')
    token = request.query_params.get('hub.verify_token')
    challenge = request.query_params.get('hub.challenge')
    if mode == 'subscribe' and token == META_WEBHOOK_VERIFY_TOKEN:
        return PlainTextResponse(challenge or '')
    raise HTTPException(status_code=403, detail="Verification failed.")


def _app_secret(account: dict):
    sealed = account.get('encrypted_app_secret')
    if not sealed:
        return None
    try:
        return key_vault.decrypt_key(sealed)
    except HTTPException:
        return None


def _is_stop(text: str) -> bool:
    return ' '.join(re.sub(r'[^a-z ]', ' ', (text or '').lower()).split()) in OPT_OUT_KEYWORDS


def _record_stop(account_id: str, phone: str) -> None:
    if not supabase.table('whatsapp_suppressions').select('id').eq('account_id', account_id).eq('phone', phone).limit(1).execute().data:
        supabase.table('whatsapp_suppressions').insert({'account_id': account_id, 'phone': phone, 'reason': 'opted_out'}).execute()


def _answer_by_itself(account_id, account_row, from_phone, match_key, text_body, crm_contact_id, conversation_id) -> None:
    """A running flow, the start of a flow, or a keyword reply: the first that fits answers."""
    # Phase 4: an active flow session takes priority over
    # everything else — the contact is mid-conversation with a
    # bot flow and this message is their answer to it.
    active_session = flow_engine.get_active_session(supabase, account_id, from_phone)
    if active_session:
        try:
            decrypted_token = key_vault.decrypt_key(account_row['encrypted_access_token'])
            provider = get_provider({'phone_number_id': account_row['phone_number_id'], 'access_token': decrypted_token})
            flow_engine.advance_flow_session(
                supabase, provider, account_row, from_phone, active_session,
                match_key, text_body, crm_contact_id, conversation_id,
                touch_conversation_fn=_touch_conversation,
                log_interaction_fn=_log_interaction,
            )
        except Exception as err:
            print(f"Flow session advance failed for {from_phone}: {err}")
        return

    # No active session — does this message START a flow?
    # Flows are checked before plain keyword triggers; if a
    # message could match both, the flow wins.
    matched_flow = flow_engine.find_flow_for_keyword(supabase, account_id, match_key)
    if matched_flow:
        start_node_id = flow_engine.get_flow_start_node_id(matched_flow['definition'])
        if start_node_id:
            try:
                decrypted_token = key_vault.decrypt_key(account_row['encrypted_access_token'])
                provider = get_provider({'phone_number_id': account_row['phone_number_id'], 'access_token': decrypted_token})
                flow_engine.run_flow(
                    supabase, provider, account_row, from_phone, matched_flow, start_node_id,
                    {}, crm_contact_id, conversation_id, text_body,
                    touch_conversation_fn=_touch_conversation,
                    log_interaction_fn=_log_interaction,
                )
            except Exception as err:
                print(f"Flow start failed for {from_phone}: {err}")
            return

    triggers = supabase.table('whatsapp_triggers').select('*').eq('account_id', account_id).eq('is_active', True).execute().data or []
    for trig in triggers:
        keyword = trig['keyword'].strip().lower()
        matched = match_key == keyword if trig.get('match_type') == 'exact' else keyword in match_key
        if matched:
            try:
                provider = _decrypted_provider(account_row)
                reply_kind = trig.get('reply_kind', 'text')
                payload = trig.get('reply_payload') or {}

                if reply_kind == 'buttons':
                    message_id = provider.send_interactive_buttons(from_phone, payload.get('body', ''), payload.get('buttons', []))
                    sent_preview = payload.get('body', '')
                elif reply_kind == 'list':
                    message_id = provider.send_interactive_list(from_phone, payload.get('body', ''), payload.get('button_label', 'View options'), payload.get('rows', []))
                    sent_preview = payload.get('body', '')
                elif reply_kind == 'catalog':
                    message_id = provider.send_catalog_message(from_phone, payload.get('body', ''), payload.get('thumbnail_product_retailer_id'))
                    sent_preview = payload.get('body', '')
                elif reply_kind == 'product':
                    if not account_row.get('catalog_id'):
                        print(f"Skipped product trigger for {from_phone}: account has no catalog_id set.")
                        break
                    message_id = provider.send_single_product(from_phone, account_row['catalog_id'], payload.get('product_retailer_id', ''))
                    sent_preview = f"[Product: {payload.get('product_retailer_id', '')}]"
                elif reply_kind == 'product_list':
                    if not account_row.get('catalog_id'):
                        print(f"Skipped product_list trigger for {from_phone}: account has no catalog_id set.")
                        break
                    message_id = provider.send_product_list(from_phone, account_row['catalog_id'], payload.get('body', ''), payload.get('sections', []))
                    sent_preview = payload.get('body', '')
                else:
                    message_id = provider.send_text(from_phone, trig['reply_text'])
                    sent_preview = trig['reply_text']

                # No agent_id here -> _touch_conversation flips 'waiting' back to
                # 'bot' since this was handled automatically, not by a human.
                _touch_conversation(account_id, from_phone, 'outbound', sent_preview, crm_contact_id)
                supabase.table('whatsapp_events').insert({'account_id': account_id, 'contact_phone': from_phone, 'direction': 'outbound', 'event_type': 'sent', 'provider_message_id': message_id, 'body_text': sent_preview, 'conversation_id': conversation_id}).execute()
                _log_interaction(crm_contact_id, 'outbound', sent_preview)
            except Exception as err:
                print(f"Trigger auto-reply failed for {from_phone}: {err}")
            break  # first matching trigger wins, not a cascade of replies


@router.post("/webhook")
async def inbound_webhook(request: Request, x_hub_signature_256: str = Header(None), background: BackgroundTasks = None):
    background = background if background is not None else BackgroundTasks()
    body = await request.body()
    try:
        payload = json.loads(body)       # read only to find which account's secret to check it with; nothing is done before the check
        changes = [c for e in payload.get('entry', []) for c in e.get('changes', [])]
    except (ValueError, AttributeError, TypeError):
        raise HTTPException(status_code=400, detail="Not a webhook message.")
    by_server = signature_matches(body, x_hub_signature_256, META_APP_SECRET)
    verified, also_stop, any_verified = [], [], by_server
    for change in changes:
        value = change.get('value', {})
        phone_number_id = value.get('metadata', {}).get('phone_number_id')
        rows = (supabase.table('whatsapp_accounts').select('*').eq('phone_number_id', phone_number_id).execute().data or []) if phone_number_id else []
        matching = []
        for row in sorted(rows, key=lambda r: str(r.get('created_at') or '')):
            own = _app_secret(row)
            if signature_matches(body, x_hub_signature_256, own) if own else by_server:
                matching.append(row['id'])
        if matching:
            any_verified = True
            verified.append((value, matching[0]))        # the first to connect the number gets the conversation
            also_stop.extend((value, other) for other in matching[1:])
    if not any_verified:
        raise HTTPException(status_code=401, detail="Invalid webhook signature.")

    for value, account_id in also_stop:          # any other account on the same number still has to honour STOP
        for message in value.get('messages', []):
            if _is_stop((message.get('text') or {}).get('body', '')):
                _record_stop(account_id, message.get('from'))

    for value, account_id in verified:

        for to, answered in inbox.echoes(value):                 # written by one of us in the WhatsApp Business app on the phone
            inbox.record(supabase, account_id, to, 'outbound', answered)
        earlier = inbox.history(value)
        if earlier:
            background.add_task(inbox.bring_in_history, supabase, account_id, earlier)

        names = inbox.names_in(value)
        for message in value.get('messages', []):
            m = inbox.read_message(message, names)
            if not m or not m['phone']:
                continue
            # A tapped button or list option: its id is what keywords are matched against, its title is what people read.
            from_phone, text_body, match_key = m['phone'], m['text'], m['key']

            if _is_stop(match_key):                  # first: nothing that fails afterwards may lose an opt-out
                _record_stop(account_id, from_phone)

            kept = inbox.record(supabase, account_id, from_phone, 'inbound', m)
            if kept and kept.get('duplicate'):       # Meta sends a message again when it is not sure we got it
                continue
            if kept:
                crm_contact_id, conversation_id = kept.get('contact_id'), kept['conversation_id']
            else:                                    # the database part has not been run yet: as before
                crm_contact_id = _crm_contact_id_for(account_id, from_phone)
                conversation_id = _touch_conversation(account_id, from_phone, 'inbound', text_body, crm_contact_id)
                supabase.table('whatsapp_events').insert({'account_id': account_id, 'contact_phone': from_phone, 'direction': 'inbound', 'event_type': 'received', 'body_text': text_body, 'conversation_id': conversation_id}).execute()
                _log_interaction(crm_contact_id, 'inbound', text_body)

            if _is_stop(match_key):
                supabase.table('whatsapp_events').insert({'account_id': account_id, 'contact_phone': from_phone, 'direction': 'inbound', 'event_type': 'opted_out', 'conversation_id': conversation_id}).execute()
                supabase.table('whatsapp_conversations').update({'status': 'resolved'}).eq('id', conversation_id).execute()
                continue

            account_row = supabase.table('whatsapp_accounts').select('*').eq('id', account_id).single().execute().data
            if kept and m['media']:
                background.add_task(inbox.keep_file_later, supabase, kept['event_id'], lambda sealed=account_row['encrypted_access_token']: key_vault.decrypt_key(sealed))
            if m['type'] == 'reaction':              # a thumbs-up starts and answers nothing
                continue
            try:
                _answer_by_itself(account_id, account_row, from_phone, match_key, text_body, crm_contact_id, conversation_id)
            except Exception as err:                 # the message is kept: a person gets it instead
                print(f"Automatic answer failed for {from_phone}: {type(err).__name__}")
            if kept:
                inbox.tell_somebody(supabase, conversation_id)       # only when nothing answered it

        for status_update in value.get('statuses', []):
            recipient_phone = status_update.get('recipient_id', '')
            existing_conv = (
                supabase.table('whatsapp_conversations')
                .select('id')
                .eq('account_id', account_id)
                .eq('contact_phone', recipient_phone)
                .limit(1)
                .execute()
                .data
            )
            supabase.table('whatsapp_events').insert({
                'account_id': account_id,
                'contact_phone': recipient_phone,
                'direction': 'outbound',
                'event_type': status_update.get('status', 'unknown'),
                'provider_message_id': status_update.get('id'),
                'conversation_id': existing_conv[0]['id'] if existing_conv else None,
            }).execute()

    return {'ok': True}