"""raptor/data_lookup.py: contact lookups for a whole team: with the COMPANY'S key when it saved one, else with Raptor's OWN provider accounts.

Which key: the company's (data_provider_keys, encrypted; an owner or admin saves it once) always comes first and costs no Raptor credits; without one,
Raptor's key from the settings below, for credits. The keys of a company are remembered for a minute, so a lookup does not wait for the database.

The keys live here and never reach the desktop app. The desktop sends the same question it would send to the provider; only the questions in ROUTES
are passed on, with only the fields listed there. Every lookup takes credits from the company's monthly balance first and gives them back when
nothing was found. What is open, and for how many credits, is the table data_lookup_prices (db/migrations/2027-01-10_a_data_lookups.sql in the
Raptor repository): everything is OFF until the owner switches it on there AND sets the key below.

Before switching a provider on, have its written permission to serve your customers from one account: Apollo's public terms forbid it without one
(read 2027-01-02), Hunter's give no right to it.

Mounted at /api/raptor/data:  GET /status   POST /call {provider, method, path, params, json}   PUT /key {provider, key}   DELETE /key/{provider}
Needs: APOLLO_API_KEY, HUNTER_API_KEY, PDL_API_KEY, LUSHA_API_KEY, ROCKETREACH_API_KEY (each optional).
Nobody's name or address is written to the log or the database.
"""
import logging
import os
import re
import threading
import time
from datetime import datetime, timezone
from typing import Optional

import requests
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel

from .connections.vault import decrypt_secret, encrypt_secret
from .utility import raptor_auth
from .utility.raptor_auth import get_current_user, require_feature

log = logging.getLogger("raptor_data_lookup")
router = APIRouter()

PER_MINUTE = 40
TIMEOUT = 25
MAX_TEXT = 300
# provider -> (address, the header its key goes in, the setting that holds the key)
PROVIDERS = {
    "apollo": ("https://api.apollo.io", "x-api-key", "APOLLO_API_KEY"),
    "hunter": ("https://api.hunter.io", "X-API-KEY", "HUNTER_API_KEY"),
    "pdl": ("https://api.peopledatalabs.com", "X-Api-Key", "PDL_API_KEY"),
    "lusha": ("https://api.lusha.com", "api_key", "LUSHA_API_KEY"),
    "rocketreach": ("https://api.rocketreach.co", "Api-Key", "ROCKETREACH_API_KEY"),
    "zerobounce": ("https://api.zerobounce.net", "?api_key", ""),           # "?" = the key goes in the address; only with a company's own key
    "neverbounce": ("https://api.neverbounce.com", "?key", ""),
}
# (provider, method, path) -> (action or None = a free look at an answer already paid for, allowed fields, fields we set ourselves)
ROUTES = {
    ("apollo", "POST", "/api/v1/mixed_people/api_search"): ("people", {"q_organization_domains_list[]", "person_seniorities[]", "page"}, {"per_page": 10}),
    ("apollo", "POST", "/api/v1/people/match"): ("person", {"id", "linkedin_url", "first_name", "last_name", "domain", "organization_name"},
                                                 {"reveal_personal_emails": "false", "reveal_phone_number": "false"}),
    ("apollo", "GET", "/api/v1/organizations/enrich"): ("company", {"domain"}, {}),
    # new companies for a hunt: one credit a page, whatever it brings
    ("apollo", "POST", "/api/v1/mixed_companies/search"): ("companies", {"q_organization_keyword_tags[]", "organization_locations[]", "organization_num_employees_ranges[]", "page"}, {"per_page": 50}),
    ("hunter", "GET", "/v2/domain-search"): ("people", {"domain"}, {"limit": 10}),
    ("hunter", "GET", "/v2/email-finder"): ("person", {"first_name", "last_name", "domain", "company"}, {}),
    ("pdl", "GET", "/v5/person/enrich"): ("person", {"first_name", "last_name", "name", "company", "profile", "min_likelihood", "required", "titlecase"}, {}),
    ("lusha", "GET", "/v2/person"): ("person", {"firstName", "lastName", "companyName", "companyDomain", "linkedinUrl"}, {}),
    ("rocketreach", "POST", "/api/v2/person/search"): ("people", set(), {}),
    ("rocketreach", "GET", "/api/v2/person/lookup"): ("person", {"name", "current_employer", "linkedin_url", "id"}, {}),
    ("rocketreach", "GET", "/api/v2/person/checkStatus"): (None, {"ids"}, {}),
    ("zerobounce", "GET", "/v2/validate"): ("verify", {"email"}, {"ip_address": ""}),
    ("neverbounce", "GET", "/v4/single/check"): ("verify", {"email"}, {}),
    # "does this key work?": only ever with the company's own key, never telling a customer about Raptor's account
    ("apollo", "GET", "/api/v1/auth/health"): ("account", set(), {}),
    ("hunter", "GET", "/v2/account"): ("account", set(), {}),
    ("lusha", "GET", "/account/usage"): ("account", set(), {}),
    ("rocketreach", "GET", "/account/"): ("account", set(), {}),
    ("zerobounce", "GET", "/v2/getcredits"): ("account", set(), {}),
    ("neverbounce", "GET", "/v4/account/info"): ("account", set(), {}),
}
# A phone number is asked with the same address as an email and costs more; Apollo finds it afterwards and keeps it at RESULT for 30 days.
PHONE = ("apollo", "POST", "/api/v1/people/match")
RESULT = re.compile(r"^/api/v1/webhook_result/(-?\d{1,20})$")
REMEMBER = 60                       # seconds a company's keys are kept in memory
_calls: dict = {}
_keys: dict = {}                    # company -> (until, {provider: (key, hint)})
_lock = threading.Lock()


