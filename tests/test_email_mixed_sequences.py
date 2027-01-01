"""One sequence with email, WhatsApp and calls; stopping for an answer; the best time to send; the test email (websites-api raptor/email)."""
from datetime import datetime, timedelta, timezone

import pytest
from fastapi import HTTPException

from tests.test_email_contact_rules import BODY, DB as Base, NOW, Result, account, ago, campaign_db, person, world  # noqa: F401
from raptor.email import best_time, contact_rules, mixed, sequences
from raptor.email import router as email_router
from raptor.whatsapp import router as wa


class DB(Base):
    """Answers the functions of 2027-01-05_a_mixed_sequences.sql too."""
    def __init__(self, people=None, wa_contact=None, hours=None, **kw):
        super().__init__(**kw)
        self.people, self.wa, self.hours, self.calls = people or {}, wa_contact, hours or {}, []

    def rpc(self, name, args):
        if name == 'email_recent_contact':
            return super().rpc(name, args)
        self.calls.append((name, args))
        if self.broken:
            raise RuntimeError('no answer')
        data = {'email_sequence_people': lambda: [{'enrollment': e, **self.people.get(e, {})} for e in args['p_enrollments']],
                'email_sequence_wa_contact': lambda: self.wa, 'email_sequence_call_task': lambda: 'task1', 'email_reading_hours': lambda: self.hours}[name]()

        class R:
            execute = staticmethod(lambda: Result(data) if isinstance(data, list) else type('D', (), {'data': data}))
        return R()


EMAIL = {'channel': 'email', 'subject': 'Hi', 'body_html': BODY}
WA = {'channel': 'whatsapp', 'subject': '', 'body_html': '', 'wa_account_id': 'w1', 'wa_template': 'hello', 'wa_language': 'en', 'wa_uses_name': True}
CALL = {'channel': 'call', 'subject': '', 'body_html': '', 'call_note': 'Ask about the demo'}
WHO = {'contact': 'crm1', 'name': 'Asha Rao', 'company': 'Acme', 'phone': '9876543210', 'answered': None, 'call_done': False}
AGREED = {'id': 'wc', 'phone': '919876543210', 'first_name': 'Asha', 'crm_contact_id': 'crm1', 'agreed': True, 'stopped': False}


def seq_db(*steps, at=0, people=None, seq=None, enrollment=None, **kw):
    s = {'id': 's1', 'account_id': 'acc', 'name': 'S', 'status': 'active', 'days_between': None, 'stop_on_reply': True, 'best_time': False, 'email_accounts': account(business_hours_start=0, business_hours_end=23), **(seq or {})}
    e = {'id': 'e1', 'sequence_id': 's1', 'status': 'active', 'current_step': at, 'next_send_at': ago(minutes=1), 'email_contacts': person('a@x.test'), **(enrollment or {})}
    return DB(people={'e1': {**WHO, **(people or {})}}, email_sequences=[s], email_sequence_enrollments=[e], whatsapp_accounts=[{'id': 'w1', 'phone_number_id': 'p', 'encrypted_access_token': 'x'}],
              email_sequence_steps=[{'id': f'st{i}', 'sequence_id': 's1', 'step_order': i + 1, 'delay_hours': 24, 'is_transactional': False, **st} for i, st in enumerate(steps)], **kw)


@pytest.fixture
def phone(monkeypatch, world):  # noqa: F811
    out = []

    class P:
        error = None

        def send_template(self, to, name, lang, params, header=None):
            if P.error:
                raise P.error
            out.append((to, name, lang, params))
            return 'wamid'
    monkeypatch.setattr(wa, '_decrypted_provider', lambda a: P())
    monkeypatch.setattr(wa, '_within_local_hours', lambda a, now: True)
    monkeypatch.setattr(wa, 'todays_allowed_volume', lambda a: 10)
    monkeypatch.setattr(wa, '_already_sent_today', lambda a: 0)
    monkeypatch.setattr(wa, '_touch_conversation', lambda *a: 'conv')
    monkeypatch.setattr(wa, '_log_interaction', lambda *a: None)
    out_world = world

    def install(db):
        for m in (mixed, best_time):
            monkeypatch.setattr(m, 'supabase', db)
        return out_world(db)
    install.sent, install.wa, install.P = world.sent, out, P
    return install


run = sequences.process_due_sequence_steps
state = lambda db: db.data['email_sequence_enrollments'][0]
due_again = lambda db: state(db).update(next_send_at=ago(minutes=1))


