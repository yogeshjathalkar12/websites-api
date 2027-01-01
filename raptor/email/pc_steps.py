"""
pc_steps.py - a WhatsApp message or a call as a step of a sequence that runs on a person's PC (database: 2027-01-06_c_pc_sequence_steps.sql).

The PC app keeps its own sequences and sends their emails itself. For the two other kinds of step its window asks here, with the person's own sign-in.
The rules are those of the web's sequences (mixed.py): a CRM contact, with a number, who agreed to WhatsApp messages and did not say stop, inside the
number's hours and daily limit, from a number this person connected. `ref` names the step of one person: it is noted before anything is sent, so asking
again (the PC lost its connection, the window was closed) never sends twice.
"""
import re
import uuid

from fastapi import APIRouter, Body, Depends, HTTPException

from raptor.utility.raptor_auth import get_current_user, pro_required, supabase
from . import mixed

router = APIRouter()
TABLE = 'pc_sequence_steps'
MAX_PEOPLE = 200


def _people(user_id: str, people: list) -> list:
    return supabase.rpc('pc_sequence_people', {'p_user': user_id, 'p_people': people}).execute().data or []


def _ready() -> bool:
    try:
        supabase.table(TABLE).select('ref').limit(1).execute()
        return True
    except Exception:
        return False


@router.get("/pc-steps", dependencies=[Depends(pro_required)])
def ready():
    """Can this server do such steps yet? The PC offers them only then."""
    return {'ready': _ready()}


def _person(row) -> dict:
    row = row if isinstance(row, dict) else {}
    email, since = str(row.get('email') or '').strip().lower()[:320], str(row.get('since') or '')[:40]
    if '@' not in email or not re.match(r'^\d{4}-\d\d-\d\d', since):
        raise HTTPException(status_code=400, detail="Name the person and since when they are in the sequence.")
    return {'email': email, 'since': since}


@router.post("/pc-steps/answers", dependencies=[Depends(pro_required)])
def answers(payload: dict = Body(...), user_id: str = Depends(get_current_user)):
    """Which of these people answered (an email anywhere in the company, or WhatsApp) since they started?"""
    people = payload.get('people')
    if not isinstance(people, list) or len(people) > MAX_PEOPLE:
        raise HTTPException(status_code=400, detail=f"Send at most {MAX_PEOPLE} people.")
    asked = [_person(p) for p in people]
    return {'answered': [{'email': p['email'], 'by': p['answered']} for p in (_people(user_id, asked) if asked else []) if p.get('answered')]}


def _known(user_id: str, ref: str):
    found = supabase.table(TABLE).select('status, note').eq('user_id', user_id).eq('ref', ref).limit(1).execute().data
    return found[0] if found else None


def _close(user_id: str, ref: str, status: str, note: str = '', message_id: str = None) -> dict:
    supabase.table(TABLE).update({'status': status, 'note': (note or '')[:300] or None, 'provider_message_id': message_id}).eq('user_id', user_id).eq('ref', ref).execute()
    return {'state': status, 'note': note or ''}


@router.post("/pc-steps/do", dependencies=[Depends(pro_required)])
def do_step(payload: dict = Body(...), user_id: str = Depends(get_current_user)):
    """-> {state: answered | sent | skipped | failed | later | waiting | done, note}. 'later' and 'waiting' (for the call to be made): ask again."""
    try:
        ref = str(uuid.UUID(str(payload.get('ref'))))
    except ValueError:
        raise HTTPException(status_code=400, detail="This step has no name.")
    channel = payload.get('channel')
    if channel not in ('whatsapp', 'call'):
        raise HTTPException(status_code=400, detail="Only WhatsApp messages and calls are done here.")
    asked = _person(payload)
    person = (_people(user_id, [asked]) or [{}])[0]
    if payload.get('ignore_answers') is True:                          # the sequence itself decides what an answer means
        person['answered'] = None
    name = str(payload.get('sequence') or 'a sequence')[:150]
    if channel == 'call':
        return _call(user_id, ref, asked['email'], name, str(payload.get('call_note') or '')[:1000], str(payload.get('name') or '')[:150], person)
    return _whatsapp(user_id, ref, name, payload, person)


