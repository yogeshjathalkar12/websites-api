"""HTTP surface for connections. Mounted at /api/raptor/connections.

  GET    /providers          what can be connected (and which are switched on for this server)
  GET    ""                  this organization's connections
  POST   ""                  connect one            {provider, inputs: {...}, label?}
  PATCH  /{id}               rename / pause / resume {label?, paused?}
  DELETE /{id}               disconnect (its secret and signals go with it)
  POST   /{id}/sync          fetch fresh data now (rate limited per connection)
  GET    /{id}/signals       the latest signals of one connection
  POST   /oauth/start        begin "sign in with Google" for a connector that needs it -> {url}
  GET    /oauth/google/callback   where Google sends the person back; finishes the connection, then returns them to the app
  GET    /oauth/meta/callback     the same for Facebook: one sign-in makes a Facebook Page, a Lead Ads and an Instagram connection per shared Page
  POST   /{id}/reply         post a reply to a comment as the connected account {parent_id, text}
  POST   /{id}/action/{name} something a connection can do: send a test alert, send a text message {params}
  POST   /{id}/draft-reply   a suggested answer to a comment or message, from the person's own AI key {text, author?, context?, kind?}; nothing is sent
  POST   /tick               cron only: sync every connection that is due

Rules: everything belongs to the caller's ORGANIZATION (owner_id = org id). Connecting, changing and removing need the
manage_automations permission (the owner always has it) and the Pro plan. The browser never writes these tables itself and never
sees a secret; this file does the writing with the service role."""
from __future__ import annotations

import hmac
import json
import logging
import os
from datetime import datetime, timedelta, timezone
from typing import Optional

from urllib.parse import urlencode

from fastapi import APIRouter, Depends, Header, HTTPException, Query
from fastapi.responses import RedirectResponse
from pydantic import BaseModel

from raptor.utility import raptor_auth
from raptor.utility.raptor_auth import get_current_user, require_pro

from . import alerts as alert_engine, google_oauth, registry, vault
from .registry import ConnectorError

log = logging.getLogger(__name__)
router = APIRouter()

MAX_CONNECTIONS_PER_ORG = 100      # one Facebook sign-in makes up to three per shared Page
MAX_REPLIES_PER_DAY = 50           # per connection: a safety net against a runaway client, far above what a person writes by hand
MAX_REPLY_LENGTH = 10000
OAUTH_STATE_SECONDS = 600
SYNC_CHUNK = 500
TICK_BATCH = 50
TICK_INTERVAL_HOURS = 6
PUBLIC_FIELDS = "id,provider,label,external_id,status,config,last_sync_at,last_error,created_at,updated_at"

registry.load_all()


def _db():
    client = raptor_auth.get_service_client()
    if not client:
        raise HTTPException(status_code=500, detail="Database credentials missing on server.")
    return client


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _org(user_id: str) -> tuple:
    """(organization id, may manage connections). A solo account (no membership row) is its own organization and its owner."""
    try:
        rows = _db().table("org_members").select("org_id,status,is_owner,permissions").eq("user_id", user_id).limit(1).execute().data or []
    except Exception:
        rows = []                                      # organization tables not installed: behave as a solo account
    if not rows:
        return user_id, True
    row = rows[0]
    if row.get("status") != "active":
        raise HTTPException(status_code=403, detail="Your access to this organization is not active.")
    can_manage = bool(row.get("is_owner")) or bool((row.get("permissions") or {}).get("manage_automations"))
    return row["org_id"], can_manage


def _manager(user_id: str) -> str:
    org_id, can_manage = _org(user_id)
    if not can_manage:
        raise HTTPException(status_code=403, detail="You need the permission to manage automations to change connections.")
    require_pro(user_id, "Connections are part of the paid plans (Reach and up).")
    return org_id


def _connector(provider: str):
    connector = registry.get(provider)
    if not connector:
        raise HTTPException(status_code=404, detail="Unknown connection type.")
    return connector


