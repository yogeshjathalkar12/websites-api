"""GET /whatsapp/accounts/{id}/templates: what the forms are told about Meta's templates; a paused broadcast; the first name in a sequence."""
from raptor.whatsapp import providers, router as wa
from raptor.whatsapp.providers import read_template
from tests.test_reach_and_optouts import ACCOUNT, wa_db


def test_what_a_template_needs():
    t = read_template({'name': 'offer', 'language': 'en', 'category': 'MARKETING', 'status': 'APPROVED', 'components': [
        {'type': 'HEADER', 'format': 'IMAGE'}, {'type': 'BODY', 'text': 'Hi {{1}}, see {{ 1 }} and {{2}}'}, {'type': 'FOOTER', 'text': 'x'}]})
    assert (t['variables'], t['file'], t['special']) == (2, 'image', False)
    assert read_template({'name': 'a', 'components': [{'type': 'HEADER', 'format': 'TEXT', 'text': 'Dear {{1}}'}]})['special'] is True
    assert read_template({'name': 'a', 'components': [{'type': 'BUTTONS', 'buttons': [{'type': 'URL', 'url': 'https://x.test/{{1}}'}]}]})['special'] is True
    assert read_template({'name': 'a'}) == {'name': 'a', 'language': None, 'category': None, 'body': '', 'variables': 0, 'file': None, 'special': False}


def test_every_page_is_read_and_only_approved_ones(monkeypatch):
    asked = []
    pages = {None: {'data': [{'name': 'b', 'language': 'en', 'status': 'APPROVED'}, {'name': 'x', 'status': 'REJECTED'}], 'paging': {'cursors': {'after': 'P2'}, 'next': 'https://graph/…token'}},
             'P2': {'data': [{'name': 'a', 'language': 'hi', 'status': 'APPROVED'}], 'paging': {'cursors': {'after': 'P3'}}}}

    def get(url, params, headers, timeout):
        asked.append((url, headers))
        return type('R', (), {'raise_for_status': lambda s: None, 'json': lambda s: pages[params.get('after')]})()
    monkeypatch.setattr(providers.httpx, 'get', get)
    assert [t['name'] for t in providers.list_templates('77', 'secret')] == ['a', 'b']
    assert len(asked) == 2 and 'secret' not in asked[1][0] and asked[0][0].endswith('/77/message_templates')


def test_a_paused_broadcast_waits_for_a_person(monkeypatch):
    db = wa_db(monkeypatch, whatsapp_broadcasts=[{'id': 'b', 'status': 'paused', 'whatsapp_accounts': ACCOUNT}])
    monkeypatch.setattr(type(db.table('x')), 'single', lambda self: setattr(self, 'execute', lambda: type('R', (), {'data': db.data['whatsapp_broadcasts'][0]})()) or self, raising=False)
    monkeypatch.setattr(wa, '_try_acquire_lock', lambda *a: True)
    monkeypatch.setattr(wa, '_release_lock', lambda *a: None)
    monkeypatch.setattr(wa, '_within_local_hours', lambda *a: False)
    assert wa._send_broadcast_batch('b') == {'skipped': 'paused'}
    assert wa._send_broadcast_batch('b', resume=True) == {'skipped': 'outside_business_hours'}


def test_the_route_is_for_the_owner_only(monkeypatch):
    import pytest
    from fastapi import HTTPException
    from raptor.whatsapp import key_vault
    db = wa_db(monkeypatch)
    db.data['whatsapp_accounts'] = [{'id': 'w', 'owner_id': 'me', 'waba_id': '77', 'encrypted_access_token': key_vault.encrypt_key('tok')}]
    monkeypatch.setattr(wa, 'list_templates', lambda waba, token: [(waba, token)])
    assert wa.approved_templates('w', 'me') == {'templates': [('77', 'tok')]}
    with pytest.raises(HTTPException) as no:
        wa.approved_templates('w', 'you')
    assert no.value.status_code == 403
