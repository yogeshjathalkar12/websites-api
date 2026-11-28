"""raptor/chat_alerts.py: competitor news and cards posted to a team's Slack or Microsoft Teams channel.

The channel address is saved by the organization's owner in the database (db/migrations/2026-12-01_a_chat_alerts.sql); only this server can
read it. Only Slack and Teams addresses are ever called, redirects are not followed, and the address is never logged or sent back.

Routes (signed-in person): POST /test (owner or admin), POST /competitor-card (any active member).
send_updates(): run from the scheduled automation call, for organizations that asked for new updates to be posted.
"""
import logging
import os
import re
import threading
import time
from collections import deque
from datetime import datetime, timezone
from typing import Optional
from urllib.parse import urlsplit

import httpx
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from supabase import Client, create_client

from raptor.utility.raptor_auth import get_current_user

logger = logging.getLogger("chat_alerts")
router = APIRouter()

SUPABASE_URL = os.environ.get("CRM_SUPABASE_URL") or os.environ.get("SUPABASE_URL")
SUPABASE_KEY = os.environ.get("CRM_SUPABASE_KEY") or os.environ.get("SUPABASE_KEY")      # service_role key, not the public one
supabase: Optional[Client] = create_client(SUPABASE_URL, SUPABASE_KEY) if SUPABASE_URL and SUPABASE_KEY else None

APP_URL = "https://shoonyaorigins.com/ventures/raptor/app/#/competitors"
PER_HOUR = 30
PER_MESSAGE = 15
_SLACK = re.compile(r"^https://hooks\.slack\.com/services/[A-Za-z0-9_/-]+$")
_TEAMS_HOSTS = (".webhook.office.com", ".logic.azure.com", ".environment.api.powerplatform.com")

_sent: dict = {}
_lock = threading.Lock()


def kind_of(url: str) -> Optional[str]:
    """'slack' or 'teams' for an address this server may call; None for anything else."""
    if not url or len(url) > 600 or any(c.isspace() or c == "\\" for c in url):
        return None
    if _SLACK.match(url):
        return "slack"
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError:
        return None
    host = (parts.hostname or "").lower()
    if parts.scheme == "https" and port in (None, 443) and "@" not in parts.netloc and re.fullmatch(r"[a-z0-9.-]+", host) and host.endswith(_TEAMS_HOSTS):
        return "teams"
    return None


def _plain(text, limit: int = 300) -> str:
    """One line, no markup that could ping a channel or disguise a link."""
    out = " ".join(str(text or "").split())
    out = out.replace("<", "‹").replace(">", "›").replace("@", "@​")
    return out[:limit - 1] + "…" if len(out) > limit else out


def _link(url) -> str:
    url = str(url or "")
    return url if url.lower().startswith(("http://", "https://")) and len(url) <= 500 and not re.search(r"[\s<>|]", url) else ""


def message(kind: str, title: str, blocks: list) -> dict:
    """`blocks`: [(heading, [lines], link or '')]."""
    if kind == "slack":
        parts = [f"*{_plain(title, 150)}*"]
        for heading, lines, link in blocks:
            parts.append("")
            if heading:
                parts.append(f"*{_plain(heading, 150)}*")
            parts += [f"• {_plain(line)}" for line in lines]
            if _link(link):
                parts.append(f"<{_link(link)}|Source>")
        parts += ["", f"<{APP_URL}|Open in Raptor>"]
        return {"text": "\n".join(parts)[:3800], "unfurl_links": False, "unfurl_media": False}
    body = [{"type": "TextBlock", "text": _plain(title, 150), "weight": "Bolder", "size": "Medium", "wrap": True}]
    links = []
    for heading, lines, link in blocks:
        if heading:
            body.append({"type": "TextBlock", "text": _plain(heading, 150), "weight": "Bolder", "wrap": True, "spacing": "Medium"})
        for line in lines:
            # square brackets would make a markdown link in a Teams card
            body.append({"type": "TextBlock", "text": "• " + _plain(line).replace("[", "(").replace("]", ")"), "wrap": True, "spacing": "None"})
        if _link(link) and len(links) < 4:
            links.append({"type": "Action.OpenUrl", "title": f"Source: {_plain(heading, 30) or 'page'}", "url": _link(link)})
    links.append({"type": "Action.OpenUrl", "title": "Open in Raptor", "url": APP_URL})
    return {"type": "message", "attachments": [{"contentType": "application/vnd.microsoft.card.adaptive", "content": {
        "$schema": "http://adaptivecards.io/schemas/adaptive-card.json", "type": "AdaptiveCard", "version": "1.4", "body": body[:60], "actions": links}}]}


def post(url: str, payload: dict) -> None:
    """Raises RuntimeError with words safe to show (never the address)."""
    if not kind_of(url):
        raise RuntimeError("The saved address is not a Slack or Teams address.")
    try:
        response = httpx.post(url, json=payload, timeout=10, follow_redirects=False)
    except httpx.HTTPError:
        raise RuntimeError("The channel could not be reached. Try again in a minute.")
    if not 200 <= response.status_code < 300:
        raise RuntimeError(f"The channel refused the message (answer {response.status_code}). Check the address, or make a new one.")


def card_blocks(card: dict) -> list:
    items = lambda value: [str(v) for v in value if str(v).strip()][:6] if isinstance(value, list) else ([str(value)] if str(value or "").strip() else [])
    blocks = [(heading, items(card.get(key)), "") for key, heading in (
        ("what_they_sell", "What they sell"), ("pricing_model", "Pricing"), ("strengths", "Their strengths"), ("weaknesses", "Their weaknesses"),
        ("how_to_beat_them", "How to beat them"))]
    play = [f"If they say \"{p.get('when')}\": {p.get('say')}" for p in (card.get("playbook") or []) if isinstance(p, dict) and p.get("when") and p.get("say")]
    blocks.append(("What to answer", play[:6], ""))
    return [b for b in blocks if b[1]]


