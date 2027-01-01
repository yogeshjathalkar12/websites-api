"""tests/test_whatsapp_template_media.py: the picture, video or document of a template (raptor/whatsapp/template_media.py) in every way a template
is sent. No network and no database: a pretend storage, a pretend Meta and the in-memory tables of the neighbouring tests."""
import uuid
from datetime import datetime, timezone

import httpx
import pytest
from fastapi import HTTPException

from tests.test_whatsapp_crm_dispatch import ACCOUNT, FakeDB  # noqa: E402,I001  (sets the encryption keys first)
from raptor.whatsapp import providers, router as wa, template_media as tm  # noqa: E402

ME = str(uuid.uuid4())
JPG, PDF = b'\xff\xd8\xff' + b'x' * 50, b'%PDF-1.7 ...'
NOW = datetime(2026, 12, 25, 12, tzinfo=timezone.utc)


def note(**more):
    return {'kind': 'image', 'path': f'{ME}/{uuid.uuid4()}/offer.jpg', 'name': 'offer.jpg', 'mime': 'image/jpeg', 'size': 53, **more}


class Storage:
    def __init__(self):
        self.files, self.fail, self.reads = {}, None, 0

    def from_(self, bucket):
        assert bucket == tm.BUCKET
        return self

    def download(self, path):
        self.reads += 1
        if self.fail:
            raise self.fail
        if path not in self.files:
            raise RuntimeError('Object not found')
        return self.files[path]


class Meta:
    def __init__(self):
        self.sent, self.uploads, self.refuse = [], [], None

    def upload_media(self, name, mime, body):
        if self.refuse:
            raise self.refuse
        self.uploads.append((name, mime, len(body)))
        return f'media-{len(self.uploads)}'

    def send_template(self, to, name, language, params, header=None):
        self.sent.append((to, name, params, header))
        return 'wamid.1'


def refusal(code):
    request = httpx.Request('POST', 'https://graph.facebook.com/x')
    return httpx.HTTPStatusError('no', request=request, response=httpx.Response(code, json={'error': {'message': 'Media type not allowed'}}, request=request))


@pytest.fixture
def env(monkeypatch):
    account = {**ACCOUNT, 'owner_id': ME, 'business_hours_start': 0, 'business_hours_end': 24}
    db = FakeDB(whatsapp_accounts=[account], whatsapp_suppressions=[], whatsapp_events=[])
    db.storage, db.meta, db.account = Storage(), Meta(), account
    monkeypatch.setattr(wa, 'supabase', db)
    monkeypatch.setattr(wa, '_decrypted_provider', lambda a: db.meta)
    for name, value in (('_crm_contact_id_for', lambda *a: None), ('_touch_conversation', lambda *a, **k: 'c1'), ('_log_interaction', lambda *a, **k: None),
                        ('todays_allowed_volume', lambda a: 100), ('_already_sent_today', lambda a: 0), ('_within_local_hours', lambda *a: True)):
        monkeypatch.setattr(wa, name, value)
    wa._send_now_times.clear()
    tm._ids.clear()
    return db


def now(db, media, template='offer'):
    return wa.send_message_now({'account_id': db.account['id'], 'phone': '919876543210', 'template': {'name': template, 'language': 'en_US', 'params': ['Asha'], 'media': media}}, user_id=ME)


def test_what_goes_to_meta(monkeypatch):
    calls = []

    def post(url, **kw):
        calls.append((url, kw))
        return httpx.Response(200, json={'id': 'm9', 'messages': [{'id': 'wamid.9'}]}, request=httpx.Request('POST', url))
    monkeypatch.setattr(providers.httpx, 'post', post)
    meta = providers.MetaCloudProvider('111', 'secret')
    assert meta.upload_media('offer.jpg', 'image/jpeg', JPG) == 'm9'
    url, kw = calls[0]
    assert url.endswith('/111/media') and kw['data'] == {'messaging_product': 'whatsapp', 'type': 'image/jpeg'} and kw['files']['file'] == ('offer.jpg', JPG, 'image/jpeg')
    assert 'Content-Type' not in kw['headers']                       # httpx writes the form's own
    head = {'type': 'header', 'parameters': [{'type': 'image', 'image': {'id': 'm9'}}]}
    meta.send_template('91', 'offer', 'en_US', ['Asha'], header=head)
    assert calls[1][1]['json']['template']['components'] == [head, {'type': 'body', 'parameters': [{'type': 'text', 'text': 'Asha'}]}]
    meta.send_template('91', 'plain', 'en_US', [])
    assert calls[2][1]['json']['template']['components'] == []       # as before


def test_one_message_with_a_picture_and_the_file_is_handed_over_once(env):
    media = note()
    env.storage.files[media['path']] = JPG
    now(env, media), now(env, media)
    assert len(env.meta.uploads) == 1 and env.storage.reads == 1
    assert env.meta.sent[0][3] == {'type': 'header', 'parameters': [{'type': 'image', 'image': {'id': 'media-1'}}]} == env.meta.sent[1][3]
    assert env.tables['whatsapp_events'][0]['body_text'] == '[Template: offer] Asha (with a picture)'


def test_a_document_keeps_its_name(env):
    media = note(kind='document', mime='application/pdf', name='Price list.pdf', path=f'{ME}/{uuid.uuid4()}/Price list.pdf')
    env.storage.files[media['path']] = PDF
    now(env, media)
    assert env.meta.sent[0][3]['parameters'] == [{'type': 'document', 'document': {'id': 'media-1', 'filename': 'Price list.pdf'}}]


