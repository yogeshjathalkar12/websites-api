"""tests/test_whatsapp_inbox.py: what an incoming WhatsApp message becomes (raptor/whatsapp/inbox.py and the webhook around it).
The recording itself is SQL, tested on a real Postgres (the Raptor repository, tests/test_whatsapp_daily_sql.py). Here: no network, no database."""
import asyncio
import json
from datetime import date, datetime, timedelta, timezone

import pytest
from fastapi import BackgroundTasks, HTTPException

from tests.test_reach_and_optouts import Req, signed
from tests.test_whatsapp_crm_dispatch import ACCOUNT, FakeDB, Query, Result
from raptor.whatsapp import inbox, router as wa

THURSDAY = date(2026, 12, 31)


class Chain(Query):
    def in_(self, col, vals):
        self.filters.append(lambda r: r.get(col) in vals)
        return self

    def order(self, col, desc=False, **k):
        self._order, self._desc = col, desc
        return self

    def single(self):
        self._single = True
        return self

    def execute(self):
        out = super().execute()
        if getattr(self, '_desc', False):
            out.data = sorted((dict(r) for r in self.db.tables.get(self.name, []) if all(f(r) for f in self.filters)), key=lambda r: r.get(self._order) or '', reverse=True)[:self._limit]
        if getattr(self, '_single', False):
            out.data = out.data[0]
        return out


class Bucket:
    def __init__(self):
        self.files = {}

    def from_(self, name):
        assert name == 'whatsapp-media'
        return self

    def upload(self, path, body, options):
        self.files[path] = (body, options['content-type'])

    def create_signed_url(self, path, seconds, options=None):
        return {'signedURL': f'https://files.test/{path}?for={seconds}&dl={(options or {}).get("download", "")}'}


class DB(FakeDB):
    """The database after the file was run: wa_message answers, and everything asked is written down."""
    def __init__(self, sees=(), **tables):
        super().__init__(**tables)
        self.calls, self.sees, self.seen_ids, self.storage = [], set(sees), set(), Bucket()

    def table(self, name):
        return Chain(self, name)

    def rpc(self, name, args=None):
        self.calls.append((name, args))
        answer = None
        if name == 'wa_message':
            twice = args['p_message_id'] in self.seen_ids
            self.seen_ids.add(args['p_message_id'])
            answer = {'duplicate': True} if twice else {'duplicate': False, 'conversation_id': 'c1', 'event_id': 'e1', 'contact_id': 'k1', 'asks': args['p_direction'] == 'inbound'}
        if name == 'wa_user_can_see':
            answer = (args['p_user'], args['p_conversation']) in self.sees
        return type('Q', (), {'execute': lambda _s: Result(answer)})()

    def named(self, name):
        return [a for n, a in self.calls if n == name]


class Meta:
    def __init__(self):
        self.sent = []

    def send_text(self, to, text):
        self.sent.append((to, text))
        return 'wamid.out'


@pytest.fixture
def env(monkeypatch):
    db = DB(sees={('mate', 'c1')}, whatsapp_accounts=[{**ACCOUNT, 'label': 'VXL Paints'}], whatsapp_triggers=[], whatsapp_flows=[], whatsapp_flow_sessions=[], whatsapp_events=[], whatsapp_suppressions=[],
            whatsapp_conversations=[{'id': 'c1', 'account_id': 'acct-1', 'contact_phone': '2348031234567', 'status': 'waiting', 'crm_contact_id': 'k1',
                                     'last_inbound_at': datetime.now(timezone.utc).isoformat()}], contacts=[{'id': 'k1', 'name': 'Ada Obi'}])
    meta = Meta()
    monkeypatch.setattr(wa, 'supabase', db)
    monkeypatch.setattr(wa, 'META_APP_SECRET', 'server-secret')
    monkeypatch.setattr(wa, '_decrypted_provider', lambda account: meta)
    monkeypatch.setattr(wa.key_vault, 'decrypt_key', lambda sealed: 'token')
    monkeypatch.setattr(wa.flow_engine, 'get_active_session', lambda *a: None)
    monkeypatch.setattr(wa.flow_engine, 'find_flow_for_keyword', lambda *a: None)
    wa._send_now_times.clear(), wa._suggest_times.clear()
    db.meta = meta
    return db


