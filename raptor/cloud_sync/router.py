"""
raptor/cloud_sync/router.py: connect a Google or Microsoft account (db/migrations/2026-12-04_c_cloud_sync.sql).

CLOSED unless the server has CLOUD_SYNC_OPEN=1 and the provider's CLOUD_GOOGLE_* / CLOUD_MS_* keys. While closed, /status says so (the
web app then shows nothing), nothing can be connected and the scheduled run does nothing. Disconnecting always works.

  GET    /api/raptor/cloud-sync/status               is it open, which providers, the caller's connections
  POST   /api/raptor/cloud-sync/connect/{provider}   the address of the provider's consent page
  GET    /api/raptor/cloud-sync/callback/{provider}  the provider returns here; only forwards to the web app
  POST   /api/raptor/cloud-sync/finish               the signed-in web app completes it (the same person who started)
  PUT    /api/raptor/cloud-sync/{provider}           switch mail filing / calendar on or off
  POST   /api/raptor/cloud-sync/sync                 sync the caller's accounts now
  DELETE /api/raptor/cloud-sync/{provider}           disconnect

The sign-in is finished only by a signed-in call from the person named in the signed `state`, so a consent link sent to someone else
cannot attach their mailbox to the sender's account.
"""
import logging
import os
from datetime import datetime, timedelta, timezone
from urllib.parse import quote, urlencode

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import RedirectResponse
from pydantic import BaseModel

from raptor.connections.vault import encrypt_secret, read_state, sign_state
from raptor.utility import raptor_auth
from raptor.utility.raptor_auth import get_current_user, require_pro

from . import sync
from .providers import PROVIDERS, ProviderError

logger = logging.getLogger(__name__)
router = APIRouter()

PRO_MESSAGE = "Mail and calendar sync is part of the paid plans (Reach and up)."
SHOWN = "provider,email,mail_on,calendar_on,last_sync_at,last_error"
MIN_GAP = timedelta(minutes=2)                      # "sync now" pressed again and again
PER_RUN = 20                                        # accounts handled by one scheduled run


def is_open() -> bool:
    return os.environ.get("CLOUD_SYNC_OPEN", "").strip() == "1"


def _db():
    client = raptor_auth.get_service_client()
    if not client:
        raise HTTPException(status_code=500, detail="Database credentials missing on server.")
    return client


def _redirect_uri(provider: str) -> str:
    base = os.environ.get("PUBLIC_API_URL", "https://websites-api-5wmu.onrender.com").rstrip("/")
    return f"{base}/api/raptor/cloud-sync/callback/{provider}"


def _return_url() -> str:
    return os.environ.get("CLOUD_SYNC_RETURN_URL", "https://shoonyaorigins.com/ventures/raptor/app/#/crm/booking")


def _provider(name: str, must_be_open: bool = True):
    provider = PROVIDERS.get(name)
    if not provider:
        raise HTTPException(status_code=404, detail="Unknown provider.")
    if must_be_open and not (is_open() and provider.ready()):
        raise HTTPException(status_code=403, detail="This connection is not switched on yet.")
    return provider


def _org_of(db, user_id: str) -> str:
    rows = db.table("org_members").select("org_id,status").eq("user_id", user_id).limit(1).execute().data or []
    if not rows:
        return user_id
    if rows[0].get("status") != "active":
        raise HTTPException(status_code=403, detail="Your access to this organization is not active.")
    return rows[0]["org_id"]


def _mine(db, user_id: str, columns: str = "*") -> list:
    return db.table("cloud_accounts").select(columns).eq("user_id", user_id).execute().data or []


@router.get("/status")
def status(user_id: str = Depends(get_current_user)):
    db = _db()
    try:
        accounts = _mine(db, user_id, SHOWN)
    except Exception:
        return {"open": False, "providers": [], "accounts": []}         # the database part is not installed
    ready = [name for name, p in PROVIDERS.items() if is_open() and p.ready()]
    return {"open": bool(ready), "providers": ready, "accounts": accounts}


@router.post("/connect/{provider}")
def connect(provider: str, user_id: str = Depends(get_current_user)):
    chosen = _provider(provider)
    require_pro(user_id, PRO_MESSAGE)
    state = sign_state({"u": user_id, "p": provider, "for": "cloud-sync"})
    return {"url": chosen.consent_url(_redirect_uri(provider), state)}


