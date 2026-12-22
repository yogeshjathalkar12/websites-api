"""company_mail.py - the server's part of the company mail inbox (db/migrations/2026-12-23_company_mail.sql).

  * record_server_mail(): every email the SERVER sends (campaigns, sequences, triggers, follow-ups) is copied into `company_mail` so the inbox shows it beside the
    mail the desktop apps send. Only when the organization's owner or admin switched sharing on; mail sent through the desktop relay is NOT recorded here (the
    desktop app that really sends it records it), so nothing appears twice. It NEVER raises: the inbox must not be able to stop an email going out.
  * count_open_ref() / count_open_token(): an open of the tiny picture in a mail is counted by a database function that only the server may call.

Everything is best effort and silent on failure. Nothing here logs an address, a subject or a body.
"""
import re
import time
import uuid
from datetime import datetime, timezone

from raptor.email.providers import _html_to_text

MAX_BODY = 20000
_SETTINGS_SECONDS = 60
_ORG_SECONDS = 300
_settings_cache: dict = {}            # org -> (at, {'enabled', 'track_opens'})
_org_cache: dict = {}                 # account owner -> (at, org id)


def _db():
    from raptor.utility.raptor_auth import supabase       # imported late: keeps this module importable without a database
    return supabase


def _org_of(owner_id: str, db=None) -> str:
    hit = _org_cache.get(owner_id)
    if hit and time.time() - hit[0] < _ORG_SECONDS:
        return hit[1]
    from raptor.utility import raptor_auth
    org = raptor_auth._billing_user_id(owner_id)
    _org_cache[owner_id] = (time.time(), org)
    return org


def settings(org: str, db=None) -> dict:
    """{'enabled', 'track_opens'} of an organization; both False when nothing was ever switched on (or the table is not there yet)."""
    hit = _settings_cache.get(org)
    if hit and time.time() - hit[0] < _SETTINGS_SECONDS:
        return hit[1]
    value = {'enabled': False, 'track_opens': False}
    try:
        rows = (db or _db()).table('company_mail_settings').select('enabled, track_opens').eq('owner_id', org).limit(1).execute().data or []
        if rows:
            value = {'enabled': bool(rows[0].get('enabled')), 'track_opens': bool(rows[0].get('enabled') and rows[0].get('track_opens'))}
    except Exception:
        pass
    _settings_cache[org] = (time.time(), value)
    return value


def clear_caches() -> None:
    _settings_cache.clear()
    _org_cache.clear()


def readable_text(html: str) -> str:
    """The message as people read it: no tags, no tracking picture, no more than the table allows."""
    text = _html_to_text(re.sub(r'(?is)<img\b[^>]*>', '', html or ''))
    return text[:MAX_BODY]


def record_server_mail(account: dict, to_email: str, subject: str, html: str, source_ref: str, flow: str, flow_label: str = '', db=None) -> bool:
    """Copies one sent email into the company inbox. True when a row was written."""
    try:
        if not account or account.get('provider') == 'desktop' or not account.get('owner_id'):
            return False
        org = _org_of(account['owner_id'], db)
        s = settings(org, db)
        if not s['enabled']:
            return False
        row = {
            'owner_id': org, 'created_by': account['owner_id'], 'source': 'server', 'source_ref': str(source_ref)[:120],
            'from_email': str(account.get('from_email') or '')[:254], 'to_email': str(to_email or '')[:254],
            'subject': str(subject or '')[:300], 'body': readable_text(html), 'flow': str(flow)[:60], 'flow_label': str(flow_label or '')[:160],
            'sent_at': datetime.now(timezone.utc).isoformat(), 'tracking': bool(s['track_opens']),
        }
        (db or _db()).table('company_mail').insert(row).execute()
        return True
    except Exception:
        return False                                      # a duplicate (it was already recorded), a missing table, a hiccup: the email is not affected


def via_from_user_agent(user_agent: str) -> str:
    """'proxy' for mail apps that load pictures through their own servers (they hide who opened and when), 'direct' otherwise."""
    ua = str(user_agent or '')
    return 'proxy' if re.search(r'GoogleImageProxy|YahooMailProxy|ggpht\.com', ua, re.I) else 'direct'


def count_open_ref(source_ref: str, via: str = 'direct', db=None) -> bool:
    try:
        res = (db or _db()).rpc('company_mail_open', {'p_token': None, 'p_ref': str(source_ref)[:120], 'p_via': via}).execute()
        return bool(res.data)
    except Exception:
        return False


def count_open_token(token: str, via: str = 'direct', db=None) -> bool:
    try:
        token = str(uuid.UUID(str(token)))
    except ValueError:
        return False
    try:
        res = (db or _db()).rpc('company_mail_open', {'p_token': token, 'p_ref': None, 'p_via': via}).execute()
        return bool(res.data)
    except Exception:
        return False