def arrive(value, field='messages'):
    body = json.dumps({'entry': [{'id': 'w', 'changes': [{'field': field, 'value': {'metadata': {'phone_number_id': 'pn', 'display_phone_number': '+234 700 000 0000'}, **value}}]}]}).encode()
    later = BackgroundTasks()
    asyncio.run(wa.inbound_webhook(Req(body), signed(body, 'server-secret'), later))
    return later


def text(words, mid='wamid.1', **more):
    return {'from': '2348031234567', 'id': mid, 'timestamp': '1798700000', 'type': 'text', 'text': {'body': words}, **more}


def test_a_message_is_recorded_and_somebody_is_told_once(env):
    value = {'contacts': [{'wa_id': '2348031234567', 'profile': {'name': 'Ada'}}], 'messages': [text('Price for 200 litres?')]}
    arrive(value)
    arrive(value)                                                       # Meta sends it again
    first = env.named('wa_message')[0]
    assert (first['p_phone'], first['p_text'], first['p_name'], first['p_message_id'], first['p_quiet']) == ('2348031234567', 'Price for 200 litres?', 'Ada', 'wamid.1', False)
    assert first['p_at'].startswith('2026-12-31')
    assert env.named('wa_needs_person') == [{'p_conversation': 'c1'}]


def test_a_keyword_still_answers_and_a_broken_one_still_reaches_a_person(env, monkeypatch):
    env.tables['whatsapp_triggers'] = [{'account_id': 'acct-1', 'is_active': True, 'keyword': 'hours', 'reply_text': 'We open at 9.'}]
    arrive({'messages': [text('Hours?')]})
    assert env.meta.sent == [('2348031234567', 'We open at 9.')] and env.tables['whatsapp_conversations'][0]['status'] == 'bot'
    monkeypatch.setattr(wa.flow_engine, 'find_flow_for_keyword', lambda *a: (_ for _ in ()).throw(RuntimeError('down')))
    arrive({'messages': [text('Hello', 'wamid.2')]})
    assert len(env.named('wa_needs_person')) == 2                       # the database tells nobody when the chat is no longer waiting


def test_stop_ends_it_without_an_alert(env):
    arrive({'messages': [text('STOP')]})
    assert env.tables['whatsapp_suppressions'][0]['phone'] == '2348031234567' and not env.named('wa_needs_person')
    assert env.tables['whatsapp_conversations'][0]['status'] == 'resolved'


@pytest.mark.parametrize('message,kind,words,media', [
    ({'type': 'image', 'image': {'id': 'M1', 'mime_type': 'image/jpeg', 'caption': 'The leak'}}, 'image', 'The leak', {'id': 'M1', 'mime': 'image/jpeg'}),
    ({'type': 'audio', 'audio': {'id': 'M2', 'mime_type': 'audio/ogg; codecs=opus', 'voice': True}}, 'audio', '', {'id': 'M2', 'mime': 'audio/ogg', 'voice': True}),
    ({'type': 'document', 'document': {'id': 'M3', 'mime_type': 'application/pdf', 'filename': 'order.pdf'}}, 'document', 'order.pdf', {'id': 'M3', 'mime': 'application/pdf', 'name': 'order.pdf'}),
    ({'type': 'location', 'location': {'latitude': 6.5, 'longitude': 3.3, 'name': 'Site B', 'address': 'Ikeja'}}, 'location', 'Site B, Ikeja, 6.5,3.3', None),
    ({'type': 'contacts', 'contacts': [{'name': {'formatted_name': 'Bola'}, 'phones': [{'phone': '+234 1'}]}]}, 'contacts', 'Bola +234 1', None),
    ({'type': 'button', 'button': {'text': 'Yes please', 'payload': 'yes'}}, 'button', 'Yes please', None),
    ({'type': 'interactive', 'interactive': {'type': 'button_reply', 'button_reply': {'id': 'opt_price', 'title': 'Prices'}}}, 'interactive', 'Prices', None),
    ({'type': 'unsupported'}, 'unsupported', '', None),
])
def test_every_kind_of_message_is_readable(message, kind, words, media):
    m = inbox.read_message({'from': '234', 'id': 'x', 'timestamp': '1', **message})
    assert (m['type'], m['text'], m['media']) == (kind, words, media)
    if kind == 'interactive':
        assert m['key'] == 'opt_price'