def _call(user_id, ref, email, sequence, call_note, listed_name, person) -> dict:
    if person.get('answered') and not _known(user_id, ref):
        return {'state': 'answered', 'note': person['answered']}
    title = f"Call {person.get('name') or listed_name or email}" + (f" ({person['company']})" if person.get('company') else '')
    lines = [call_note, f"Phone: {person['phone']}" if person.get('phone') else 'No phone number in the CRM yet.', f"Email: {email}",
             f"From the sequence \"{sequence}\". It goes on when you mark this done, or after 3 days."]
    task = supabase.rpc('pc_sequence_call', {'p_user': user_id, 'p_ref': ref, 'p_title': title, 'p_contact': person.get('contact'),
                                             'p_notes': '\n'.join(line for line in lines if line)}).execute().data
    if not task:
        return {'state': 'skipped', 'note': 'The call task could not be made'}
    if task['done']:
        return {'state': 'done', 'note': title}
    return {'state': 'answered', 'note': person['answered']} if person.get('answered') else {'state': 'waiting', 'note': title}


def _whatsapp(user_id, ref, sequence, payload, person) -> dict:
    from datetime import datetime, timezone
    from raptor.whatsapp import router as wa
    known = _known(user_id, ref)
    if known:
        # 'sending': an earlier request stopped half-way. Whether it went out is not known, so it is never sent again.
        return {'state': 'failed', 'note': 'It is not known whether this message went out'} if known['status'] == 'sending' else {'state': known['status'], 'note': known['note'] or ''}
    if person.get('answered'):
        return {'state': 'answered', 'note': person['answered']}
    step = {'id': ref, 'wa_account_id': str(payload.get('wa_account_id') or ''), 'wa_template': str(payload.get('wa_template') or '').strip(),
            'wa_language': str(payload.get('wa_language') or 'en_US').strip(), 'wa_uses_name': payload.get('wa_uses_name') is True, 'wa_media': payload.get('wa_media') or None}
    if not wa._TEMPLATE_NAME.match(step['wa_template']) or not wa._LANGUAGE.match(step['wa_language']):
        return {'state': 'skipped', 'note': 'The template of this step is not filled in'}
    try:
        uuid.UUID(step['wa_account_id'])
        account = mixed.wa_account(step)
    except ValueError:
        account = None
    if not account or account.get('owner_id') != user_id:
        return {'state': 'skipped', 'note': 'The WhatsApp number of this step is no longer connected'}
    contact, why = mixed.wa_contact(account, person)
    if not contact:
        return {'state': 'skipped', 'note': why}
    if not mixed.wa_can_send_now(account, datetime.now(timezone.utc)):
        return {'state': 'later', 'note': "Outside the number's hours, or today's limit is reached"}
    try:
        supabase.table(TABLE).insert({'user_id': user_id, 'ref': ref, 'channel': 'whatsapp', 'status': 'sending'}).execute()
    except Exception:                                                  # another window asked at the same moment (or the database is away)
        return {'state': 'later', 'note': ''}
    heard = {}
    outcome = mixed.send_whatsapp({'name': sequence}, {'id': None}, step, account, contact, folder=user_id,
                                  tell=lambda status, text='', message_id=None: heard.update(status=status, note=text, message_id=message_id))
    if outcome == mixed.RETRY:                                         # Meta said "not now": nothing went out, so the name is free again
        supabase.table(TABLE).delete().eq('user_id', user_id).eq('ref', ref).execute()
        return {'state': 'later', 'note': ''}
    return _close(user_id, ref, heard.get('status') or 'failed', heard.get('note') or '', heard.get('message_id'))