def _owned(org_id: str, connection_id: str) -> dict:
    rows = _db().table("connections").select("*").eq("id", connection_id).eq("owner_id", org_id).limit(1).execute().data or []
    if not rows:
        raise HTTPException(status_code=404, detail="Connection not found.")
    return rows[0]


def _public(row: dict) -> dict:
    return {k: row.get(k) for k in PUBLIC_FIELDS.split(",")}


def _as_time(value) -> Optional[datetime]:
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    if isinstance(value, str) and value:
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
            return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)
        except ValueError:
            return None
    return None


def _secret_of(connection_id: str) -> Optional[str]:
    rows = _db().table("connection_secrets").select("encrypted_secret").eq("connection_id", connection_id).limit(1).execute().data or []
    return vault.decrypt_secret(rows[0]["encrypted_secret"]) if rows else None


def _store_signals(connection: dict, signals: list) -> list:
    """Saves signals, skipping any already stored (same dedupe key). Returns the rows that were NEW, which is what alerts are based on."""
    if not signals:
        return []
    db = _db()
    now = _now()
    rows = [{
        "owner_id": connection["owner_id"], "connection_id": connection["id"], "provider": connection["provider"],
        "kind": s.kind, "name": s.name, "value": s.value, "text_value": s.text_value, "entity": s.entity or {},
        "occurred_at": (s.occurred_at or now).isoformat(), "dedupe_key": s.dedupe_key,
    } for s in signals]
    keys = [r["dedupe_key"] for r in rows if r["dedupe_key"]]
    known = set()
    for start in range(0, len(keys), 200):
        got = db.table("signals").select("dedupe_key").eq("connection_id", connection["id"]).in_("dedupe_key", keys[start:start + 200]).execute().data or []
        known.update(r["dedupe_key"] for r in got)
    fresh, seen = [], set()
    for r in rows:
        key = r["dedupe_key"]
        if key and (key in known or key in seen):
            continue
        if key:
            seen.add(key)
        fresh.append(r)
    for start in range(0, len(fresh), SYNC_CHUNK):
        db.table("signals").upsert(fresh[start:start + SYNC_CHUNK], on_conflict="connection_id,dedupe_key", ignore_duplicates=True).execute()
    return fresh


def _alert(connection: dict, alerts: list) -> None:
    """Tells the organization's alert channels. Never raises: an alert failing must not break collecting the data."""
    try:
        alert_engine.dispatch(_db(), connection["owner_id"], alerts, _secret_of)
    except Exception:
        log.exception("alert dispatch failed")


def _previous_rating(connection: dict) -> Optional[float]:
    rows = (_db().table("signals").select("value").eq("connection_id", connection["id"]).eq("name", "rating").order("occurred_at", desc=True).limit(1).execute().data or [])
    return rows[0]["value"] if rows and rows[0].get("value") is not None else None


def _context(connection: dict) -> registry.Context:
    def count_today(name: str) -> int:
        rows = _db().table("signals").select("occurred_at").eq("connection_id", connection["id"]).eq("name", name).limit(1000).execute().data or []
        today = _now().strftime("%Y-%m-%d")
        return sum(1 for r in rows if str(r.get("occurred_at", ""))[:10] == today)

    def recent(name: str, limit: int = 200) -> list:
        return (_db().table("signals").select("entity,occurred_at").eq("connection_id", connection["id"]).eq("name", name)
                .order("occurred_at", desc=True).limit(limit).execute().data or [])

    return registry.Context(count_today, lambda signal: _store_signals(connection, [signal]), connection["owner_id"], recent)


