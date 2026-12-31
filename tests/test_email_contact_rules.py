"""raptor/email/contact_rules.py inside the four senders: whoever another flow emailed too recently WAITS, nobody else is held up, nothing is skipped for good."""
from datetime import datetime, timedelta, timezone

import pytest

import tests.test_whatsapp_crm_dispatch  # noqa: F401  (sets the encryption keys the routers need before they are imported)
from raptor.email import branching, contact_rules, sequences, triggers
from raptor.email import router as email_router

NOW = datetime.now(timezone.utc)
BODY = '<p>Hi {{first_name}} {{unsubscribe_url}}</p>'
ago = lambda **k: (NOW - timedelta(**k)).isoformat()


class Result:
    def __init__(self, data):
        self.data, self.count = data, len(data)


class Query:
    """Filters for real, and joins the way the senders ask for it (the rows already carry their parents)."""
    def __init__(self, db, name):
        self.db, self.name, self.filters, self.op, self.payload, self.window, self.max, self.one = db, name, [], 'select', None, None, None, False

    def select(self, *a, **k): return self
    def order(self, *a, **k): return self
    def insert(self, p): self.op, self.payload = 'insert', p; return self
    def update(self, p): self.op, self.payload = 'update', p; return self
    def eq(self, c, v): self.filters.append(lambda r: r.get(c) == v); return self
    def in_(self, c, vs): self.filters.append(lambda r: r.get(c) in vs); return self
    def lte(self, c, v): self.filters.append(lambda r: r.get(c) is not None and contact_rules._when(r[c]) <= contact_rules._when(v)); return self
    def range(self, a, b): self.window = (a, b); return self
    def limit(self, n): self.max = n; return self
    def single(self): self.one = True; return self

    def or_(self, text):
        assert text.startswith('wait_until.is.null,wait_until.lte.') and '+' not in text      # a plus sign would arrive as a space
        until = contact_rules._when(text.split('.lte.')[1])
        self.filters.append(lambda r: r.get('wait_until') is None or contact_rules._when(r['wait_until']) <= until)
        return self

    def execute(self):
        rows = self.db.data.setdefault(self.name, [])
        if self.op == 'insert':
            rows.extend(self.payload if isinstance(self.payload, list) else [self.payload])
            return Result([])
        found = [r for r in rows if all(f(r) for f in self.filters)]
        if self.op == 'update':
            for r in found:
                r.update(self.payload)
            return Result(found)
        if self.one:
            return Result(found[0] if found else {})
        if self.window:
            found = found[self.window[0]:self.window[1] + 1]
        out = Result(found[:self.max or 1000])
        out.count = len(found)
        return out


class DB:
    def __init__(self, contacted=None, **tables):
        self.data, self.contacted, self.asked, self.broken = tables, contacted or {}, [], False

    def table(self, name):
        return Query(self, name)

    def rpc(self, name, args):
        assert name == 'email_recent_contact' and len(args['p_emails']) <= contact_rules.CHUNK
        self.asked.append(args)
        if self.broken:
            raise RuntimeError('no answer')
        rows = [{'email': e, 'flow': f, 'contacted_at': t} for e in args['p_emails'] for f, t in self.contacted.get(e, []) if f != args['p_flow'] and t >= args['p_since']]

        class R:
            execute = staticmethod(lambda: Result(rows))
        return R()


class Provider:
    def __init__(self, sent):
        self.sent = sent

    def send(self, from_email, from_name, to, subject, body, **extra):
        self.sent.append(to)
        return f'm{len(self.sent)}'


@pytest.fixture
def world(monkeypatch):
    monkeypatch.setenv('APP_BASE_URL', 'https://api.test')
    sent = []

    def install(db):
        for module in (email_router, sequences, triggers, branching, contact_rules):
            monkeypatch.setattr(module, 'supabase', db)
            for name, value in (('within_business_hours', lambda a: True), ('todays_allowed_volume', lambda a: 100), ('sent_today_count', lambda a: 0),
                                ('get_ready_provider', lambda a: Provider(sent))):
                if hasattr(module, name):
                    monkeypatch.setattr(module, name, value)
        monkeypatch.setattr(email_router, '_try_acquire_lock', lambda c: True)
        monkeypatch.setattr(email_router, '_release_lock', lambda c: None)
        monkeypatch.setattr(email_router, 'send_limit', lambda a: {})
        monkeypatch.setattr(email_router.sending, 'get_ready_provider', lambda a: Provider(sent))
        monkeypatch.setattr(email_router.company_mail, 'record_server_mail', lambda *a, **k: None)
        email_router._provider_backoff_until.clear()
        return db
    install.sent = sent
    return install


def account(days=14, **more):
    return {'id': 'acc', 'provider': 'smtp', 'from_email': 'me@x.test', 'from_name': 'Me', **({} if days is None else {'days_between': days}), **more}


def person(email, cid=None):
    return {'id': cid or email, 'email': email, 'first_name': 'A', 'account_id': 'acc'}


