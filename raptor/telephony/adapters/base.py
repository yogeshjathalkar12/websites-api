"""base.py: what a phone provider adapter is. One file per provider; add a provider by writing one adapter and listing it in adapters/__init__.py.

An adapter turns the provider's webhook into CallEvents (parse), can start a call (click_to_call, when the provider has such an API), says where a recording can
be fetched (recording_requests) and checks that the keys work (test). All network calls go through http() so tests can stand in for the provider."""
from urllib.parse import urljoin, urlparse

import requests

from raptor.connections.net import ConnectorError, assert_public_url

TIMEOUT = 25


class ProviderError(Exception):
    """The provider refused or could not be reached; the text is safe to show a person."""


def http(method: str, url: str, **kwargs):
    """requests.request with a timeout; tests replace this function. Addresses here can come from a customer's settings or webhook, so only public https
    addresses are called, and every redirect is checked again (the Authorization header and login are not carried to another host)."""
    kwargs.setdefault('timeout', TIMEOUT)
    kwargs['allow_redirects'] = False
    try:
        current = assert_public_url(url)
        for _ in range(4):
            res = requests.request(method, current, **kwargs)
            location = res.headers.get('Location')
            if method.upper() != 'GET' or res.status_code not in (301, 302, 303, 307, 308) or not location:
                return res
            res.close()
            nxt = assert_public_url(urljoin(current, location))
            if urlparse(nxt).hostname != urlparse(current).hostname:
                kwargs.pop('auth', None)
                kwargs['headers'] = {k: v for k, v in (kwargs.get('headers') or {}).items() if k.lower() != 'authorization'}
            kwargs.pop('params', None)
            current = nxt
        raise ProviderError("The phone provider's address redirected too many times.")
    except ConnectorError as err:
        raise ProviderError(str(err)) from err
    except requests.RequestException as err:
        raise ProviderError(f"Could not reach the phone provider ({err.__class__.__name__}).") from err


def live_on(settings: dict) -> bool:
    """Live coaching is streamed only when it was switched on, by a known person, AND the owner confirmed callers are told about recording."""
    s = settings or {}
    return bool(s.get('live_coaching') and s.get('live_user_id') and s.get('recording_consent'))


def field_spec(name, label, secret=False, required=True, help=''):
    return {'name': name, 'label': label, 'secret': secret, 'required': required, 'help': help}


class Adapter:
    name = ''
    supports_live = False          # can stream a call's audio while it is going on (raptor/telephony/live.py)
    label = ''
    summary = ''
    credential_fields = []         # [field_spec]: what the person pastes from their provider's portal
    setting_fields = []            # [field_spec]: non-secret settings
    supports_click_to_call = False
    supports_recording = False
    setup_steps = ''               # shown on the connection page; {url} is replaced by the connection's webhook address
    verified_against = 'documentation only'

    # --- webhook -----------------------------------------------------------------------------------------------------------------
    def parse(self, hook) -> list:
        raise NotImplementedError

    def verify(self, hook, credentials, public_url: str):
        """True / False when the provider signs its requests, None when it does not (the secret in the address is then the only check)."""
        return None

    # --- calling and recordings ----------------------------------------------------------------------------------------------------
    def click_to_call(self, credentials, settings, agent_number: str, customer_number: str, caller_id: str, ref: str, hook_url: str) -> dict:
        raise ProviderError(f"{self.label} calls cannot be started from Raptor.")

    def recording_requests(self, credentials, settings, call: dict) -> list:
        """The requests to try, in order, to get this call's audio: [{'url', 'auth': (user, pw)|None, 'headers': {}, 'params': {}}]."""
        return []

    def lookup_recording(self, credentials, settings, call: dict):
        """Ask the provider for the recording of a call whose webhook carried none: the recording_ref, or None."""
        return None

    def test(self, credentials, settings) -> dict:
        raise NotImplementedError


def need(credentials: dict, *names):
    missing = [n for n in names if not str((credentials or {}).get(n) or '').strip()]
    if missing:
        raise ProviderError("Missing: " + ', '.join(missing) + ".")
    return [str(credentials[n]).strip() for n in names]