def _run_sync(connection: dict) -> int:
    """Fetches fresh signals, stores the new ones, records success or the user-readable error, and alerts on anything new.
    Returns how many were fetched. The very first fetch of a connection sends no alerts: everything in it would look new."""
    connector = registry.get(connection["provider"])
    db = _db()
    now = _now()
    if not connector:
        db.table("connections").update({"status": "error", "last_error": "This connection type is no longer available.", "updated_at": now.isoformat()}).eq("id", connection["id"]).execute()
        raise HTTPException(status_code=410, detail="This connection type is no longer available.")
    first_time = not connection.get("last_sync_at")
    try:
        signals = connector.sync(connection, _secret_of(connection["id"]))
    except ConnectorError as err:
        db.table("connections").update({"status": "error", "last_error": str(err)[:400], "updated_at": now.isoformat()}).eq("id", connection["id"]).execute()
        if connection.get("status") != "error":
            _alert(connection, [alert_engine.Alert(("sync_error",), f"{connection.get('label') or connector.title} stopped working: {str(err)[:200]}")])
        raise HTTPException(status_code=422, detail=str(err))
    previous = _previous_rating(connection) if connector.provider == "google_reviews" else None
    fresh = _store_signals(connection, signals)
    db.table("connections").update({"status": "connected", "last_error": None, "last_sync_at": now.isoformat(), "updated_at": now.isoformat()}).eq("id", connection["id"]).execute()
    if not first_time:
        _alert(connection, alert_engine.derive_alerts(connector.provider, fresh, previous))
    return len(signals)


# What other services push to us (payments, webhooks, Telegram messages). hooks.py is the only public door; it calls this.
_PUSH_LIMIT, _PUSH_WINDOW = 120, 60
_buckets: dict = {}


def _push_allowed(token: str) -> bool:
    now = _now().timestamp()
    recent = [t for t in _buckets.get(token, []) if now - t < _PUSH_WINDOW]
    if len(recent) >= _PUSH_LIMIT:
        _buckets[token] = recent
        return False
    recent.append(now)
    _buckets[token] = recent
    return True


def receive_push(token: str, body: bytes, headers: dict) -> dict:
    from . import webhooks
    if len(body) > webhooks.MAX_BODY:
        raise HTTPException(status_code=413, detail="Too large.")
    rows = _db().table("connections").select("*").eq("external_id", token).limit(1).execute().data or [] if len(token) >= 20 else []
    connection = rows[0] if rows else None
    connector = registry.get(connection["provider"]) if connection else None
    if not connection or not connector or not connector.inbound:
        raise HTTPException(status_code=404, detail="Not found.")
    if connection["status"] == "paused":
        raise HTTPException(status_code=409, detail="This connection is paused.")
    if not _push_allowed(token):
        raise HTTPException(status_code=429, detail="Too many messages. Slow down.")
    try:
        signals, patch = connector.ingest(connection, _secret_of(connection["id"]), body, headers)
    except ConnectorError as err:
        if str(err) == "signature":
            raise HTTPException(status_code=401, detail="Invalid signature.")
        raise HTTPException(status_code=400, detail=str(err))
    fresh = _store_signals(connection, signals)
    now = _now().isoformat()
    update = {"status": "connected", "last_error": None, "last_sync_at": now, "updated_at": now}
    if patch:
        update["config"] = {**(connection.get("config") or {}), **patch}
    _db().table("connections").update(update).eq("id", connection["id"]).execute()
    _alert(connection, alert_engine.derive_alerts(connector.provider, fresh))
    return {"ok": True, "received": len(fresh)}


META_PUSH_MAX = 1_000_000