class Call(BaseModel):
    provider: str
    method: str
    path: str
    params: dict = {}
    json_body: Optional[dict] = None


class NewKey(BaseModel):
    provider: str
    key: str


def _key(provider: str) -> str:
    return (os.environ.get(PROVIDERS[provider][2] or "-") or "").strip()


def company_keys(org: str) -> dict:
    """{provider: (key, last four characters)} the company saved. {} also while the table is not there yet. Any other trouble is an error: falling
    back in silence would spend Raptor credits the company did not mean to spend."""
    now = time.monotonic()
    kept = _keys.get(org)
    if kept and now < kept[0]:
        return kept[1]
    try:
        rows = _database().table("data_provider_keys").select("provider,secret,hint").eq("org_id", org).execute().data or []
    except HTTPException:
        raise
    except Exception as e:
        if not any(sign in str(e) for sign in ("PGRST205", "42P01", "does not exist", "Could not find the table")):
            log.error("The company's keys could not be read: %s", type(e).__name__)
            raise HTTPException(status_code=503, detail="Lookups are not available right now.")
        rows = []
    found = {r["provider"]: (decrypt_secret(r["secret"]), r["hint"]) for r in rows if r["provider"] in PROVIDERS}
    with _lock:
        if len(_keys) > 2000:
            _keys.clear()
        _keys[org] = (now + REMEMBER, found)
    return found


def _editor(user_id: str) -> str:
    """The company this person may save keys for: an active owner or admin, or a person without a team (their own)."""
    rows = _database().table("org_members").select("org_id,is_owner,is_admin,status").eq("user_id", user_id).limit(1).execute().data or []
    if not rows:
        return user_id
    if rows[0]["status"] != "active" or not (rows[0].get("is_owner") or rows[0].get("is_admin")):
        raise HTTPException(status_code=403, detail="Only the owner or an admin can change the company's keys.")
    return rows[0]["org_id"]


def _database():
    client = raptor_auth.get_service_client()
    if not client:
        raise HTTPException(status_code=503, detail="Lookups are not set up on the server yet.")
    return client


def _not_too_fast(user_id: str, now: float) -> None:
    with _lock:
        recent = [t for t in _calls.get(user_id, []) if now - t < 60]
        if len(recent) >= PER_MINUTE:
            raise HTTPException(status_code=429, detail="Too many lookups at once. Try again in a minute.")
        _calls[user_id] = recent + [now]
        if len(_calls) > 5000:
            for uid in [u for u, ts in _calls.items() if now - ts[-1] >= 60]:
                _calls.pop(uid, None)


def _clean(value):
    if isinstance(value, bool) or isinstance(value, (int, float)):
        return value
    if isinstance(value, list):
        return [_clean(v) for v in value[:20] if isinstance(v, (str, int, float))]
    return str(value)[:MAX_TEXT]


def _search_body(body) -> dict:
    """RocketReach's search takes its question in the body: only the company's address and job titles go on."""
    query = (body or {}).get("query") if isinstance((body or {}).get("query"), dict) else {}
    return {"query": {k: _clean(query[k]) for k in ("company_domain", "current_title") if isinstance(query.get(k), list)}, "start": 1, "page_size": 10}