def campaign_db(people, days=14, own=None, **kw):
    c = {'id': 'c1', 'account_id': 'acc', 'name': 'C', 'status': 'sending', 'subject': 'S', 'body_html': BODY, 'email_accounts': account(days), 'days_between': own}
    rows = [{'id': f'r{i}', 'campaign_id': 'c1', 'status': 'pending', 'wait_until': None, 'email_contacts': person(p)} for i, p in enumerate(people)]
    return DB(email_campaigns=[c], email_campaign_recipients=rows, **kw)


# ───────────── campaigns ─────────────

def test_the_waiting_do_not_stand_in_front_of_the_others_and_the_campaign_is_not_finished(world):
    waiting = [f'w{i}@x.test' for i in range(250)]                      # more than one look of 100
    db = world(campaign_db(waiting + ['free@x.test'], contacted={w: [('sequence:s', ago(days=2))] for w in waiting}))
    assert email_router._send_one_batch('c1')['sent'] == 1 and world.sent == ['free@x.test']
    rows = db.data['email_campaign_recipients']
    assert sum(r['status'] == 'pending' and r['wait_until'] is not None for r in rows) == 250
    out = email_router._send_one_batch('c1')
    assert out == {'skipped': 'everyone_waiting', 'waiting': 250} and db.data['email_campaigns'][0]['status'] == 'sending'


def test_they_get_it_once_the_days_are_over(world):
    db = world(campaign_db(['a@x.test'], contacted={'a@x.test': [('trigger:t', ago(days=3))]}))
    assert email_router._send_one_batch('c1')['skipped'] == 'everyone_waiting'
    row = db.data['email_campaign_recipients'][0]
    assert contact_rules._when(row['wait_until']) <= datetime.now(timezone.utc) + contact_rules.RECHECK + timedelta(minutes=1)      # looked at again soon
    db.data['email_campaigns'][0]['days_between'] = 2                     # the person changes their mind
    row['wait_until'] = ago(minutes=1)
    assert email_router._send_one_batch('c1')['sent'] == 1
    assert email_router._send_one_batch('c1') == {'skipped': 'no_pending_recipients', 'campaign_marked_done': True}


@pytest.mark.parametrize('account_days, own, goes', [(14, None, False), (14, 0, True), (0, None, True), (0, 7, False), (2, None, True), (None, 14, True)])
def test_the_number_is_the_campaigns_own_else_the_mailboxs_and_nothing_before_the_sql(world, account_days, own, goes):
    db = world(campaign_db(['A@x.test'], days=account_days, own=own, contacted={'a@x.test': [('sequence:s', ago(days=3))]}))
    email_router._send_one_batch('c1')
    assert world.sent == (['A@x.test'] if goes else [])
    if account_days is None:
        assert db.asked == [] and email_router._send_one_batch('c1')['campaign_marked_done']


def test_no_answer_means_wait_a_little_not_send(world):
    db = world(campaign_db(['a@x.test']))
    db.broken = True
    assert email_router._send_one_batch('c1')['skipped'] == 'everyone_waiting' and world.sent == []
    assert contact_rules._when(db.data['email_campaign_recipients'][0]['wait_until']) < datetime.now(timezone.utc) + timedelta(minutes=12)


def test_the_latest_of_several_emails_counts(world):
    db = world(DB(contacted={'a@x.test': [('sequence:s', ago(days=9)), ('crm', ago(days=1)), ('trigger:t', ago(days=5))]}))
    until = contact_rules.waiting(account(), 'campaign:c', 14, ['A@x.test '], NOW)['a@x.test']
    assert until == NOW - timedelta(days=1) + timedelta(days=14) and len(db.asked) == 1


# ───────────── follow-ups ─────────────

def followup_db(contacted, transactional=False, people=('a@x.test', 'b@x.test'), done=()):
    c = {'id': 'c1', 'account_id': 'acc', 'days_between': None, 'email_accounts': account()}
    rows = [{'id': f'r{i}', 'campaign_id': 'c1', 'status': 'sent', 'sent_at': ago(days=2), 'opened_at': None, 'clicked_at': None, 'email_contacts': person(p)} for i, p in enumerate(people)]
    return DB(contacted=contacted, email_campaign_recipients=rows, campaign_followup_sends=[{'followup_id': 'f1', 'recipient_id': d} for d in done],
              campaign_followups=[{'id': 'f1', 'is_active': True, 'condition': 'not_opened', 'wait_hours': 24, 'subject': 'S', 'body_html': BODY, 'is_transactional': transactional, 'email_campaigns': c}])


