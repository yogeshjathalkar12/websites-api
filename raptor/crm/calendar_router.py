"""
raptor/crm/calendar_router.py: a person's Raptor meetings and tasks as a calendar file that Google Calendar or Outlook subscribes to.

  GET /api/raptor/calendar/{token}.ics

The address carries the secret (64 random characters, made and replaced by the person in the CRM:
db/migrations/2026-11-28_m_calendar_feed.sql). A calendar service sends no sign-in, so nothing else can be asked for. An unknown,
replaced or switched-off address answers 404. The database decides what is in the file; this only writes it out.
"""
import logging
import os
import re
from datetime import datetime, timezone
from typing import Optional

from fastapi import APIRouter, HTTPException
from fastapi.responses import Response
from supabase import Client, create_client

logger = logging.getLogger("calendar_router")
router = APIRouter()

SUPABASE_URL = os.environ.get("CRM_SUPABASE_URL") or os.environ.get("SUPABASE_URL")
SUPABASE_KEY = os.environ.get("CRM_SUPABASE_KEY") or os.environ.get("SUPABASE_KEY")      # service_role key, not the public one

supabase: Optional[Client] = create_client(SUPABASE_URL, SUPABASE_KEY) if SUPABASE_URL and SUPABASE_KEY else None

TOKEN = re.compile(r"^[0-9a-f]{64}$")
APP_LINK = "https://shoonyaorigins.com/ventures/raptor/"


def _escape(text) -> str:
    text = str(text or "").replace("\\", "\\\\").replace(";", "\\;").replace(",", "\\,")
    return re.sub(r"\r\n|\r|\n", r"\\n", re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f]", "", text))


def _fold(line: str) -> str:
    """A calendar file allows 75 bytes on a line; the rest goes on following lines that start with a space. Never inside a character."""
    parts, current, size = [], "", 0
    for char in line:
        width = len(char.encode("utf-8"))
        if size + width > (75 if not parts else 74):
            parts.append(current)
            current, size = "", 0
        current, size = current + char, size + width
    parts.append(current)
    return "\r\n ".join(parts)


def _stamp(text) -> str:
    text = str(text).replace("Z", "+00:00")
    text = re.sub(r"\.(\d+)", lambda m: "." + m.group(1)[:6].ljust(6, "0"), text, count=1)
    return datetime.fromisoformat(text).astimezone(timezone.utc).strftime("%Y%m%dT%H%M%SZ")


def calendar_text(items: list, now: Optional[datetime] = None) -> str:
    made = (now or datetime.now(timezone.utc)).strftime("%Y%m%dT%H%M%SZ")
    lines = ["BEGIN:VCALENDAR", "VERSION:2.0", "PRODID:-//Shoonya Origins//Raptor CRM//EN", "CALSCALE:GREGORIAN",
             "METHOD:PUBLISH", "X-WR-CALNAME:Raptor", "REFRESH-INTERVAL;VALUE=DURATION:PT1H", "X-PUBLISHED-TTL:PT1H"]
    for item in sorted(items, key=lambda i: str(i.get("starts_at"))):
        try:
            start, end = _stamp(item["starts_at"]), _stamp(item["ends_at"])
        except (KeyError, ValueError, TypeError):
            continue                                              # one unreadable entry never empties the calendar
        lines += ["BEGIN:VEVENT", f"UID:{_escape(item.get('id'))}@raptor", f"DTSTAMP:{made}", f"DTSTART:{start}", f"DTEND:{end}",
                  f"SUMMARY:{_escape(item.get('title'))}", f"DESCRIPTION:{_escape('Open Raptor: ' + APP_LINK)}", "END:VEVENT"]
    lines.append("END:VCALENDAR")
    return "\r\n".join(_fold(line) for line in lines) + "\r\n"


@router.get("/{token}.ics")
def feed(token: str):
    if not TOKEN.match(token):
        raise HTTPException(status_code=404, detail="Not found")
    if not supabase:
        raise HTTPException(status_code=500, detail="The calendar feed is not configured: SUPABASE_URL / SUPABASE_KEY missing.")
    try:
        items = supabase.rpc("calendar_feed_items", {"p_token": token}).execute().data
    except Exception:
        logger.exception("calendar feed could not be read")            # the address is never written to the log by this code
        raise HTTPException(status_code=503, detail="The calendar could not be read. Please try again later.")
    if items is None:
        raise HTTPException(status_code=404, detail="Not found")
    return Response(content=calendar_text(items), media_type="text/calendar; charset=utf-8",
                    headers={"Cache-Control": "private, max-age=300", "Content-Disposition": 'inline; filename="raptor.ics"'})