def receive_meta(body: bytes, headers: dict) -> dict:
    """What Meta pushes for connected Pages and Instagram accounts (messages, comments, new leads). The signature is checked first, with the
    app secret. Each entry is handed to the connections of that Page or account. If reading something fails in a way a second delivery could
    fix (Facebook busy), the answer is 503 so Meta sends it again; anything already stored is skipped the second time (dedupe)."""
    from . import meta
    if len(body) > META_PUSH_MAX:
        raise HTTPException(status_code=413, detail="Too large.")
    if not meta.enabled() or not meta.verify_signature(body, headers):
        raise HTTPException(status_code=401, detail="Invalid signature.")
    try:
        payload = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        raise HTTPException(status_code=400, detail="Not valid JSON.")
    obj = (payload or {}).get("object")
    if obj not in ("page", "instagram"):
        return {"ok": True, "received": 0}
    db, received, retry = _db(), 0, False
    for entry in payload.get("entry") or []:
        ext = str(entry.get("id") or "")
        if not ext:
            continue
        rows = db.table("connections").select("*").in_("provider", list(meta.META_PROVIDERS)).eq("external_id", ext).execute().data or []
        for connection in rows:
            connector = registry.get(connection["provider"])
            if not connector or connection.get("status") == "paused":
                continue
            try:
                signals, _ = connector.ingest_meta(connection, _secret_of(connection["id"]), obj, entry)
            except ConnectorError as err:
                db.table("connections").update({"last_error": str(err)[:400], "updated_at": _now().isoformat(),
                                                **({"status": "error"} if str(err) == meta.EXPIRED else {})}).eq("id", connection["id"]).execute()
                retry = retry or str(err) != meta.EXPIRED
                continue
            fresh = _store_signals(connection, signals)
            received += len(fresh)
            if fresh:
                now = _now().isoformat()
                db.table("connections").update({"status": "connected", "last_error": None, "last_sync_at": now, "updated_at": now}).eq("id", connection["id"]).execute()
                _alert(connection, alert_engine.derive_alerts(connector.provider, fresh))
    if retry:
        raise HTTPException(status_code=503, detail="Try again.")
    return {"ok": True, "received": received}


def forget_facebook_user(fb_user_id: str) -> int:
    """Removes every connection (and with it the saved access and the stored messages and leads) that was made by this Facebook person.
    Used by Meta's data-deletion and deauthorize callbacks. Contacts someone already added to a CRM belong to that organization and stay."""
    from . import meta
    db, removed = _db(), 0
    rows = db.table("connections").select("id,config,provider").in_("provider", list(meta.META_PROVIDERS)).limit(5000).execute().data or []
    for row in rows:
        if str((row.get("config") or {}).get("fb_user_id")) == str(fb_user_id):
            db.table("connections").delete().eq("id", row["id"]).execute()
            removed += 1
    return removed


def _web_app_connections_url(**params) -> str:
    base = os.environ.get("WEB_APP_URL", "https://shoonyaorigins.com/ventures/raptor/app/").rstrip("/") + "/"
    return f"{base}#/connections" + ("?" + urlencode(params) if params else "")


def _store_connection(org_id: str, user_id: str, connector, result, label: Optional[str] = None, first_sync: bool = True) -> dict:
    """Saves a new connection (or, if this exact thing is already connected by signing in, refreshes its secret and wakes it up), then
    fetches the first data. A failure of that first fetch is recorded on the connection and does not undo the connection.
    One sign-in can make several connections of different kinds (result.provider names the kind)."""
    if result.provider and result.provider != connector.provider:
        connector = _connector(result.provider)
    db = _db()
    existing = db.table("connections").select("id,provider,external_id").eq("owner_id", org_id).execute().data or []
    same = next((r for r in existing if r.get("provider") == connector.provider and r.get("external_id") == result.external_id), None)
    if same and not result.secret:
        raise HTTPException(status_code=409, detail="This is already connected.")
    now = _now().isoformat()
    if same:
        created = same
        db.table("connections").update({"status": "connected", "last_error": None, "config": result.config or {}, "updated_at": now}).eq("id", same["id"]).execute()
        db.table("connection_secrets").delete().eq("connection_id", same["id"]).execute()
    else:
        if len(existing) >= MAX_CONNECTIONS_PER_ORG:
            raise HTTPException(status_code=400, detail=f"You can have up to {MAX_CONNECTIONS_PER_ORG} connections.")
        row = {
            "owner_id": org_id, "created_by": user_id, "provider": connector.provider,
            "label": (label or result.label or connector.title)[:120], "external_id": result.external_id,
            "status": "connected", "config": result.config or {}, "created_at": now, "updated_at": now,
        }
        created = (db.table("connections").insert(row).execute().data or [row])[0]
    if result.secret:
        db.table("connection_secrets").insert({"connection_id": created["id"], "encrypted_secret": vault.encrypt_secret(result.secret)}).execute()
    full = db.table("connections").select("*").eq("id", created["id"]).limit(1).execute().data or [created]
    try:
        connector.post_connect(full[0], result.secret)
    except ConnectorError as err:
        db.table("connections").update({"status": "error", "last_error": str(err)[:400], "updated_at": now}).eq("id", created["id"]).execute()
        log.warning("post-connect of %s failed: %s", connector.provider, err)
    else:
        if connector.syncable and first_sync:
            try:
                _run_sync(full[0])
            except HTTPException as err:
                log.warning("first sync of %s failed: %s", connector.provider, err.detail)
    fresh = db.table("connections").select(PUBLIC_FIELDS).eq("id", created["id"]).limit(1).execute().data or [created]
    return fresh[0]


