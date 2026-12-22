"""Files on web sequences, triggers and follow-ups: handed to the sender with every email, held (never sent without) when they cannot go.
Stand-in database (the provider tests') and a stand-in sender."""
import os

import pytest
from cryptography.fernet import Fernet

os.environ.setdefault('EMAIL_KEY_ENCRYPTION_SECRET', Fernet.generate_key().decode())
os.environ.setdefault('UNSUBSCRIBE_SIGNING_SECRET', 'u' * 40)
os.environ.setdefault('EMAIL_TRACKING_SIGNING_SECRET', 't' * 40)
os.environ.setdefault('APP_BASE_URL', 'https://example.test')

from raptor.email import branching, company_mail, providers, sequences, triggers  # noqa: E402
from tests.test_email_providers import FakeDB  # noqa: E402

FILE = {'path': 'user-1/abc/Offer.pdf', 'name': 'Offer.pdf', 'size': 1000, 'mime': 'application/pdf'}
BIG = {**FILE, 'size': 5 * 1024 * 1024}
ACCOUNT = {'id': 'acct-1', 'owner_id': 'user-1', 'from_email': 'me@example.com', 'from_name': 'Me', 'provider': 'smtp'}
CONTACT = {'id': 'c1', 'email': 'a@x.test', 'first_name': 'Asha'}
BODY = '<p>Hi {{first_name}}</p><a href="{{unsubscribe_url}}">stop</a>'


@pytest.fixture
def sent(monkeypatch):
    """What the sender was asked to send; a list of (to, kwargs). `box.fail` makes it refuse the files."""
    box = []
    monkeypatch.setattr(company_mail, 'record_server_mail', lambda *a, **k: True)
    monkeypatch.setenv('MAIL_GATEWAY_URL', 'https://gw.example')                      # the gateway's 600 KB limit applies
    monkeypatch.setenv('MAIL_GATEWAY_SECRET', 's' * 30)

    class Sender:
        fail = None

        def send(self, from_email, from_name, to, subject, body, **kwargs):
            if Sender.fail:
                raise Sender.fail
            box.append((to, kwargs))
            return 'msg-1'
    for module in (sequences, triggers, branching):
        monkeypatch.setattr(module, 'get_ready_provider', lambda account: Sender())
        monkeypatch.setattr(module, 'within_business_hours', lambda account: True)
        monkeypatch.setattr(module, 'sent_today_count', lambda account: 0)
        monkeypatch.setattr(module, 'todays_allowed_volume', lambda account: 100)
    return type('Box', (), {'mails': box, 'sender': Sender})()


def sequence_db(monkeypatch, attachments=None):
    step = {'id': 'st1', 'step_order': 1, 'delay_hours': 0, 'subject': 'S', 'body_html': BODY, 'attachments': attachments}
    db = FakeDB({'email_sequences': [{'id': 'q1', 'account_id': 'acct-1', 'status': 'active', 'email_accounts': ACCOUNT}], 'email_sequence_steps': [step],
                 'email_sequence_step_branches': [], 'email_suppressions': [],
                 'email_sequence_enrollments': [{'id': 'e1', 'contact_id': 'c1', 'current_step': 0, 'email_contacts': CONTACT}]})
    monkeypatch.setattr(sequences, 'supabase', db)
    monkeypatch.setattr(sequences, '_advance_or_branch', lambda *a: None)
    return db


def test_a_sequence_step_takes_its_files_with_it_and_a_plain_step_is_unchanged(sent, monkeypatch):
    sequence_db(monkeypatch, [FILE])
    assert sequences.process_due_sequence_steps()['sent'] == 1
    assert sent.mails == [('a@x.test', {'attachments': [FILE]})]
    sent.mails.clear()
    sequence_db(monkeypatch, None)
    assert sequences.process_due_sequence_steps()['sent'] == 1
    assert sent.mails == [('a@x.test', {})]                                                     # exactly as before for mail without files


def test_a_sequence_step_whose_files_are_too_big_waits_an_hour_and_marks_nobody_failed(sent, monkeypatch):
    db = sequence_db(monkeypatch, [BIG])
    out = sequences.process_due_sequence_steps()
    assert out['held_attachments'] == 1 and out['sent'] == 0 and out['failed'] == 0 and sent.mails == []
    assert db.inserted('email_sequence_sends') == []
    [update] = db.updates('email_sequence_enrollments')
    assert list(update) == ['next_send_at']