def test_email_then_whatsapp_then_call_then_email(phone):
    db = phone(seq_db(EMAIL, WA, CALL, EMAIL, wa_contact=AGREED))
    assert run()['sent'] == 1 and phone.sent == ['a@x.test'] and state(db)['current_step'] == 1
    due_again(db)
    assert run()['whatsapp_sent'] == 1 and phone.wa == [('919876543210', 'hello', 'en', ['Asha'])] and state(db)['current_step'] == 2
    due_again(db)
    assert run()['call_tasks'] == 1
    asked = db.calls[-1][1]
    assert asked['p_title'] == 'Call Asha Rao (Acme)' and 'Ask about the demo' in asked['p_notes'] and '9876543210' in asked['p_notes']
    state(db).update(wait_task_id='task1', wait_until=(NOW + timedelta(days=3)).isoformat())      # what the database function does
    due_again(db)
    run()
    assert state(db)['current_step'] == 2 and len(phone.sent) == 1                                # the call is still open: it waits
    db.people['e1']['call_done'] = True
    due_again(db)
    run()
    assert state(db)['current_step'] == 3 and state(db)['wait_task_id'] is None
    due_again(db)
    run()
    assert len(phone.sent) == 2 and state(db)['status'] == 'completed'
    assert len(db.data['email_sequence_sends']) == 2                                               # emails only: nothing else counts as an email


def test_a_call_nobody_made_does_not_hold_the_sequence_for_ever(phone):
    db = phone(seq_db(CALL, EMAIL, enrollment={'wait_task_id': 't', 'wait_until': ago(hours=1)}))
    run()
    assert state(db)['current_step'] == 1


@pytest.mark.parametrize('people, entry, reason', [
    ({'contact': None}, AGREED, 'Not a contact'), ({'phone': None}, AGREED, 'No phone number'), ({}, None, 'Not on your WhatsApp list'),
    ({}, {**AGREED, 'agreed': False}, 'not agreed'), ({}, {**AGREED, 'stopped': True}, 'Asked not to')])
def test_nobody_gets_whatsapp_without_having_agreed_and_the_sequence_goes_on(phone, people, entry, reason):
    db = phone(seq_db(WA, EMAIL, people=people, wa_contact=entry))
    assert run()['step_skipped'] == 1 and phone.wa == [] and state(db)['current_step'] == 1
    assert reason in db.data['email_sequence_actions'][0]['note']


@pytest.mark.parametrize('how, reason', [('email', 'Answered by email'), ('whatsapp', 'Answered on WhatsApp')])
def test_an_answer_stops_it_unless_switched_off(phone, how, reason):
    db = phone(seq_db(EMAIL, EMAIL, people={'answered': how}))
    assert run()['stopped_answered'] == 1 and phone.sent == [] and (state(db)['status'], state(db)['stop_reason']) == ('stopped', reason)
    phone(seq_db(EMAIL, EMAIL, people={'answered': how}, seq={'stop_on_reply': False}))
    assert run()['sent'] == 1


def test_no_answer_from_the_database_sends_nothing(phone):
    db = phone(seq_db(EMAIL))
    db.broken = True
    run()
    assert phone.sent == [] and state(db)['status'] == 'active'


def test_before_the_sql_it_works_as_before(phone):
    db = seq_db(EMAIL, EMAIL)
    for key in ('stop_on_reply', 'best_time'):
        del db.data['email_sequences'][0][key]
    for s in db.data['email_sequence_steps']:
        del s['channel']
    phone(db)
    assert run()['sent'] == 1 and db.calls == []


def test_whatsapp_refused_or_later(phone):
    import httpx
    db = phone(seq_db(WA, EMAIL, wa_contact=AGREED))
    phone.P.error = httpx.ConnectTimeout('slow')
    assert run()['whatsapp_later'] == 1 and state(db)['current_step'] == 0 and state(db)['status'] == 'active'
    phone.P.error = httpx.HTTPStatusError('no', request=httpx.Request('POST', 'https://x.test'), response=httpx.Response(400, json={'error': {'message': 'Template missing', 'code': 1}}))
    due_again(db)
    assert run()['failed'] == 1 and state(db)['current_step'] == 1 and 'Template missing' in db.data['email_sequence_actions'][0]['note']


def test_a_broken_address_is_tried_three_times_not_for_ever(phone, monkeypatch):
    db = phone(seq_db(EMAIL, EMAIL))

    class Bad:
        def send(self, *a, **k): raise RuntimeError('no such address')
    monkeypatch.setattr(sequences, 'get_ready_provider', lambda a: Bad())
    for left in ('active', 'active', 'stopped'):
        run()
        assert state(db)['status'] == left
        assert contact_rules._when(state(db)['next_send_at']) > datetime.now(timezone.utc) or left == 'stopped'
        due_again(db)


