"""Instagram with only a name or link (raptor/connections/instagram_public.py). No network: Meta's answers are made up."""
import pytest
from fastapi import HTTPException

from raptor.connections import instagram_public as ig, router as conn_router
from raptor.connections.registry import ConnectorError
from tests.test_connections import FakeResponse, world  # noqa: F401
from tests.test_connections_channels import connect, signals_named, web  # noqa: F401

FOUND = {'business_discovery': {'username': 'acme.co', 'followers_count': 1200, 'follows_count': 10, 'media_count': 2, 'media': {'data': [
    {'id': 'm1', 'caption': 'New kitchen', 'like_count': 40, 'comments_count': 3, 'permalink': 'https://instagram.com/p/1', 'media_type': 'IMAGE'},
    {'id': 'm2', 'caption': 'Likes hidden', 'comments_count': 1, 'permalink': 'https://instagram.com/p/2', 'media_type': 'VIDEO'}]}}}


@pytest.fixture
def ours(monkeypatch):
    monkeypatch.setenv('META_PUBLIC_IG_ID', '178001')
    monkeypatch.setenv('META_PUBLIC_IG_TOKEN', 'our-own-token')


def test_names_and_links_are_read():
    for given in ('@Acme.Co', 'acme.co', 'https://www.instagram.com/acme.co/', 'instagram.com/acme.co?igsh=x', 'https://m.instagram.com/acme.co/reels/'):
        assert ig.username_of(given) == 'acme.co'
    for bad in ('', 'a b', 'https://www.instagram.com/p/Cxyz/', 'x){id}', 'https://evil.test/acme', 'a..b', '.a', 'x' * 31):
        with pytest.raises(ConnectorError):
            ig.username_of(bad)


def test_connecting_reads_the_public_numbers_and_stores_no_key(world, web, ours):
    web.on('GET', 'https://graph.facebook.com/', lambda url, **kw: FOUND)
    made = connect('instagram_public', {'account': '@acme.co'})
    assert made['label'] == '@acme.co' and made['status'] == 'connected' and not world.tables.get('connection_secrets')
    assert signals_named(world, 'ig_followers')[0]['value'] == 1200
    assert len(signals_named(world, 'ig_post_likes')) == 1 and len(signals_named(world, 'ig_post_comments')) == 2
    assert 'our-own-token' not in str(world.tables)
    assert 'business_discovery.username(acme.co)' in web.calls[0]['params']['fields']


def test_not_offered_until_raptor_has_its_own_account(world, web, monkeypatch):
    monkeypatch.delenv('META_PUBLIC_IG_TOKEN', raising=False)
    with pytest.raises(HTTPException) as err:
        connect('instagram_public', {'account': 'acme'})
    assert err.value.status_code == 503


def test_an_unknown_name_is_explained_and_our_own_fault_never_breaks_a_connection(world, web, ours):
    web.on('GET', 'https://graph.facebook.com/', lambda url, **kw: FakeResponse(400, {'error': {'code': 110, 'message': 'Invalid user id'}}))
    with pytest.raises(HTTPException) as err:
        connect('instagram_public', {'account': 'nobody'})
    assert 'Business or Creator' in err.value.detail
    web.on('GET', 'https://graph.facebook.com/', lambda url, **kw: FOUND)
    made = connect('instagram_public', {'account': 'acme.co'})
    row = next(r for r in world.tables['connections'] if r['id'] == made['id'])
    web.on('GET', 'https://graph.facebook.com/', lambda url, **kw: FakeResponse(400, {'error': {'code': 190, 'message': 'expired'}}))
    assert conn_router._run_sync(row) == 0 and row['status'] == 'connected'
