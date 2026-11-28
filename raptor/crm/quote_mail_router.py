"""raptor/crm/quote_mail_router.py: emailing a quote's link to its customer from Raptor's address.

POST /{quote_id} (signed-in person who may edit the organization's records). Deliberately narrow, so it cannot be used to send mail to
anyone: only a quote already marked as sent, only to the email saved on that quote's contact, only the link and the quote's own figures,
replies go to the person who pressed the button, once in ten minutes per quote and thirty a day per organization.
"""
import html
import logging
import os
import re
import threading
import time
from collections import deque
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException
from supabase import Client, create_client

from raptor.crm import booking_mail_router as mail
from raptor.utility.raptor_auth import get_current_user

logger = logging.getLogger("quote_mail")
router = APIRouter()

SUPABASE_URL = os.environ.get("CRM_SUPABASE_URL") or os.environ.get("SUPABASE_URL")
SUPABASE_KEY = os.environ.get("CRM_SUPABASE_KEY") or os.environ.get("SUPABASE_KEY")      # service_role key, not the public one
supabase: Optional[Client] = create_client(SUPABASE_URL, SUPABASE_KEY) if SUPABASE_URL and SUPABASE_KEY else None

QUOTE_PAGE = "https://shoonyaorigins.com/ventures/raptor/quote.html"
PER_QUOTE_SECONDS = 600
PER_DAY = 30
_EMAIL = re.compile(r"^[^@\s,;<>\"]+@[^@\s,;<>\"]+\.[^@\s,;<>\"]+$")

_lock = threading.Lock()
_quotes: dict = {}
_orgs: dict = {}


def _member(user_id: str) -> dict:
    rows = supabase.table("org_members").select("org_id, is_owner, is_admin, permissions, email").eq("user_id", user_id).eq("status", "active").limit(1).execute().data or []
    if not rows:
        raise HTTPException(status_code=403, detail="You are not an active member of an organization.")
    member = rows[0]
    if not (member.get("is_owner") or member.get("is_admin") or (member.get("permissions") or {}).get("edit")):
        raise HTTPException(status_code=403, detail="You may not send quotes. Ask your organization's owner.")
    return member


def _may_see(member: dict, user_id: str, quote: dict) -> bool:
    # the database lets people without "view all" see only their own quotes; the server holds to the same
    if member.get("is_owner") or member.get("is_admin") or (member.get("permissions") or {}).get("view_all"):
        return True
    return quote.get("created_by") == user_id


def _claim(org: str, quote_id: str) -> None:
    now = time.monotonic()
    with _lock:
        if now - _quotes.get(quote_id, -PER_QUOTE_SECONDS) < PER_QUOTE_SECONDS:
            raise HTTPException(status_code=429, detail="This quote was emailed a few minutes ago.")
        recent = _orgs.setdefault(org, deque())
        while recent and now - recent[0] > 86400:
            recent.popleft()
        if len(recent) >= PER_DAY:
            raise HTTPException(status_code=429, detail=f"At most {PER_DAY} quotes can be emailed in a day.")
        recent.append(now)
        _quotes[quote_id] = now


def _release(org: str, quote_id: str) -> None:
    with _lock:
        _quotes.pop(quote_id, None)
        if _orgs.get(org):
            _orgs[org].pop()


def quote_html(quote: dict) -> tuple:
    """(subject, html, sender name)."""
    seller = " ".join(str((quote.get("seller") or {}).get("name") or "Your supplier").split())[:80]
    number = " ".join(str(quote.get("number") or "").split())[:40]
    link = f"{QUOTE_PAGE}?q={quote['token']}"
    name = " ".join(str(quote.get("buyer_name") or "").split())[:100]
    total = f"{quote.get('currency') or 'INR'} {float(quote.get('total') or 0):,.2f}"
    until = f"<br>Valid until {html.escape(str(quote['valid_until'])[:10])}" if quote.get("valid_until") else ""
    body = (f"<p>Hello{' ' + html.escape(name) if name else ''},</p><p>{html.escape(seller)} has sent you quote {html.escape(number)}.</p>"
            f"<p><b>Total: {html.escape(total)}</b>{until}</p>"
            f'<p><a href="{html.escape(link, quote=True)}">View the quote and answer</a></p>'
            '<p style="color:#777;font-size:12px">Reply to this email to reach the person who sent it.</p>')
    sender = re.sub(r'[<>"\r\n@,]', "", seller).strip() or "Quotes"
    return f"Quote {number} from {seller}", body, sender


@router.post("/{quote_id}")
def email_quote(quote_id: str, user_id: str = Depends(get_current_user)):
    if not supabase:
        raise HTTPException(status_code=500, detail="Database credentials missing on server.")
    if not mail._key():
        raise HTTPException(status_code=503, detail="Raptor's email sender is not set up on the server.")
    if not re.fullmatch(r"[0-9a-fA-F-]{36}", quote_id or ""):
        raise HTTPException(status_code=422, detail="That is not a quote.")
    member = _member(user_id)
    org = member["org_id"]
    rows = supabase.table("quotes").select("*").eq("id", quote_id).eq("owner_id", org).limit(1).execute().data or []
    if not rows or not _may_see(member, user_id, rows[0]):
        raise HTTPException(status_code=404, detail="That quote does not exist.")
    quote = rows[0]
    if quote.get("status") != "sent":
        raise HTTPException(status_code=409, detail="Only a quote marked as sent, and not yet answered, can be emailed.")
    if not quote.get("contact_id"):
        raise HTTPException(status_code=409, detail="Choose a contact on the quote first: it is emailed to that contact.")
    contact = supabase.table("contacts").select("*").eq("id", quote["contact_id"]).eq("owner_id", org).limit(1).execute().data or []
    address = str((contact[0].get("email") if contact and not contact[0].get("deleted_at") else "") or "").strip()
    if not _EMAIL.match(address) or len(address) > 254:
        raise HTTPException(status_code=409, detail="The contact on this quote has no email address.")
    _claim(org, quote_id)
    subject, body, sender = quote_html(quote)
    reply_to = str(member.get("email") or "").strip()
    try:
        mail.send_email(address, subject, body, sender, reply_to if _EMAIL.match(reply_to) else None)
    except Exception as error:
        _release(org, quote_id)
        logger.warning("a quote was not emailed: %s", str(error)[:200])      # never the address
        raise HTTPException(status_code=502, detail="The email was not accepted. Try again, or copy the link and send it yourself.")
    return {"sent": True, "to": address}