def test_a_follow_up_is_not_held_by_its_own_campaign_but_is_by_another_flow(world):
    db = world(followup_db({'a@x.test': [('campaign:c1', ago(days=2))], 'b@x.test': [('campaign:c1', ago(days=2)), ('campaign:c2', ago(days=1))]}))
    assert branching.process_due_followups()['waiting'] == 1 and world.sent == ['a@x.test']
    assert [s['recipient_id'] for s in db.data['campaign_followup_sends']] == ['r0']        # the other one is not recorded: a later run tries again
    db.contacted.clear()
    branching.process_due_followups()
    assert world.sent == ['a@x.test', 'b@x.test']


def test_people_already_done_do_not_use_up_the_limit(world):
    people = [f'p{i}@x.test' for i in range(6)]
    world(followup_db({}, people=people, done=[f'r{i}' for i in range(5)]))
    branching.process_due_followups(limit=3)
    assert world.sent == ['p5@x.test']


def test_a_receipt_never_waits(world):
    db = world(followup_db({'a@x.test': [('campaign:c2', ago(hours=1))]}, transactional=True, people=['a@x.test']))
    branching.process_due_followups()
    assert world.sent == ['a@x.test'] and db.asked == []


# ───────────── sequences ─────────────

def sequence_db(contacted, days_between=None, transactional=False):
    steps = [{'id': f's{i}', 'sequence_id': 'q', 'step_order': i, 'delay_hours': 24, 'subject': 'S', 'body_html': BODY, 'is_transactional': transactional} for i in (0, 1)]
    enr = [{'id': f'e{i}', 'sequence_id': 'q', 'status': 'active', 'current_step': 1, 'next_send_at': ago(hours=1), 'email_contacts': person(p)} for i, p in enumerate(('a@x.test', 'b@x.test'))]
    return DB(contacted=contacted, email_sequences=[{'id': 'q', 'status': 'active', 'days_between': days_between, 'email_accounts': account()}],
              email_sequence_steps=steps, email_sequence_enrollments=enr)


def test_a_sequence_goes_on_with_its_own_steps_and_waits_for_other_flows(world):
    db = world(sequence_db({'a@x.test': [('sequence:q', ago(days=1))], 'b@x.test': [('campaign:c', ago(days=1))]}))
    out = sequences.process_due_sequence_steps()
    assert world.sent == ['a@x.test'] and out['waiting'] == 1 and len(db.asked) == 1
    held = db.data['email_sequence_enrollments'][1]
    assert held['status'] == 'active' and held['current_step'] == 1 and contact_rules._when(held['next_send_at']) > NOW


@pytest.mark.parametrize('kw', [{'days_between': 0}, {'transactional': True}])
def test_a_sequence_with_no_wait_or_a_transactional_step_goes_out(world, kw):
    world(sequence_db({'a@x.test': [('campaign:c', ago(days=1))]}, **kw))
    sequences.process_due_sequence_steps()
    assert len(world.sent) == 2


# ───────────── triggers ─────────────

def trigger_db(event_key='webinar', days_between=None, created=None, contacted_days=1, transactional=False):
    t = {'id': 't', 'account_id': 'acc', 'name': 'T', 'event_key': event_key, 'is_active': True, 'action_type': 'send_email', 'subject': 'S', 'body_html': BODY, 'delay_minutes': 0,
         'is_transactional': transactional, 'days_between': days_between, 'email_accounts': account()}
    return DB(contacted={'a@x.test': [('campaign:c', ago(days=contacted_days))]}, email_contacts=[person('a@x.test')],
              email_trigger_events=[{'id': 'e', 'trigger_id': 't', 'status': 'pending', 'contact_email': 'a@x.test', 'payload': {}, 'scheduled_for': ago(minutes=1),
                                     'created_at': created or ago(minutes=5), 'email_triggers': t}])


@pytest.fixture
def known_contact(monkeypatch):
    monkeypatch.setattr(triggers, 'get_or_create_contact', lambda account_id, email: person(email))


def test_a_trigger_waits_when_its_turn_comes_in_time(world, known_contact):
    db = world(trigger_db(contacted_days=12.5))
    assert triggers.process_due_trigger_events()['waiting'] == 1
    event = db.data['email_trigger_events'][0]
    assert event['status'] == 'pending' and contact_rules._when(event['scheduled_for']) > NOW and world.sent == []


def test_a_trigger_whose_moment_would_be_over_is_dropped_and_says_so(world, known_contact):
    db = world(trigger_db(contacted_days=1))
    assert triggers.process_due_trigger_events()['skipped_too_late'] == 1
    assert db.data['email_trigger_events'][0]['status'] == 'skipped_too_late' and world.sent == []


@pytest.mark.parametrize('kw, goes', [({'event_key': 'purchase'}, True), ({'event_key': 'Signup'}, True), ({'event_key': 'purchase', 'days_between': 14}, False),
                                      ({'days_between': 0}, True), ({'transactional': True}, True), ({}, False)])
def test_an_answer_to_something_the_person_did_goes_at_once_unless_days_were_chosen(world, known_contact, kw, goes):
    world(trigger_db(**kw))
    triggers.process_due_trigger_events()
    assert bool(world.sent) is goes