def test_a_person_without_a_number_and_things_that_are_no_message(env):
    assert inbox.read_message({'from_user_id': 'NG.123', 'type': 'text', 'text': {'body': 'Hi'}})['phone'] == 'NG.123'
    for odd in ({'type': 'reaction', 'reaction': {'message_id': 'x'}}, {'type': 'revoke'}, {}):
        assert inbox.read_message(odd) is None
    arrive({'messages': [{'from': '2348031234567', 'id': 'r', 'type': 'reaction', 'reaction': {'emoji': 'ok', 'message_id': 'x'}}]})
    assert env.named('wa_message') and not env.named('wa_needs_person')


def test_an_answer_typed_on_the_phone_and_older_chats(env):
    arrive({'message_echoes': [{'from': '2347000000000', 'to': '2348031234567', 'id': 'E1', 'timestamp': '1', 'type': 'text', 'text': {'body': 'On my way'}}]}, 'smb_message_echoes')
    assert (env.calls[-1][1]['p_direction'], env.calls[-1][1]['p_text']) == ('outbound', 'On my way')
    old = {'history': [{'metadata': {'phase': 0}, 'threads': [{'id': '2348031234567', 'messages': [
        {'from': '2347000000000', 'id': 'H2', 'timestamp': '200', 'type': 'text', 'text': {'body': 'Yes'}, 'history_context': {'status': 'READ'}},
        {'from': '2348031234567', 'id': 'H1', 'timestamp': '100', 'type': 'text', 'text': {'body': 'Open?'}},
        {'from': '2348031234567', 'id': 'H3', 'timestamp': '150', 'type': 'media_placeholder'}]}]}]}
    later = arrive(old, 'history')
    asyncio.run(later())
    kept = env.named('wa_message')[1:]
    assert [(k['p_message_id'], k['p_direction'], k['p_quiet']) for k in kept] == [('H1', 'inbound', True), ('H2', 'outbound', True)]
    assert not env.named('wa_needs_person')


# ───────────── files ─────────────

class Web:
    def __init__(self, url='https://lookaside.fbsbx.com/x', size=5, status=200, body=b'photo'):
        self.url, self.size, self.status, self.body, self.asked = url, size, status, body, []

    def get(self, url, headers, timeout):
        self.asked.append(url)
        return type('R', (), {'status_code': self.status, 'json': lambda _s: {'url': self.url, 'file_size': self.size}})()

    def stream(self, _method, url, headers, timeout, follow_redirects):
        self.asked.append(url)
        web = self

        class Open:
            status_code = 200
            def __enter__(self): return self
            def __exit__(self, *a): return False
            def iter_bytes(self): return iter([web.body])
        return Open()


def test_a_photo_is_kept_once_and_handed_out_as_a_short_link(env, monkeypatch):
    env.tables['whatsapp_events'] = [{'id': 'e1', 'account_id': 'acct-1', 'conversation_id': 'c1', 'media': {'id': 'M1', 'mime': 'image/jpeg'}}]
    web = Web()
    real = inbox.fetch_file
    monkeypatch.setattr(inbox, 'fetch_file', lambda media_id, token, http=None: real(media_id, token, web))
    out = wa.message_file('e1', 'mate')
    assert out['mime'] == 'image/jpeg' and 'acct-1/c1/e1.jpg?for=600&dl=' in out['url']
    assert env.storage.files == {'acct-1/c1/e1.jpg': (b'photo', 'image/jpeg')}
    wa.message_file('e1', 'u1')
    assert len(web.asked) == 2                                          # not fetched from WhatsApp again
    with pytest.raises(HTTPException) as err:
        wa.message_file('e1', 'stranger')
    assert err.value.status_code == 404


