"""WhatsApp and call steps of a sequence that runs on the PC (websites-api raptor/email/pc_steps.py)."""
import uuid

import pytest
from fastapi import HTTPException

from tests.test_email_contact_rules import Query, Result, world  # noqa: F401
from tests.test_email_mixed_sequences import AGREED, DB, WHO, phone  # noqa: F401
from raptor.email import mixed, pc_steps

ME, ACC = 'u1', str(uuid.uuid4())
WA = {'channel': 'whatsapp', 'email': 'a@x.test', 'since': '2027-01-01T00:00:00+00:00', 'sequence': 'S', 'wa_account_id': ACC, 'wa_template': 'hello', 'wa_language': 'en', 'wa_uses_name': True}


@pytest.fixture
def pc(monkeypatch, phone):  # noqa: F811
    """-> use(person changes, agreed entry, owner): puts the database in place. phone = what the WhatsApp stand-in sent."""
    def use(person=None, entry=AGREED, owner=ME):
        db = DB(wa_contact=entry, whatsapp_accounts=[{'id': ACC, 'owner_id': owner, 'phone_number_id': 'p', 'encrypted_access_token': 'x'}], pc_sequence_steps=[])
        old, db.task = db.rpc, {'task': 't1', 'done': False}

        def rpc(name, args):
            data = {'pc_sequence_people': lambda: [{**WHO, 'email': p['email'], **(person or {})} for p in args['p_people']], 'pc_sequence_call': lambda: db.task}.get(name)
            if not data:
                return old(name, args)
            db.calls.append((name, args))
            return type('R', (), {'execute': staticmethod(lambda: type('D', (), {'data': data()}))})()
        db.rpc, db.table = rpc, lambda name: Table(db, name)
        phone(db)
        monkeypatch.setattr(pc_steps, 'supabase', db)
        return db
    return use


class Table(Query):
    def delete(self): self.op = 'delete'; return self

    def execute(self):
        if self.op != 'delete':
            return super().execute()
        rows = self.db.data[self.name]
        rows[:] = [r for r in rows if not all(f(r) for f in self.filters)]
        return Result([])


def ask(ref=None, **change):
    return pc_steps.do_step({**WA, 'ref': ref or str(uuid.uuid4()), **change}, ME)


def test_a_message_goes_out_once_however_often_it_is_asked_for(pc, phone):  # noqa: F811
    db, ref = pc(), str(uuid.uuid4())
    assert ask(ref) == {'state': 'sent', 'note': 'hello'} == ask(ref)
    assert phone.wa == [('919876543210', 'hello', 'en', ['Asha'])] and len(db.data['pc_sequence_steps']) == 1
    db.data['pc_sequence_steps'][0]['status'] = 'sending'                       # the server was stopped half-way: not known, so never again
    assert ask(ref)['state'] == 'failed' and len(phone.wa) == 1


@pytest.mark.parametrize('person, entry, owner, state, words', [
    ({'contact': None}, AGREED, ME, 'skipped', 'Not a contact'), ({'phone': None}, AGREED, ME, 'skipped', 'No phone'), ({}, None, ME, 'skipped', 'Not on your'),
    ({}, {**AGREED, 'agreed': False}, ME, 'skipped', 'Has not agreed'), ({}, {**AGREED, 'stopped': True}, ME, 'skipped', 'Asked not'),
    ({}, AGREED, 'somebody', 'skipped', 'no longer connected'), ({'answered': 'whatsapp'}, AGREED, ME, 'answered', 'whatsapp')])
def test_who_gets_no_message(pc, phone, person, entry, owner, state, words):  # noqa: F811
    db = pc(person, entry, owner)
    out = ask()
    assert out['state'] == state and words in out['note'] and not phone.wa and not db.data['pc_sequence_steps']


def test_too_late_in_the_day_waits(pc, phone, monkeypatch):  # noqa: F811
    db = pc()
    monkeypatch.setattr(mixed, 'wa_can_send_now', lambda a, now: False)
    assert ask()['state'] == 'later' and not phone.wa and not db.data['pc_sequence_steps']


def test_a_refusal_is_told_and_a_short_trouble_is_tried_again(pc, phone):  # noqa: F811
    db = pc()
    phone.P.error = RuntimeError('template does not exist')
    assert ask()['state'] == 'failed' and db.data['pc_sequence_steps'][0]['status'] == 'failed'
    import httpx
    phone.P.error = httpx.ConnectError('away')
    ref = str(uuid.uuid4())
    assert ask(ref)['state'] == 'later'
    phone.P.error = None
    assert ask(ref)['state'] == 'sent'


def test_a_sequence_that_decides_itself_goes_on_after_an_answer(pc):
    pc({'answered': 'email'})
    assert ask()['state'] == 'answered' and ask(ignore_answers=True)['state'] == 'sent'


def test_a_call_waits_until_it_is_ticked_off(pc):
    db, ref = pc(), str(uuid.uuid4())
    assert ask(ref, channel='call', call_note='Ask about the demo')['state'] == 'waiting'
    asked = db.calls[-1][1]
    assert asked['p_title'] == 'Call Asha Rao (Acme)' and 'Ask about the demo' in asked['p_notes'] and asked['p_user'] == ME and asked['p_ref'] == ref
    db.task['done'] = True
    assert ask(ref, channel='call')['state'] == 'done'
    db.task = None
    assert ask(channel='call')['state'] == 'skipped'


def test_who_answered(pc):
    pc({'answered': 'email'})
    assert pc_steps.answers({'people': [{'email': 'A@x.test', 'since': '2027-01-01'}]}, ME) == {'answered': [{'email': 'a@x.test', 'by': 'email'}]}
    assert pc_steps.answers({'people': []}, ME) == {'answered': []}


@pytest.mark.parametrize('change', [{'ref': 'x'}, {'channel': 'sms'}, {'email': 'nobody'}, {'since': 'yesterday'}])
def test_nonsense_is_refused(pc, change):
    pc()
    with pytest.raises(HTTPException):
        ask(**{'ref': str(uuid.uuid4()), **change})