@router.get("/callback/{provider}", include_in_schema=False)
def callback(provider: str, code: str = "", state: str = "", error: str = ""):
    _provider(provider, must_be_open=False)
    params = {"cloud_provider": provider}
    if code and state and not error:
        params.update(cloud_code=code, cloud_state=state)
    else:
        params["cloud_error"] = "1"
    url = _return_url()
    return RedirectResponse(f"{url}{'&' if '?' in url else '?'}{urlencode(params, quote_via=quote)}", status_code=303)


class FinishBody(BaseModel):
    code: str
    state: str


@router.post("/finish")
def finish(body: FinishBody, user_id: str = Depends(get_current_user)):
    data = read_state(body.state)
    if data.get("for") != "cloud-sync" or data.get("u") != user_id:
        raise HTTPException(status_code=403, detail="This sign-in was started by someone else. Press Connect again.")
    provider = _provider(data.get("p", ""))
    require_pro(user_id, PRO_MESSAGE)
    db = _db()
    org_id = _org_of(db, user_id)
    try:
        got = provider.exchange(body.code, _redirect_uri(provider.name))
    except ProviderError as error:
        raise HTTPException(status_code=400, detail=str(error))
    existing = [a for a in _mine(db, user_id, "id,provider,email") if a["provider"] == provider.name]
    row = {"user_id": user_id, "org_id": org_id, "provider": provider.name, "email": got["email"], "token_enc": encrypt_secret(got["refresh_token"]), "last_error": None}
    if existing:
        if existing[0].get("email") != got["email"]:                    # another mailbox: it starts afresh
            row["mail_cursor"] = None
        db.table("cloud_accounts").update(row).eq("id", existing[0]["id"]).execute()
    else:
        db.table("cloud_accounts").insert(row).execute()                # both switches start off
    return {"ok": True, "provider": provider.name, "email": got["email"]}


class SwitchBody(BaseModel):
    mail_on: bool
    calendar_on: bool


@router.put("/{provider}")
def switch(provider: str, body: SwitchBody, user_id: str = Depends(get_current_user)):
    _provider(provider, must_be_open=False)
    if body.mail_on or body.calendar_on:
        _provider(provider)
        require_pro(user_id, PRO_MESSAGE)
    db = _db()
    done = db.table("cloud_accounts").update({"mail_on": body.mail_on, "calendar_on": body.calendar_on}).eq("user_id", user_id).eq("provider", provider).execute()
    if not done.data:
        raise HTTPException(status_code=404, detail="That account is not connected.")
    return {"ok": True}


@router.post("/sync")
def sync_now(user_id: str = Depends(get_current_user)):
    if not is_open():
        raise HTTPException(status_code=403, detail="This connection is not switched on yet.")
    require_pro(user_id, PRO_MESSAGE)
    db = _db()
    _org_of(db, user_id)
    now = datetime.now(timezone.utc)
    results = {}
    for account in _mine(db, user_id):
        last = account.get("last_sync_at")
        if last and now - sync._parse(last) < MIN_GAP:
            results[account["provider"]] = {"skipped": "just synced"}
            continue
        results[account["provider"]] = sync.sync_account(db, account, now)
    return {"results": results}


@router.delete("/{provider}")
def disconnect(provider: str, user_id: str = Depends(get_current_user)):
    """Forgets the key and the busy times. Mail already filed on contacts and calendar entries already made stay."""
    _provider(provider, must_be_open=False)
    db = _db()
    db.table("cloud_events").delete().eq("user_id", user_id).eq("provider", provider).execute()
    db.table("cloud_accounts").delete().eq("user_id", user_id).eq("provider", provider).execute()
    return {"ok": True}


def tick() -> int:
    """The scheduled run: the accounts waiting longest. 0 while closed. A removed teammate's account is not read."""
    if not is_open():
        return 0
    db = _db()
    rows = db.table("cloud_accounts").select("*").order("last_sync_at", desc=False, nullsfirst=True).limit(200).execute().data or []
    done = 0
    for account in rows:
        if done >= PER_RUN:
            break
        if not (account.get("mail_on") or account.get("calendar_on")) or not PROVIDERS[account["provider"]].ready():
            continue
        try:
            if _org_of(db, account["user_id"]) != account["org_id"]:
                continue
            require_pro(account["user_id"], PRO_MESSAGE)
        except HTTPException:
            db.table("external_busy").delete().eq("user_id", account["user_id"]).execute()
            continue
        sync.sync_account(db, account)
        done += 1
    return done