def _member(user_id: str) -> dict:
    rows = supabase.table("org_members").select("org_id, is_owner, is_admin").eq("user_id", user_id).eq("status", "active").limit(1).execute().data or []
    if not rows:
        raise HTTPException(status_code=403, detail="You are not an active member of an organization.")
    return rows[0]


def _hook(org: str) -> dict:
    try:
        rows = supabase.table("org_chat_hooks").select("owner_id, url, kind, send_updates, last_sent_at").eq("owner_id", org).limit(1).execute().data or []
    except Exception:
        raise HTTPException(status_code=409, detail="This needs the database update 2026-12-01_a_chat_alerts.sql.")
    if not rows:
        raise HTTPException(status_code=409, detail="No Slack or Teams channel is set up. The owner adds it under Competitors, Settings.")
    return rows[0]


def _limit(org: str) -> None:
    now = time.monotonic()
    with _lock:
        recent = _sent.setdefault(org, deque())
        while recent and now - recent[0] > 3600:
            recent.popleft()
        if len(recent) >= PER_HOUR:
            raise HTTPException(status_code=429, detail="Too many messages in the last hour. Try again later.")
        recent.append(now)


def _deliver(hook: dict, title: str, blocks: list) -> dict:
    _limit(hook["owner_id"])
    try:
        post(hook["url"], message(kind_of(hook["url"]) or "slack", title, blocks))
    except RuntimeError as error:
        raise HTTPException(status_code=502, detail=str(error))
    return {"sent": True, "to": hook["kind"]}


def _ready() -> None:
    if not supabase:
        raise HTTPException(status_code=500, detail="Database credentials missing on server.")


@router.post("/test")
def send_test(user_id: str = Depends(get_current_user)):
    _ready()
    member = _member(user_id)
    if not (member.get("is_owner") or member.get("is_admin")):
        raise HTTPException(status_code=403, detail="Only the owner or an admin can send a test.")
    return _deliver(_hook(member["org_id"]), "Raptor is connected", [("", ["Competitor news and cards will appear here."], "")])


class CardRequest(BaseModel):
    competitor_id: str


@router.post("/competitor-card")
def send_card(req: CardRequest, user_id: str = Depends(get_current_user)):
    _ready()
    if not re.fullmatch(r"[0-9a-fA-F-]{36}", req.competitor_id or ""):
        raise HTTPException(status_code=422, detail="That is not a competitor.")
    org = _member(user_id)["org_id"]
    rows = supabase.table("competitors").select("*").eq("id", req.competitor_id).eq("owner_id", org).limit(1).execute().data or []
    if not rows:
        raise HTTPException(status_code=404, detail="That competitor does not exist.")
    blocks = card_blocks(rows[0])
    if not blocks:
        raise HTTPException(status_code=422, detail="This competitor's card is still empty.")
    return _deliver(_hook(org), f"Competitor card: {rows[0].get('name')}", blocks)


def send_updates(now: datetime = None) -> int:
    """Posts what is new in each organization's feed since the last post. Returns the number of messages sent."""
    if not supabase:
        return 0
    now = now or datetime.now(timezone.utc)
    try:
        hooks = supabase.table("org_chat_hooks").select("owner_id, url, kind, last_sent_at").eq("send_updates", True).execute().data or []
    except Exception as error:
        logger.info("chat alerts did not run: %s", str(error)[:200])
        return 0
    from raptor.competitor_watch import _paid_organizations
    paid = _paid_organizations([h["owner_id"] for h in hooks]) if hooks else set()
    sent = 0
    for hook in hooks:
        org = hook["owner_id"]
        if org not in paid or not kind_of(hook["url"]):
            continue
        since = hook.get("last_sent_at") or now.isoformat()
        try:
            updates = (supabase.table("competitor_updates").select("competitor_id, title, summary, url, significance, created_at")
                       .eq("owner_id", org).neq("status", "hidden").gt("created_at", since).order("created_at", desc=False).limit(PER_MESSAGE + 1).execute().data or [])
            if not updates:
                continue
            more, updates = len(updates) > PER_MESSAGE, updates[:PER_MESSAGE]
            names = {c["id"]: c["name"] for c in supabase.table("competitors").select("id, name").eq("owner_id", org).execute().data or []}
            # taken before sending, and only if nobody else took it meanwhile: never posted twice
            until = updates[-1]["created_at"]
            claim = supabase.table("org_chat_hooks").update({"last_sent_at": until}).eq("owner_id", org)
            claim = claim.eq("last_sent_at", hook["last_sent_at"]) if hook.get("last_sent_at") else claim.is_("last_sent_at", "null")
            if not claim.execute().data:
                continue
            order = {"high": 0, "medium": 1, "low": 2}
            blocks = [(names.get(u["competitor_id"], "A competitor"), [t for t in (u.get("title"), u.get("summary")) if t], u.get("url") or "")
                      for u in sorted(updates, key=lambda u: order.get(u.get("significance"), 2))]
            if more:
                blocks.append(("", ["More updates follow in the next message."], ""))
            try:
                post(hook["url"], message(kind_of(hook["url"]), f"Competitor news: {len(updates)} update{'s' if len(updates) != 1 else ''}", blocks))
                sent += 1
            except RuntimeError as error:
                supabase.table("org_chat_hooks").update({"last_sent_at": hook.get("last_sent_at")}).eq("owner_id", org).execute()
                logger.warning("a competitor message was not posted: %s", str(error)[:200])
        except Exception as error:
            logger.warning("chat alerts failed for one organization: %s", type(error).__name__)
    return sent