def found_something(action: str, body) -> bool:
    """Was there anything worth a credit in the answer?"""
    if isinstance(body, list):
        return bool(body)
    if not isinstance(body, dict):
        return False
    if action == "people":
        return bool(body.get("people") or body.get("contacts") or (body.get("data") or {}).get("emails"))
    if action == "companies":
        return bool(body.get("organizations") or body.get("accounts"))
    if action == "phone":                                           # (an answer that is still being looked up is settled when it is collected)
        people = [body.get("person")] + ((body.get("webhook_result") or {}).get("people") or [])
        return any(isinstance(p, dict) and p.get("phone_numbers") for p in people)
    if action == "company":
        return bool(body.get("organization"))
    if "person" in body:                                            # Apollo
        return bool(body["person"])
    data = body.get("data")
    if isinstance(data, dict):                                      # Hunter, People Data Labs, Lusha
        return bool(data.get("email") or data.get("work_email") or data.get("emails") or data.get("emailAddresses") or data.get("phoneNumbers") or data.get("mobile_phone")
                    or data.get("phone_numbers") or data.get("linkedin_url"))
    return bool(body.get("id") or body.get("emails") or body.get("phones") or body.get("emailAddresses") or body.get("phoneNumbers"))


@router.get("/status")
def status(user_id: str = Depends(get_current_user)):
    """{left, monthly, prices: {apollo: {person: 1, ...}}, company: {hunter: "last four"}}: what can be used right now, so the app knows before it asks."""
    try:
        org = raptor_auth._billing_user_id(user_id)
        row = raptor_auth.billing_row(org)
        if "desktop_engine" not in raptor_auth.plans.entitlements(row)["features"]:
            return {"left": 0, "monthly": 0, "prices": {}, "company": {}}
        company = {p: hint for p, (_k, hint) in company_keys(org).items()}
    except HTTPException:
        raise
    try:
        got = _database().rpc("data_lookup_status", {"p_org": org}).execute().data or {}
    except Exception as e:                                          # the SQL is not run: nothing is offered
        log.info("Lookups are not available: %s", type(e).__name__)
        got = {"left": 0, "monthly": 0}
    return {**got, "company": company, "prices": {p: a for p, a in (got.get("prices") or {}).items() if p in PROVIDERS and _key(p)}}


@router.put("/key")
def save_key(body: NewKey, user_id: str = Depends(get_current_user)):
    """One key for the whole company. It is encrypted here and never given back."""
    key = body.key.strip()
    if body.provider not in PROVIDERS:
        raise HTTPException(status_code=400, detail="Unknown provider.")
    if not 8 <= len(key) <= 200 or any(c.isspace() for c in key):
        raise HTTPException(status_code=400, detail="That does not look like a key. Paste it exactly as the provider shows it.")
    require_feature(user_id, "desktop_engine", "Contact lookups are part of Raptor Core and above.")
    org = _editor(user_id)
    try:
        _database().table("data_provider_keys").upsert({"org_id": org, "provider": body.provider, "secret": encrypt_secret(key), "hint": key[-4:], "saved_by": user_id,
                                                         "saved_at": datetime.now(timezone.utc).isoformat()}).execute()
    except HTTPException:
        raise
    except Exception as e:
        log.error("A company key could not be saved: %s", type(e).__name__)
        raise HTTPException(status_code=503, detail="The key could not be saved right now.")
    _keys.pop(org, None)
    return {"saved": True, "hint": key[-4:]}


@router.delete("/key/{provider}")
def remove_key(provider: str, user_id: str = Depends(get_current_user)):
    org = _editor(user_id)
    _database().table("data_provider_keys").delete().eq("org_id", org).eq("provider", provider).execute()
    _keys.pop(org, None)
    return {"removed": True}