def test_a_web_page_sent_as_a_document_is_only_ever_downloaded(env):
    env.tables['whatsapp_events'] = [{'id': 'e2', 'account_id': 'acct-1', 'conversation_id': 'c1', 'media': {'id': 'M', 'mime': 'text/html', 'name': 'a"b.html'}}]
    inbox_media = inbox.keep_file(env, 'e2', 'token', Web())
    assert env.storage.files['acct-1/c1/e2.bin'][1] == 'application/octet-stream'
    assert inbox.file_link(env, inbox_media)['url'].endswith('dl=a_b.html')


@pytest.mark.parametrize('web', [Web(url='https://evil.test/x'), Web(url='http://lookaside.fbsbx.com/x'), Web(url='https://fbsbx.com.evil.test/x'),
                                 Web(size=30 * 1024 * 1024), Web(status=404), Web(body=b'x' * (26 * 1024 * 1024))])
def test_files_from_elsewhere_or_too_large_are_refused(web):
    with pytest.raises(inbox.FileProblem):
        inbox.fetch_file('M1', 'token', web)


# ───────────── answering ─────────────

def test_a_teammate_answers_a_chat_they_may_see_and_nobody_else(env):
    body = {'account_id': 'acct-1', 'phone': '2348031234567', 'text': 'Hello Ada'}
    assert wa.send_manual_reply(body, 'mate')['ok']
    assert env.meta.sent == [('2348031234567', 'Hello Ada')] and env.tables['whatsapp_events'][0]['sent_by'] == 'mate'
    for who, phone in (('stranger', '2348031234567'), ('mate', '2348099999999')):
        with pytest.raises(HTTPException) as err:
            wa.send_manual_reply({**body, 'phone': phone}, who)
        assert err.value.status_code == 403
        with pytest.raises(HTTPException):
            wa.send_message_now({**body, 'phone': phone}, who)
    assert len(env.meta.sent) == 1


def test_after_24_hours_a_free_text_is_stopped_before_meta(env):
    env.tables['whatsapp_conversations'][0]['last_inbound_at'] = (datetime.now(timezone.utc) - timedelta(hours=25)).isoformat()
    with pytest.raises(HTTPException) as err:
        wa.send_manual_reply({'account_id': 'acct-1', 'phone': '2348031234567', 'text': 'Hi'}, 'u1')
    assert 'template' in err.value.detail and not env.meta.sent


# ───────────── the suggested answer ─────────────

@pytest.mark.parametrize('asked,summary,due,has', [
    ('Good morning. How much for 200 litres of white emulsion? Call me Friday', 'Asks for a price for 200 litres. Wants a call on Friday.', '2027-01-01', "I'll call you on Friday."),
    ('Can you call me tomorrow', 'Wrote to you. Wants a call tomorrow.', '2027-01-01', "I'll call you tomorrow."),
    ('The paint is leaking, I want a refund', 'Has a problem.', '2026-12-31', "I'm sorry"),
    ('When can you deliver 12 drums?', 'Asks about delivery for 12 drums.', '2026-12-31', 'delivery'),
    ('Thanks, noted', 'Nothing they still need an answer to.', None, ''),
])
def test_simple_suggestions_without_any_ai(asked, summary, due, has):
    out = inbox.by_rules(asked, 'Ada Obi', THURSDAY)
    assert out['summary'] == summary and out['due'] == due and has in out['reply']
    assert not out['reply'] or out['reply'].startswith('Hi Ada,')


def test_the_ai_may_not_make_up_numbers():
    talk = [(True, 'Price for 200 litres?')]
    good = json.dumps({'summary': 'Wants a price for 200 litres', 'reply': 'Hi Ada, I will check the price for 200 litres.', 'next_step': 'Send price', 'due': '2027-01-04'})
    assert inbox.check_ai('```json\n' + good + '\n```', talk, THURSDAY)['due'] == '2027-01-04'
    assert inbox.check_ai(good.replace('the price for 200 litres."', 'it: 45,000 naira."'), talk, THURSDAY) is None
    assert inbox.check_ai(good.replace('2027-01-04', '2020-01-01'), talk, THURSDAY)['due'] is None
    for bad in ('', 'Sure!', '[]', '{"reply": 4}', '{"reply": "x"}'):
        assert inbox.check_ai(bad, talk, THURSDAY) is None