# ───────────────────────── routes ─────────────────────────

@router.get("/providers")
def providers(user_id: str = Depends(get_current_user)):
    try:
        org_id, _ = _org(user_id)
    except HTTPException:
        org_id = user_id
    out = []
    for c in registry.REGISTRY.values():
        d = c.describe()
        if not c.allowed_for(org_id):
            d["available"], d["restricted"] = False, True      # switched on for approved test accounts only
        out.append(d)
    return {"providers": out}


@router.get("")
def list_connections(user_id: str = Depends(get_current_user)):
    org_id, _ = _org(user_id)
    rows = _db().table("connections").select(PUBLIC_FIELDS).eq("owner_id", org_id).order("created_at").execute().data or []
    return {"connections": rows}


class ConnectBody(BaseModel):
    provider: str
    inputs: dict = {}
    label: Optional[str] = None


@router.post("")
def connect(body: ConnectBody, user_id: str = Depends(get_current_user)):
    org_id = _manager(user_id)
    connector = _connector(body.provider)
    if not connector.available() or not connector.allowed_for(org_id):
        raise HTTPException(status_code=503, detail=f"{connector.title} is not switched on for this Raptor server yet.")
    if connector.auth == "oauth":
        raise HTTPException(status_code=400, detail="This one connects by signing in. Use the sign-in button.")
    inputs = {k: (v.strip() if isinstance(v, str) else v) for k, v in (body.inputs or {}).items()}
    for f in connector.form_fields():
        if f.options and not str(inputs.get(f.name) or "").strip():
            inputs[f.name] = f.options[0]["value"]          # the form shows its first choice as chosen: take it at its word
        if f.required and not str(inputs.get(f.name) or "").strip():
            raise HTTPException(status_code=400, detail=f"{f.label} is required.")
    try:
        result = connector.connect(inputs)
    except ConnectorError as err:
        raise HTTPException(status_code=422, detail=str(err))
    return {"connection": _public(_store_connection(org_id, user_id, connector, result, body.label))}


class OAuthStartBody(BaseModel):
    provider: str


@router.post("/oauth/start")
def oauth_start(body: OAuthStartBody, user_id: str = Depends(get_current_user)):
    org_id = _manager(user_id)
    connector = _connector(body.provider)
    if connector.auth != "oauth":
        raise HTTPException(status_code=400, detail="This one does not use a sign-in.")
    if not connector.available() or not connector.allowed_for(org_id):
        raise HTTPException(status_code=503, detail=f"{connector.title} is not switched on for this Raptor server yet.")
    state = vault.sign_state({"o": org_id, "u": user_id, "p": connector.provider})
    return {"url": connector.authorize_url(state, connector.redirect_uri())}


