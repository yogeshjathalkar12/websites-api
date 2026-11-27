"""
raptor/crm/booking_mail_router.py: booking emails sent from Raptor's own address (db/migrations/2026-11-29_a_booking_emails.sql).

  POST /api/raptor/booking-mail/flush   {"token": "<the meeting's cancel token>"}   the public booking page, right after booking or
                                        cancelling: sends that one meeting's emails that are due. No sign-in (a visitor has none);
                                        the token only exists for someone who just booked, and each email is sent once.
  GET  /api/raptor/booking-mail/status  whether this server can send at all (the CRM warns when it cannot).

The hourly automation run calls flush_due() for reminders and anything missed. The database writes the words, decides what is due and
makes sure one email is never taken twice; this only hands it to Resend. Pages set to "my own mailbox" never come through here.
"""
import logging
import os
import re
import threading
import time
from collections import deque
from typing import Optional

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel
from supabase import Client, create_client

logger = logging.getLogger("booking_mail_router")
router = APIRouter()

SUPABASE_URL = os.environ.get("CRM_SUPABASE_URL") or os.environ.get("SUPABASE_URL")
SUPABASE_KEY = os.environ.get("CRM_SUPABASE_KEY") or os.environ.get("SUPABASE_KEY")      # service_role key, not the public one

supabase: Optional[Client] = create_client(SUPABASE_URL, SUPABASE_KEY) if SUPABASE_URL and SUPABASE_KEY else None

DEFAULT_FROM = "bookings@shoonyaorigins.com"
TOKEN = re.compile(r"^[0-9a-f]{32}$")
PER_MINUTE = 20                                    # flush requests from one address
_seen: dict = {}
_lock = threading.Lock()


def _key() -> str:
    return os.environ.get("RAPTOR_SYSTEM_RESEND_API_KEY") or os.environ.get("RESEND_API_KEY") or ""


def send_email(to: str, subject: str, html: str, sender_name: str, reply_to: Optional[str] = None) -> None:
    """One email through Raptor's Resend account. Raises when it was not accepted."""
    import resend
    key = _key()
    if not key:
        raise RuntimeError("no Resend API key is set on this server")
    resend.api_key = key
    message = {"from": f"{sender_name} <{os.environ.get('BOOKING_FROM_EMAIL') or DEFAULT_FROM}>", "to": [to], "subject": subject, "html": html}
    if reply_to:
        message["reply_to"] = reply_to
    resend.Emails.send(message)


def flush_due(token: Optional[str] = None, limit: int = 50) -> int:
    """Sends the due emails (all, or one meeting's). 0 when there is no key, nothing due, or the database part is missing."""
    if not supabase or not _key():
        return 0                                   # nothing is claimed, so nothing is used up while the server cannot send
    try:
        due = supabase.rpc("booking_mail_claim", {"p_token": token, "p_limit": limit}).execute().data or []
    except Exception as error:
        logger.info("booking emails did not run: %s", error)
        return 0
    sent = 0
    for mail in due:
        ok, why = True, None
        try:
            send_email(mail["to"], mail["subject"], mail["html"], "Bookings via Raptor", mail.get("reply_to"))
        except Exception as error:
            ok, why = False, str(error)[:300]
            logger.warning("booking email %s was not sent: %s", mail.get("id"), why)      # never the address or the words
        try:
            supabase.rpc("booking_mail_done", {"p_id": mail["id"], "p_ok": ok, "p_error": why}).execute()
        except Exception:
            logger.exception("booking email %s: the result could not be recorded", mail.get("id"))
        sent += 1 if ok else 0
    return sent


def _too_many(address: str) -> bool:
    now = time.monotonic()
    with _lock:
        if len(_seen) > 5_000:
            for name in [n for n, q in _seen.items() if not q or q[-1] < now - 60]:
                del _seen[name]
        q = _seen.setdefault(address, deque())
        while q and q[0] < now - 60:
            q.popleft()
        if len(q) >= PER_MINUTE:
            return True
        q.append(now)
        return False


class Flush(BaseModel):
    token: str


@router.get("/status")
def status():
    return {"configured": bool(supabase and _key())}


@router.post("/flush")
def flush(body: Flush, request: Request):
    forwarded = request.headers.get("x-forwarded-for", "")
    address = forwarded.split(",")[0].strip() or (request.client.host if request.client else "?")
    if _too_many(address):
        raise HTTPException(429, "Too many requests. Wait a minute.")
    if TOKEN.match(body.token):
        flush_due(body.token, limit=5)
    return {"ok": True}                            # the same answer whatever happened: nothing about a meeting is told here