def test_suggest_reads_the_chat_and_falls_back(env, monkeypatch):
    from raptor.connections import drafting
    env.tables['whatsapp_events'] = [
        {'id': '1', 'conversation_id': 'c1', 'direction': 'outbound', 'event_type': 'sent', 'body_text': 'Call me for prices', 'created_at': '1'},
        {'id': '2', 'conversation_id': 'c1', 'direction': 'inbound', 'event_type': 'received', 'body_text': 'How much for 5 buckets?', 'created_at': '2'},
        {'id': '3', 'conversation_id': 'c1', 'direction': 'outbound', 'event_type': 'delivered', 'body_text': None, 'created_at': '3'}]
    monkeypatch.setattr(drafting, 'pick_provider', lambda user: (_ for _ in ()).throw(drafting.ConnectorError('no key')))
    out = wa.suggest_answer({'conversation_id': 'c1'}, 'mate')
    assert out['by'] == 'rules' and out['summary'] == 'Asks for a price for 5 buckets.' and out['reply'].startswith('Hi Ada,') and 'key' in out['note']
    asked = {}
    vault = type('V', (), {'get_decrypted_key': staticmethod(lambda *a: 'k')})
    model = type('P', (), {'call_text': staticmethod(lambda _p, _k, _m, prompt, max_tokens: asked.update(prompt=prompt) or '{"summary": "Wants a price", "reply": "It is 900 each."}')})
    monkeypatch.setattr(drafting, 'pick_provider', lambda user: ('google', 'g'))
    monkeypatch.setattr(drafting, '_ai', lambda: (vault, model))
    assert wa.suggest_answer({'conversation_id': 'c1'}, 'mate')['by'] == 'rules'            # 900 was never said
    assert 'THEM: How much for 5 buckets?' in asked['prompt'] and 'US: Call me for prices' in asked['prompt'] and not env.meta.sent
    with pytest.raises(HTTPException):
        wa.suggest_answer({'conversation_id': 'c1'}, 'stranger')


def refused(status, code=None):
    import httpx
    body = {'error': {'message': 'Session has expired', 'code': code}} if code else {}
    return httpx.HTTPStatusError('Client error', request=httpx.Request('POST', 'https://graph.facebook.com/x'), response=httpx.Response(status, json=body))


@pytest.mark.parametrize('status,code,words', [(401, 190, 'access token'), (401, None, 'access token'), (400, 131047, '24 hours'), (400, 131030, 'test number'), (400, 99, '(#99) Session has expired')])
def test_a_refusal_by_meta_is_given_its_own_reason(status, code, words):
    said = wa._meta_error_text(refused(status, code))
    assert words in said
    assert code == 131047 or '24 hours' not in said


class Accounts:
    """whatsapp_accounts with one row, and what was written to it."""
    def __init__(self):
        self.saved = []

    def table(self, name):
        db = self

        class Q:
            def select(self, *a): return self
            def eq(self, *a): return self
            def limit(self, n): return self
            def update(self, values): db.saved.append(values); return self
            def execute(self): return Result([{'id': 'a1', 'owner_id': 'u1', 'phone_number_id': '123'}])
        return Q()


def test_a_new_token_is_saved_only_when_meta_accepts_it(monkeypatch):
    db = Accounts()
    monkeypatch.setattr(wa, 'supabase', db)
    monkeypatch.setattr(wa.key_vault, 'encrypt_key', lambda t: 'sealed')
    asked = []
    monkeypatch.setattr(wa, '_prove_number', lambda number, token: asked.append((number, token)))
    token = 'x' * 40
    assert wa.save_access_token('a1', {'access_token': f' {token} '}, user_id='u1') == {'saved': True}
    assert asked == [('123', token)] and db.saved == [{'encrypted_access_token': 'sealed'}]

    def no(number, token):
        raise HTTPException(status_code=400, detail='no')
    monkeypatch.setattr(wa, '_prove_number', no)
    for user, given in (('u1', token), ('u2', token), ('u1', 'short')):
        with pytest.raises(HTTPException):
            wa.save_access_token('a1', {'access_token': given}, user_id=user)
    assert len(db.saved) == 1