def test_after_a_branch_without_a_match_the_next_email_is_sent_not_skipped(phone):
    db = phone(seq_db({**EMAIL, 'branch_wait_hours': 1}, EMAIL, EMAIL, enrollment={'awaiting_branch_evaluation': True},
                      email_sequence_step_branches=[{'step_id': 'st0', 'condition': 'clicked', 'next_step_id': 'st2', 'created_at': ago(days=1)}]))
    run()
    assert state(db)['current_step'] == 1 and not state(db)['awaiting_branch_evaluation']
    due_again(db)
    assert run()['sent'] == 1


# ───────────── the best time ─────────────

def test_which_hour():
    hour = best_time.best_hour
    assert hour({'9': 3}, {'15': 50}, 90, 9, 18) == 9                    # a person's own hours win over everybody's
    assert hour({'9': 1}, {'15': 50}, 90, 9, 18) == 15                   # one open says nothing
    assert hour({'9': 1}, {'15': 5}, 6, 9, 18) is None                   # nothing known: no claim
    assert hour({'22': 9}, {}, 0, 9, 18) is None                         # only outside the sending hours
    assert hour({'9': 2, '10': 2, '11': 2, '17': 3}, {}, 0, 8, 18) == 10


def test_next_time_is_within_a_day_and_on_the_mailboxs_clock():
    box = {'timezone': 'Asia/Kolkata'}
    now = datetime(2027, 1, 5, 6, 0, tzinfo=timezone.utc)                # 11:30 in Pune
    assert best_time.next_time(box, 11, now) == now
    assert best_time.next_time(box, 15, now) == datetime(2027, 1, 5, 9, 30, tzinfo=timezone.utc)
    assert best_time.next_time(box, 9, now) == datetime(2027, 1, 6, 3, 30, tzinfo=timezone.utc)


def test_a_campaign_waits_once_for_the_best_hour(phone):
    other = (NOW.hour + 5) % 24
    db = campaign_db(['a@x.test', 'b@x.test'])
    db = DB(hours={'people': {'a@x.test': {str(other): 5}}, 'all': {}, 'signals': 2}, contacted={}, **db.data)
    c = db.data['email_campaigns'][0]
    c['best_time'] = True
    c['email_accounts'].update(business_hours_start=0, business_hours_end=23)
    phone(db)
    assert email_router._send_one_batch('c1')['sent'] == 1 and phone.sent == ['b@x.test']
    row = db.data['email_campaign_recipients'][0]
    assert row['status'] == 'pending' and row['best_at'] == row['wait_until']
    assert email_router._send_one_batch('c1') == {'skipped': 'everyone_waiting', 'waiting': 1, 'best_time': True}
    row['wait_until'] = ago(minutes=1)
    assert email_router._send_one_batch('c1')['sent'] == 1 and len([x for x in db.calls if x[0] == 'email_reading_hours']) == 1


def test_a_sequence_waits_once_for_the_best_hour(phone):
    other = (NOW.hour + 5) % 24
    db = phone(seq_db(EMAIL, seq={'best_time': True}, hours={'people': {'a@x.test': {str(other): 5}}, 'all': {}, 'signals': 2}))
    assert run()['best_time'] == 1 and phone.sent == []
    due_again(db)
    assert run()['sent'] == 1


# ───────────── send me a test ─────────────

def test_a_test_goes_to_yourself_and_counts_as_nothing(phone, monkeypatch):
    db = phone(DB(email_accounts=[{**account(), 'owner_id': 'me'}], email_events=[]))
    db.auth = type('A', (), {'admin': type('B', (), {'get_user_by_id': staticmethod(lambda u: type('R', (), {'user': type('U', (), {'email': 'me@own.test'})}))})})
    got = []

    class P:
        def send(self, *a, **k): got.append((a, k))
    monkeypatch.setattr(email_router.sending, 'get_ready_provider', lambda a: P())
    email_router._tests.clear()
    mail = {'subject': 'Hi {{first_name}}', 'body_html': BODY, 'to': 'someone@else.test'}
    assert email_router.send_test_email('acc', mail, 'me') == {'sent_to': 'me@own.test', 'through_pc': False}
    (_, _, to, subject, body), _ = got[0]
    assert to == 'me@own.test' and subject == '[Test] Hi Priya' and 'unsubscribe' not in body and 'track' not in body
    assert db.data['email_events'] == []
    with pytest.raises(HTTPException) as stranger:
        email_router.send_test_email('acc', mail, 'somebody')
    assert stranger.value.status_code == 403
    for _ in range(email_router.TESTS_PER_HOUR - 1):
        email_router.send_test_email('acc', mail, 'me')
    with pytest.raises(HTTPException) as many:
        email_router.send_test_email('acc', mail, 'me')
    assert many.value.status_code == 429
