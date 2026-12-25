"""Two holes found by the 2026-12-25 review: a route that read every organization's contacts, and recording links that could point inside the server."""
import pytest

from raptor.email import router as email_router
from raptor.telephony.adapters import base


class Reply:
    def __init__(self, status, location=None):
        self.status_code, self.headers = status, ({'Location': location} if location else {})

    def close(self):
        pass


def test_the_route_that_read_every_organizations_contacts_is_gone():
    assert not [r for r in email_router.router.routes if 'crm/dispatch' in r.path]


@pytest.mark.parametrize('url', ['http://example.com/a', 'https://127.0.0.1/a', 'https://169.254.169.254/latest', 'https://10.0.0.5/a', 'https://example.com:8080/a'])
def test_private_or_plain_addresses_are_never_called(url, monkeypatch):
    monkeypatch.setattr(base.requests, 'request', lambda *a, **k: pytest.fail('the address was called'))
    with pytest.raises(base.ProviderError):
        base.http('GET', url)


def test_a_redirect_into_a_private_address_is_refused(monkeypatch):
    import raptor.connections.net as net
    monkeypatch.setattr(net, '_resolve', lambda host: ['127.0.0.1'] if host == 'inside.example' else ['93.184.216.34'])
    seen = []

    def fake(method, url, **kwargs):
        seen.append(url)
        return Reply(302, 'https://inside.example/secret')

    monkeypatch.setattr(base.requests, 'request', fake)
    with pytest.raises(base.ProviderError):
        base.http('GET', 'https://provider.example/rec')
    assert seen == ['https://provider.example/rec']


def test_the_login_is_not_carried_to_another_host(monkeypatch):
    import raptor.connections.net as net
    monkeypatch.setattr(net, '_resolve', lambda host: ['93.184.216.34'])
    seen = []

    def fake(method, url, **kwargs):
        seen.append((url, kwargs.get('auth'), dict(kwargs.get('headers') or {}), kwargs['allow_redirects']))
        return Reply(302, 'https://files.example/x') if len(seen) == 1 else Reply(200)

    monkeypatch.setattr(base.requests, 'request', fake)
    base.http('GET', 'https://provider.example/rec', auth=('k', 's'), headers={'Authorization': 'Bearer t'})
    assert seen[1] == ('https://files.example/x', None, {}, False)