def _finish_oauth(code: str, state: str, error: str):
    """The person's browser comes back here after approving (or refusing) at Google or Facebook. There is no login token on this request,
    so who it is for comes from the signed, short-lived state made in oauth_start. Always ends by sending the person back to the app."""
    def back(**params):
        return RedirectResponse(_web_app_connections_url(**params), status_code=302)

    if error or not code:
        return back(oauth_error="You did not allow access, so nothing was connected.")
    try:
        data = vault.read_state(state, OAUTH_STATE_SECONDS)
        org_id, user_id = data["o"], data["u"]
        connector = _connector(data["p"])
        if _manager(user_id) != org_id:
            raise HTTPException(status_code=403, detail="Your organization changed. Start again.")
        if not connector.available() or not connector.allowed_for(org_id):
            raise HTTPException(status_code=503, detail=f"{connector.title} is not switched on for this Raptor server yet.")
        results = connector.complete(code, connector.redirect_uri())
        results = results if isinstance(results, list) else [results]
        for result in results:
            _store_connection(org_id, user_id, connector, result, first_sync=len(results) <= 9)
    except HTTPException as err:
        return back(oauth_error=str(err.detail))
    except (ConnectorError, KeyError) as err:
        return back(oauth_error=str(err) or "The sign-in could not be completed. Try again.")
    return back(connected=connector.provider)


@router.get("/oauth/google/callback", include_in_schema=False)
def oauth_google_callback(code: str = "", state: str = "", error: str = ""):
    return _finish_oauth(code, state, error)


@router.get("/oauth/meta/callback", include_in_schema=False)
def oauth_meta_callback(code: str = "", state: str = "", error: str = ""):
    return _finish_oauth(code, state, error)


class ReplyBody(BaseModel):
    parent_id: str
    text: str


class NewsFitItem(BaseModel):
    id: str
    score: int
    why: str = ""


class NewsFitBody(BaseModel):
    profile: str
    items: list[NewsFitItem]


@router.post("/news/fit")
def save_news_fit(body: NewsFitBody, user_id: str = Depends(get_current_user)):
    """How well headlines fit the company, worked out on a teammate's PC from the company profile, so the web app and the other PCs show the same.
    Only ever adds `fit` to headlines of the person's own organization; the headline itself cannot be changed this way."""
    org_id, _ = _org(user_id)
    wanted = {i.id: i for i in body.items[:100]}
    if not wanted:
        return {"saved": 0}
    try:
        rows = _db().table("signals").select("id,entity").eq("owner_id", org_id).eq("name", "news").in_("id", list(wanted)).execute().data or []
    except Exception:
        raise HTTPException(status_code=400, detail="Those headlines could not be found.")
    for row in rows:
        item = wanted[row["id"]]
        fit = {"s": max(0, min(100, item.score)), "why": item.why[:120], "p": body.profile[:20]}
        _db().table("signals").update({"entity": {**(row.get("entity") or {}), "fit": fit}}).eq("id", row["id"]).eq("owner_id", org_id).execute()
    return {"saved": len(rows)}


@router.post("/{connection_id}/reply")
def reply(connection_id: str, body: ReplyBody, user_id: str = Depends(get_current_user)):
    org_id = _manager(user_id)
    connection = _owned(org_id, connection_id)
    connector = _connector(connection["provider"])
    if not connector.can_reply:
        raise HTTPException(status_code=400, detail="This connection cannot post replies.")
    if connection["status"] != "connected":
        raise HTTPException(status_code=409, detail="This connection needs attention before it can reply. Reconnect it first.")
    text = (body.text or "").strip()
    if not text:
        raise HTTPException(status_code=400, detail="Write a reply first.")
    if len(text) > MAX_REPLY_LENGTH:
        raise HTTPException(status_code=400, detail=f"A reply can be up to {MAX_REPLY_LENGTH} characters.")
    parent = (body.parent_id or "").strip()
    if not parent:
        raise HTTPException(status_code=400, detail="Choose the comment to reply to.")
    db = _db()
    today = _now().strftime("%Y-%m-%d")
    sent = db.table("signals").select("occurred_at").eq("connection_id", connection_id).eq("name", "reply_sent").limit(500).execute().data or []
    if sum(1 for r in sent if str(r.get("occurred_at", ""))[:10] == today) >= MAX_REPLIES_PER_DAY:
        raise HTTPException(status_code=429, detail="Daily reply limit reached. Try again tomorrow.")
    try:
        posted = connector.reply(connection, _secret_of(connection_id), parent, text)
    except ConnectorError as err:
        raise HTTPException(status_code=422, detail=str(err))
    db.table("signals").upsert([{
        "owner_id": org_id, "connection_id": connection_id, "provider": connection["provider"], "kind": "event", "name": "reply_sent",
        "text_value": text[:2000], "entity": {"parent_id": parent, "reply_id": posted, "sent_by": user_id},
        "occurred_at": _now().isoformat(), "dedupe_key": f"reply:{posted or _now().isoformat()}",
    }], on_conflict="connection_id,dedupe_key", ignore_duplicates=True).execute()
    return {"ok": True, "reply_id": posted}