@router.post("/call")
def call(body: Call, user_id: str = Depends(get_current_user)):
    """-> {status, body, left}: the provider's own answer."""
    asked = (body.provider, body.method.upper(), body.path)
    result = RESULT.match(body.path) if asked[:2] == ("apollo", "GET") else None
    route = (None, set(), {}) if result else ROUTES.get(asked)
    if not route:
        raise HTTPException(status_code=400, detail="This lookup is not offered.")
    action, allowed, fixed = route
    if asked == PHONE and str(body.params.get("reveal_phone_number")).lower() == "true":
        action, fixed = "phone", {"reveal_personal_emails": "false", "reveal_phone_number": "true", "poll_only": "true"}
    require_feature(user_id, "desktop_engine", "Contact lookups are part of Raptor Core and above.")
    org = raptor_auth._billing_user_id(user_id)
    own = company_keys(org).get(body.provider, ("", ""))[0]
    key = own or ("" if action in ("account", "verify") else _key(body.provider))
    if not key:
        raise HTTPException(status_code=503, detail="This lookup is not switched on.")
    _not_too_fast(user_id, time.monotonic())
    db, taken = _database(), {}
    if action and not own:
        try:
            taken = db.rpc("data_lookup_take", {"p_org": org, "p_user": user_id, "p_provider": body.provider, "p_action": action}).execute().data or {}
        except Exception as e:
            log.error("Credits could not be taken: %s", type(e).__name__)
            raise HTTPException(status_code=503, detail="Lookups are not available right now.")
        if not taken.get("ok"):
            if taken.get("why") == "credits":
                raise HTTPException(status_code=402, detail="Your company's credits for this month are used up. They are filled again next month, or you can buy more.")
            raise HTTPException(status_code=503, detail="This lookup is not switched on.")
    if result:                                                      # only the company that asked may collect a number
        try:
            mine = db.rpc("data_lookup_by_ref", {"p_org": org, "p_ref": result.group(1)}).execute().data
        except Exception as e:
            log.error("A phone request could not be looked up: %s", type(e).__name__)
            raise HTTPException(status_code=503, detail="Lookups are not available right now.")
        if mine:                                                    # asked for with Raptor's account, also when the company saved a key since
            own, key = "", _key(body.provider)
            taken, action = {"id": mine}, "phone"
        elif not own:
            return {"status": 404, "body": None, "left": None}
    host, header, _ = PROVIDERS[body.provider]
    status_code, answer, found = 502, None, False
    sign = {header[1:]: key} if header.startswith("?") else {}
    try:
        r = requests.request(body.method.upper(), host + body.path, params={**{k: _clean(v) for k, v in body.params.items() if k in allowed}, **fixed, **sign},
                             headers={**({} if sign else {header: key}), "Accept": "application/json"}, timeout=TIMEOUT, allow_redirects=False,
                             **({"json": _search_body(body.json_body)} if body.path.endswith("/person/search") else {}))
        status_code = r.status_code
        try:
            answer = r.json()
        except ValueError:
            answer = None
        found = status_code in (200, 201) and found_something(action or "person", answer)
        if status_code in (401, 402, 403):                          # our account's trouble, not the customer's: say so here, and give nothing away
            log.error("%s refused %s (%s)", body.provider, "a company's key" if own else "Raptor's own account", status_code)
            answer = None
    except requests.RequestException as e:
        log.warning("%s did not answer: %s", body.provider, type(e).__name__)
    if own:                                                         # the company's account: its provider's own answer, nothing to settle here
        if status_code == 502 and answer is None:
            raise HTTPException(status_code=502, detail="The data provider did not answer.")
        return {"status": status_code, "body": answer, "left": None}
    left = taken.get("left")
    later = ""
    if action == "phone" and isinstance(answer, dict):
        if result and (status_code not in (200, 404, 410) or "RESULT_PENDING" in str(answer) or (answer.get("webhook_status") == "in_progress" and not found)):
            later = result.group(1)
        elif not result and not found and (answer.get("phone_enrichment") or {}).get("status") == "pending":
            later = str(answer.get("request_id_str") or "")
            if later:
                try:
                    db.rpc("data_lookup_ref", {"p_id": taken["id"], "p_ref": later}).execute()
                except Exception as e:
                    log.error("A phone request was not written down: %s", type(e).__name__)
                    later = ""
    if result and answer is None:                                   # no answer this time: ask again later, settle nothing
        later = result.group(1)
    if taken.get("id") and not later:
        try:
            left = db.rpc("data_lookup_settle", {"p_id": taken["id"], "p_found": found}).execute().data
        except Exception as e:
            log.error("A lookup was not settled: %s", type(e).__name__)
    if status_code in (401, 402, 403, 429, 502):
        raise HTTPException(status_code=502, detail="The data provider did not answer. No credit was used.")
    return {"status": status_code, "body": answer, "left": left}
