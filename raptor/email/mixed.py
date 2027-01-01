"""
mixed.py - the steps of an email sequence that are not emails: an approved WhatsApp template, or a call (database: 2027-01-05_a_mixed_sequences.sql).

A step that cannot be done for somebody (no number in the CRM, they never agreed to WhatsApp messages, they said stop) is skipped for that person with
the reason written down (email_sequence_actions), and their sequence goes on. Too late in the day or today's WhatsApp limit reached is not a reason to
skip: the step waits.
"""
from datetime import datetime, timedelta, timezone

from raptor.utility.raptor_auth import supabase

WAIT, DONE, SKIPPED, FAILED, RETRY = 'wait', 'done', 'skipped', 'failed', 'retry'
RETRY_HOURS = 6


def installed(sequence: dict) -> bool:
    return 'stop_on_reply' in sequence


def people(enrollment_ids: list):
    """enrollment id -> who they are in the CRM and whether they answered. None when the database gave no answer: then nobody is sent anything now."""
    out = {}
    try:
        for i in range(0, len(enrollment_ids), 200):
            for row in supabase.rpc('email_sequence_people', {'p_enrollments': enrollment_ids[i:i + 200]}).execute().data or []:
                out[row['enrollment']] = row
    except Exception as err:
        print(f"Could not look up the people of a sequence: {type(err).__name__}")
        return None
    return out


def note(enrollment: dict, step: dict, channel: str, status: str, text: str = '', message_id: str = None) -> None:
    try:
        supabase.table('email_sequence_actions').insert({'enrollment_id': enrollment['id'], 'step_id': step['id'], 'channel': channel, 'status': status,
                                                         'note': text[:300] or None, 'provider_message_id': message_id}).execute()
    except Exception as err:
        print(f"Could not write down a sequence step: {type(err).__name__}")


def wa_account(step: dict):
    if not step.get('wa_account_id'):
        return None
    found = supabase.table('whatsapp_accounts').select('*').eq('id', step['wa_account_id']).limit(1).execute().data
    return found[0] if found else None


def wa_can_send_now(account: dict, now: datetime) -> bool:
    from raptor.whatsapp import router as wa
    return wa._within_local_hours(account, now) and wa.todays_allowed_volume(account) - wa._already_sent_today(account['id']) > 0


def wa_contact(account: dict, person: dict):
    """(their entry on this number's WhatsApp list, '') or (None, why not)"""
    if not person.get('contact'):
        return None, 'Not a contact in your CRM'
    if not person.get('phone'):
        return None, 'No phone number in the CRM'
    found = supabase.rpc('email_sequence_wa_contact', {'p_wa_account': account['id'], 'p_contact': person['contact'], 'p_phone': person['phone']}).execute().data
    if not found:
        return None, 'Not on your WhatsApp list'
    if found.get('stopped'):
        return None, 'Asked not to get WhatsApp messages'
    if not found.get('agreed'):
        return None, 'Has not agreed to WhatsApp messages'
    return found, ''


def send_whatsapp(sequence: dict, enrollment: dict, step: dict, account: dict, contact: dict, folder: str = None, tell=None) -> str:
    """Sends the template. The caller has already moved the person on, so a program that dies here skips a message instead of sending it twice.
    folder: whose files the step may use (a step that came from somebody's PC). tell(status, text, message_id): who writes the result down instead of note()."""
    from raptor.whatsapp import router as wa, template_media
    tell = tell or (lambda status, text='', message_id=None: note(enrollment, step, 'whatsapp', status, text, message_id))
    try:
        provider = wa._decrypted_provider(account)
        words = [contact.get('first_name') or 'there'] if step.get('wa_uses_name') else []
        message_id = provider.send_template(contact['phone'], step['wa_template'], step.get('wa_language') or 'en_US', words,
                                            **wa._template_extra(provider, account, step.get('wa_media'), folder=folder))
    except Exception as err:
        again = err.again if isinstance(err, template_media.MediaProblem) else wa._is_temporary(err)
        if again:
            return RETRY
        tell('failed', wa._meta_error_text(err))
        return FAILED
    tell('sent', step['wa_template'], message_id)
    try:
        conversation = wa._touch_conversation(account['id'], contact['phone'], 'outbound', f"[Sequence: {sequence['name']}]", contact.get('crm_contact_id'))
        supabase.table('whatsapp_events').insert({'account_id': account['id'], 'contact_phone': contact['phone'], 'direction': 'outbound', 'event_type': 'sent',
                                                  'provider_message_id': message_id, 'conversation_id': conversation}).execute()
        wa._log_interaction(contact.get('crm_contact_id'), 'outbound', f"[Sequence: {sequence['name']}] template '{step['wa_template']}'")
    except Exception as err:
        print(f"A sequence's WhatsApp message was sent but logging it failed: {type(err).__name__}")
    return DONE


def make_call_task(sequence: dict, enrollment: dict, step: dict, person: dict, email: str):
    """The id of the task "Call ..." (the same one when asked twice), or None."""
    who = person.get('name') or email
    title = f"Call {who}" + (f" ({person['company']})" if person.get('company') else '')
    lines = [step.get('call_note') or '', f"Phone: {person['phone']}" if person.get('phone') else 'No phone number in the CRM yet.', f"Email: {email}",
             f"From the sequence \"{sequence['name']}\". It goes on when you mark this done, or after 3 days."]
    return supabase.rpc('email_sequence_call_task', {'p_enrollment': enrollment['id'], 'p_step': step['id'], 'p_title': title, 'p_contact': person.get('contact'),
                                                     'p_notes': '\n'.join(line for line in lines if line)}).execute().data


def later(hours: float, now: datetime = None) -> str:
    return ((now or datetime.now(timezone.utc)) + timedelta(hours=hours)).isoformat()