class DraftBody(BaseModel):
    text: str
    author: str = ""
    context: str = ""
    kind: str = "comment"


DRAFT_LIMIT, DRAFT_WINDOW = 30, 600
_draft_buckets: dict = {}
_PLATFORM = {"youtube_account": "youtube", "youtube_public": "youtube", "meta_page": "facebook", "meta_instagram": "instagram", "instagram_public": "instagram"}


@router.post("/{connection_id}/draft-reply")
def draft_reply(connection_id: str, body: DraftBody, user_id: str = Depends(get_current_user)):
    """A suggested answer to a comment or message, written by the person's own AI key. Nothing is sent or saved: the person edits it
    and sends it through the normal reply."""
    from . import drafting
    org_id = _manager(user_id)
    connection = _owned(org_id, connection_id)
    connector = _connector(connection["provider"])
    if not connector.can_reply:
        raise HTTPException(status_code=400, detail="This connection cannot post replies.")
    text = (body.text or "").strip()
    if not text:
        raise HTTPException(status_code=400, detail="There is nothing to answer.")
    now = _now().timestamp()
    recent = [t for t in _draft_buckets.get(user_id, []) if now - t < DRAFT_WINDOW]
    if len(recent) >= DRAFT_LIMIT:
        _draft_buckets[user_id] = recent
        raise HTTPException(status_code=429, detail="That is a lot of drafts in a short time. Wait a few minutes.")
    _draft_buckets[user_id] = recent + [now]
    try:
        return drafting.draft_reply(user_id, _PLATFORM.get(connection["provider"], "other"), "message" if body.kind == "message" else "comment",
                                    connection.get("label") or "", body.author, text, body.context)
    except ConnectorError as err:
        raise HTTPException(status_code=422, detail=str(err))


class PatchBody(BaseModel):
    label: Optional[str] = None
    paused: Optional[bool] = None
    settings: Optional[dict] = None


@router.patch("/{connection_id}")
def patch(connection_id: str, body: PatchBody, user_id: str = Depends(get_current_user)):
    org_id = _manager(user_id)
    connection = _owned(org_id, connection_id)
    update = {"updated_at": _now().isoformat()}
    if body.settings is not None:
        connector = _connector(connection["provider"])
        unknown = [k for k in body.settings if k not in connector.settings]
        if unknown:
            raise HTTPException(status_code=400, detail="That setting cannot be changed.")
        cleaned = {k: (alert_engine.clean_events(v) if k == "events" else v) for k, v in body.settings.items()}
        update["config"] = {**(connection.get("config") or {}), **cleaned}
    if body.label is not None:
        update["label"] = body.label.strip()[:120]
    if body.paused is not None:
        update["status"] = "paused" if body.paused else "connected"
        if not body.paused:
            update["last_error"] = None
    _db().table("connections").update(update).eq("id", connection_id).eq("owner_id", org_id).execute()
    return {"ok": True}