def test_a_sequence_file_that_is_gone_when_it_is_time_waits_too(sent, monkeypatch):
    db = sequence_db(monkeypatch, [FILE])
    sent.sender.fail = providers.AttachmentsNotSupported('One of the files is no longer stored, so the email was not sent.')
    out = sequences.process_due_sequence_steps()
    assert out['held_attachments'] == 1 and out['failed'] == 0 and db.inserted('email_sequence_sends') == []
    sent.sender.fail = RuntimeError('mail server refused')                                        # any other failure is still recorded as before
    assert sequences.process_due_sequence_steps()['failed'] == 1
    assert db.inserted('email_sequence_sends')[0]['status'] == 'failed'


def trigger_db(monkeypatch, attachments=None):
    trigger = {'id': 't1', 'is_active': True, 'action_type': 'send_email', 'subject': 'S', 'body_html': BODY, 'attachments': attachments, 'email_accounts': ACCOUNT}
    db = FakeDB({'email_trigger_events': [{'id': 'ev1', 'contact_email': 'a@x.test', 'payload': {}, 'email_triggers': trigger}], 'email_suppressions': []})
    monkeypatch.setattr(triggers, 'supabase', db)
    monkeypatch.setattr(triggers, 'get_or_create_contact', lambda account_id, email: CONTACT)
    return db


def test_a_trigger_email_takes_its_files_and_is_held_pending_when_they_cannot_go(sent, monkeypatch):
    db = trigger_db(monkeypatch, [FILE])
    assert triggers.process_due_trigger_events()['sent'] == 1 and sent.mails == [('a@x.test', {'attachments': [FILE]})]
    sent.mails.clear()
    db = trigger_db(monkeypatch, [BIG])
    out = triggers.process_due_trigger_events()
    assert out['held_attachments'] == 1 and out['failed'] == 0 and sent.mails == []
    [update] = db.updates('email_trigger_events')
    assert list(update) == ['scheduled_for']                                                       # still pending, just later
    db = trigger_db(monkeypatch, [FILE])
    sent.sender.fail = providers.AttachmentsNotSupported('gone')
    assert triggers.process_due_trigger_events()['held_attachments'] == 1
    assert list(db.updates('email_trigger_events')[0]) == ['scheduled_for']


def followup_db(monkeypatch, attachments=None):
    followup = {'id': 'f1', 'condition': 'not_opened', 'wait_hours': 1, 'subject': 'S', 'body_html': BODY, 'attachments': attachments,
                'email_campaigns': {'id': 'camp-1', 'account_id': 'acct-1', 'email_accounts': ACCOUNT}}
    db = FakeDB({'campaign_followups': [followup], 'email_campaign_recipients': [{'id': 'r1', 'opened_at': None, 'email_contacts': CONTACT}],
                 'campaign_followup_sends': [], 'email_suppressions': []})
    monkeypatch.setattr(branching, 'supabase', db)
    return db


def test_a_followup_takes_its_files_and_records_nobody_while_they_cannot_go(sent, monkeypatch):
    followup_db(monkeypatch, [FILE])
    assert branching.process_due_followups()['sent'] == 1 and sent.mails == [('a@x.test', {'attachments': [FILE]})]
    sent.mails.clear()
    db = followup_db(monkeypatch, [BIG])
    out = branching.process_due_followups()
    assert out['held_attachments'] == 1 and out['sent'] == 0 and sent.mails == [] and db.inserted('campaign_followup_sends') == []
    db = followup_db(monkeypatch, [FILE])
    sent.sender.fail = providers.AttachmentsNotSupported('gone')
    out = branching.process_due_followups()
    assert out['held_attachments'] == 1 and out['failed'] == 0 and db.inserted('campaign_followup_sends') == []


def test_the_size_rule_is_only_for_server_mailboxes_and_a_missing_owner_is_left_to_the_send(monkeypatch):
    monkeypatch.setenv('MAIL_GATEWAY_URL', 'https://gw.example')
    monkeypatch.setenv('MAIL_GATEWAY_SECRET', 's' * 30)
    assert providers.files_hold_reason(ACCOUNT, [BIG])
    assert providers.files_hold_reason(ACCOUNT, [FILE]) == '' and providers.files_hold_reason(ACCOUNT, None) == ''
    assert providers.files_hold_reason({**ACCOUNT, 'provider': 'desktop'}, [BIG]) == ''                  # the desktop app has its own limits
    assert providers.files_hold_reason({**ACCOUNT, 'owner_id': None}, [BIG]) == ''