@pytest.mark.parametrize('media,body,words', [
    (note(path=f'{uuid.uuid4()}/{uuid.uuid4()}/a.jpg'), JPG, 'you added yourself'), (note(path=f'{ME}/../a.jpg'), JPG, 'cannot be sent'),
    (note(mime='text/html'), JPG, 'cannot be sent'), (note(kind='video'), JPG, 'cannot be sent'), ('x', JPG, 'cannot be sent'),
    (note(), b'<html>', 'not a real'), (note(), JPG + b'x' * (5 * 1024 * 1024), 'larger than 5 MB'), (note(), None, 'no longer there')],
    ids=['somebody else', 'odd path', 'web page', 'wrong kind', 'no note', 'not a picture', 'too big', 'gone'])
def test_a_file_that_cannot_be_used_stops_the_message(env, media, body, words):
    if body and isinstance(media, dict):
        env.storage.files[media['path']] = body
    with pytest.raises(HTTPException) as err:
        now(env, media)
    assert err.value.status_code == 400 and words in err.value.detail
    assert env.meta.sent == []


def crm_row(media):
    return {'deal_id': 'd1', 'owner_id': ME, 'account_id': ACCOUNT['id'], 'status': 'pending', 'to_phone': '919876543210', 'template_name': 'offer', 'params': [],
            'attempts': 0, 'created_at': '2026-12-25', 'header_media': media}


def test_the_crm_waits_after_a_network_problem_and_gives_up_when_meta_refuses(env):
    media = note()
    env.storage.files[media['path']] = JPG
    env.tables['deal_whatsapp'] = [crm_row(media)]
    row = env.tables['deal_whatsapp'][0]
    env.meta.refuse = httpx.ConnectError('down')
    assert wa._dispatch_crm_whatsapp(ME, now=NOW)['waiting'] == 1 and row['status'] == 'pending'
    env.meta.refuse = None
    assert wa._dispatch_crm_whatsapp(ME, now=NOW)['sent'] == 1 and env.meta.sent[0][3]['parameters'][0]['image'] == {'id': 'media-1'}
    tm._ids.clear()
    env.tables['deal_whatsapp'] = [crm_row(media)]
    env.meta.refuse = refusal(400)
    assert wa._dispatch_crm_whatsapp(ME, now=NOW)['failed'] == 1
    assert 'Media type not allowed' in env.tables['deal_whatsapp'][0]['error'] and len(env.meta.sent) == 1


def test_a_broadcast_without_its_file_reaches_nobody_and_says_why(env, monkeypatch):
    media = note()
    broadcast = {'id': 'b1', 'name': 'B', 'status': 'draft', 'account_id': ACCOUNT['id'], 'template_name': 'offer', 'header_media': media, 'whatsapp_accounts': env.account}
    env.tables['whatsapp_broadcasts'] = [broadcast]
    env.tables['whatsapp_broadcast_recipients'] = [{'id': f'r{i}', 'broadcast_id': 'b1', 'status': 'pending', 'whatsapp_contacts': {'phone': f'91987654321{i}'}} for i in range(2)]
    query = type(env.table('x'))

    def single(self):
        rows = query.execute(self).data
        self.execute = lambda: type('R', (), {'data': rows[0] if rows else None})()
        return self
    monkeypatch.setattr(query, 'single', single, raising=False)
    monkeypatch.setattr(wa, '_try_acquire_lock', lambda *a: True)
    monkeypatch.setattr(wa, '_release_lock', lambda *a: None)
    monkeypatch.setattr(wa, '_ensure_broadcast_audience', lambda b: True)
    monkeypatch.setattr(wa, 'all_rows', lambda q: [])
    with pytest.raises(HTTPException) as err:
        wa.trigger_broadcast('b1', user_id=ME)
    assert 'no longer there' in err.value.detail and env.meta.sent == []
    assert {r['status'] for r in env.tables['whatsapp_broadcast_recipients']} == {'pending'}
    env.storage.files[media['path']] = JPG
    assert wa.trigger_broadcast('b1', user_id=ME)['sent'] == 2
    assert len(env.meta.uploads) == 1 and all(s[3] for s in env.meta.sent)


def test_a_sequence_step_sends_its_file(env, monkeypatch):
    media = note()
    seq = {'id': 's1', 'name': 'n', 'status': 'active', 'whatsapp_accounts': env.account}
    monkeypatch.setattr(type(env.table('x')), 'lte', lambda self, *a: self, raising=False)
    monkeypatch.setattr(type(env.table('x')), 'in_', lambda self, col, vals: (self.filters.append(lambda r: r.get(col) in vals), self)[1], raising=False)
    monkeypatch.setattr(type(env.table('x')), 'gte', lambda self, *a: self, raising=False)
    env.tables['whatsapp_sequence_steps'] = [{'sequence_id': 's1', 'template_name': 't', 'delay_hours': 0, 'step_order': 0, 'header_media': media}]

    def run():
        env.tables['whatsapp_sequence_enrollments'] = [{'id': 'e1', 'status': 'active', 'current_step': 0, 'next_send_at': '2026-12-01', 'created_at': '2026-11-30', 'whatsapp_sequences': seq,
                                                        'whatsapp_contacts': {'phone': '919876543210'}}]
        return wa._advance_due_enrollments(NOW), env.tables['whatsapp_sequence_enrollments'][0]
    env.storage.fail = OSError('network')
    out, row = run()
    assert out['failed'] == 1 and row['status'] == 'active' and row['current_step'] == 0         # tried again later
    env.storage.fail = None
    out, row = run()
    assert out['failed'] == 1 and row['status'] == 'stopped'                                    # the file is gone: waiting does not help
    env.storage.files[media['path']] = JPG
    out, row = run()
    assert out['sent'] == 1 and env.meta.sent[0][3]