@router.delete("/{connection_id}")
def disconnect(connection_id: str, user_id: str = Depends(get_current_user)):
    org_id = _manager(user_id)
    connection = _owned(org_id, connection_id)
    connector = registry.get(connection["provider"])
    if connector:
        try:
            connector.revoke(_secret_of(connection_id))      # withdraw what was set up (a Google approval, a Telegram webhook), best effort
        except Exception:
            log.warning("could not revoke access for connection %s", connection_id)
    _db().table("connections").delete().eq("id", connection_id).eq("owner_id", org_id).execute()   # secret + signals cascade
    return {"ok": True}


@router.post("/{connection_id}/sync")
def sync_now(connection_id: str, user_id: str = Depends(get_current_user)):
    org_id, _ = _org(user_id)
    require_pro(user_id, "Connections are part of the paid plans (Reach and up).")
    connection = _owned(org_id, connection_id)
    if connection["status"] == "paused":
        raise HTTPException(status_code=409, detail="This connection is paused. Resume it first.")
    connector = _connector(connection["provider"])
    if not connector.syncable:
        return {"signals": 0}
    last = _as_time(connection.get("last_sync_at"))
    every = connector.interval_for(connection)
    if last and (_now() - last).total_seconds() < every:
        wait = max(1, int(every - (_now() - last).total_seconds()) // 60)
        raise HTTPException(status_code=429, detail=f"Already refreshed. Try again in {wait // 60} h." if wait >= 120 else f"Already refreshed a moment ago. Try again in {wait} min.")
    return {"signals": _run_sync(connection)}


class ActionBody(BaseModel):
    params: dict = {}


@router.post("/{connection_id}/action/{name}")
def run_action(connection_id: str, name: str, body: ActionBody, user_id: str = Depends(get_current_user)):
    org_id = _manager(user_id)
    connection = _owned(org_id, connection_id)
    connector = _connector(connection["provider"])
    if not any(a.name == name for a in connector.actions):
        raise HTTPException(status_code=404, detail="This connection does not do that.")
    if connection["status"] == "paused":
        raise HTTPException(status_code=409, detail="This connection is paused. Resume it first.")
    try:
        return connector.action(connection, _secret_of(connection_id), name, body.params or {}, _context(connection))
    except ConnectorError as err:
        raise HTTPException(status_code=422, detail=str(err))


@router.get("/{connection_id}/signals")
def signals(connection_id: str, limit: int = Query(100, ge=1, le=500), user_id: str = Depends(get_current_user)):
    org_id, _ = _org(user_id)
    _owned(org_id, connection_id)
    rows = (_db().table("signals").select("kind,name,value,text_value,entity,occurred_at")
            .eq("connection_id", connection_id).eq("owner_id", org_id).order("occurred_at", desc=True).limit(limit).execute().data or [])
    return {"signals": rows}


def _require_cron_secret(x_automation_secret: str = Header(None)):
    secret = os.environ.get("AUTOMATION_CRON_SECRET")
    if not secret or not x_automation_secret or not hmac.compare_digest(x_automation_secret.encode(), secret.encode()):
        raise HTTPException(status_code=401, detail="Invalid or missing automation secret.")


@router.post("/tick", dependencies=[Depends(_require_cron_secret)])
def tick():
    """Cron-only. Syncs connections that are connected and not refreshed for TICK_INTERVAL_HOURS. A failure on one never stops the rest."""
    cutoff = _now() - timedelta(hours=TICK_INTERVAL_HOURS)
    rows = _db().table("connections").select("*").eq("status", "connected").order("last_sync_at").limit(TICK_BATCH).execute().data or []
    done = failed = 0
    for row in rows:
        connector = registry.get(row.get("provider"))
        if not connector or not connector.syncable:
            continue
        last = _as_time(row.get("last_sync_at"))
        if last and (last > cutoff or (_now() - last).total_seconds() < connector.interval_for(row) - 600):
            continue
        try:
            _run_sync(row)
            done += 1
        except HTTPException:
            failed += 1
        except Exception:
            log.exception("sync of connection %s crashed", row.get("id"))
            failed += 1
    return {"synced": done, "failed": failed}
