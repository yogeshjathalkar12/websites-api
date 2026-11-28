"""One connected account at a time: file its mail on contacts, copy its busy times, keep its booking entries in step.

  * Mail: only messages to or from an email address that is a contact of the person's organization; subject and the provider's short
    preview, never attachments. Filed once however often it is found, with the same reference the PC app uses
    (raptor/outreach/mail_filing.py), so a message the PC already filed is not filed again.
  * Calendar: busy TIMES only (no titles) for the next 60 days; a calendar entry for each upcoming booking of this person, removed when
    the meeting is cancelled.
`db` is a Supabase service client."""
from __future__ import annotations

import hashlib
import logging
from datetime import datetime, timedelta, timezone

from raptor.connections.vault import decrypt_secret, encrypt_secret

from .providers import PROVIDERS, ProviderError

logger = logging.getLogger(__name__)

FIRST_LOOK_DAYS = 14
MAIL_PER_RUN = 100
MAX_PEOPLE = 5
BUSY_DAYS = 60
MAX_BUSY = 1000
CHUNK = 100


def source_ref(message_id: str, contact_id: str) -> str:
    return "mail:" + hashlib.sha1(f"{message_id.strip()}|{contact_id}".encode("utf-8", "replace"), usedforsecurity=False).hexdigest()


def _parse(value) -> datetime:
    moment = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    return moment if moment.tzinfo else moment.replace(tzinfo=timezone.utc)


def _contacts(db, org_id: str, addresses: list) -> dict:
    """address -> contact id, for the addresses that are contacts of this organization (not ones in the recycle bin)."""
    found = {}
    for start in range(0, len(addresses), CHUNK):
        part = addresses[start:start + CHUNK]
        rows = db.table("contacts").select("id,email,deleted_at").eq("owner_id", org_id).in_("email", part).execute().data or []
        for row in rows:
            if not row.get("deleted_at") and row.get("email"):
                found.setdefault(row["email"].strip().lower(), row["id"])
    return found


def file_mail(db, account: dict, provider, token: str, now: datetime) -> int:
    since = _parse(account["mail_cursor"]) if account.get("mail_cursor") else now - timedelta(days=FIRST_LOOK_DAYS)
    messages = provider.messages(token, since, MAIL_PER_RUN)
    if not messages:
        return 0
    own = (account.get("email") or "").lower()
    everyone = sorted({a for m in messages for a in m["from"] + m["to"] if a != own})
    contacts = _contacts(db, account["org_id"], everyone)
    added = 0
    for message in messages:
        outbound = own in message["from"]
        people = message["to"] if outbound else message["from"]
        matched = [contacts[a] for a in dict.fromkeys(people) if a in contacts and a != own][:MAX_PEOPLE]
        if matched and not (message["automatic"] and not outbound):
            subject = " ".join(str(message["subject"] or "(no subject)").split())[:200]
            preview = " ".join(str(message["preview"] or "").split())[:300]
            for contact_id in matched:
                ref = source_ref(str(message["id"]), contact_id)
                if db.table("interactions").select("id").eq("source_ref", ref).limit(1).execute().data:
                    continue
                try:
                    db.table("interactions").insert({
                        "owner_id": account["org_id"], "contact_id": contact_id, "type": "email", "direction": "outbound" if outbound else "inbound",
                        "source_ref": ref, "created_at": min(message["at"], now).isoformat(),
                        "content": f"Email: {subject}" + (f"\n{preview}" if preview else "")}).execute()
                    added += 1
                except Exception as error:
                    if "duplicate" not in str(error).lower() and "23505" not in str(error):
                        raise
        # moved on only after the message was dealt with: an error above means it is looked at again
        db.table("cloud_accounts").update({"mail_cursor": min(message["at"], now).isoformat()}).eq("id", account["id"]).execute()
    return added


def copy_busy(db, account: dict, provider, token: str, now: datetime) -> int:
    times = provider.busy(token, now, now + timedelta(days=BUSY_DAYS))[:MAX_BUSY]
    # the new answer replaces the old one only after it was read successfully
    db.table("external_busy").delete().eq("user_id", account["user_id"]).eq("provider", account["provider"]).execute()
    rows = [{"user_id": account["user_id"], "provider": account["provider"], "starts_at": a.isoformat(), "ends_at": b.isoformat()} for a, b in times]
    for start in range(0, len(rows), CHUNK):
        db.table("external_busy").insert(rows[start:start + CHUNK]).execute()
    return len(rows)


def sync_bookings(db, account: dict, provider, token: str, now: datetime) -> dict:
    mine = db.table("cloud_events").select("booking_id,event_id").eq("user_id", account["user_id"]).eq("provider", account["provider"]).execute().data or []
    have = {row["booking_id"]: row for row in mine}
    upcoming = (db.table("bookings").select("id,title,name,email,phone,message,starts_at,ends_at,status,page_id")
                .eq("host_id", account["user_id"]).eq("status", "booked").gte("starts_at", now.isoformat()).order("starts_at").limit(100).execute().data or [])
    made = removed = 0
    for booking in upcoming:
        if booking["id"] in have:
            continue
        key = {"booking_id": booking["id"], "user_id": account["user_id"], "provider": account["provider"]}
        try:
            db.table("cloud_events").insert(key).execute()             # claimed first: two runs never make it twice
        except Exception as error:
            if "duplicate" in str(error).lower() or "23505" in str(error):
                continue
            raise
        page = db.table("booking_pages").select("location").eq("id", booking.get("page_id")).limit(1).execute().data if booking.get("page_id") else []
        try:
            event_id = provider.create_event(token, {
                "title": f"{booking['title']}: {booking['name']}"[:200],
                "notes": "\n".join(x for x in (booking.get("email"), booking.get("phone"), booking.get("message"), "Booked through Raptor.") if x),
                "location": (page[0].get("location") if page else "") or "", "start": _parse(booking["starts_at"]), "end": _parse(booking["ends_at"])})
        except Exception:
            db.table("cloud_events").delete().eq("booking_id", booking["id"]).eq("provider", account["provider"]).execute()
            raise
        db.table("cloud_events").update({"event_id": event_id}).eq("booking_id", booking["id"]).eq("provider", account["provider"]).execute()
        made += 1
    wanted = {b["id"] for b in upcoming}
    for booking_id, row in have.items():
        if booking_id in wanted:
            continue
        found = db.table("bookings").select("status").eq("id", booking_id).limit(1).execute().data
        if found and found[0]["status"] == "booked":
            continue                                                   # a meeting that has simply taken place stays in the calendar
        if row.get("event_id"):
            provider.delete_event(token, row["event_id"])
            removed += 1
        db.table("cloud_events").delete().eq("booking_id", booking_id).eq("provider", account["provider"]).execute()
    return {"made": made, "removed": removed}


def sync_account(db, account: dict, now: datetime = None) -> dict:
    """Never raises. The result is also written on the account (last_error in plain words)."""
    now = now or datetime.now(timezone.utc)
    result = {"mail": 0, "busy": 0, "made": 0, "removed": 0, "error": None}
    if not (account.get("mail_on") or account.get("calendar_on")):
        return result
    provider = PROVIDERS[account["provider"]]
    try:
        tokens = provider.refresh(decrypt_secret(account["token_enc"]))
        if tokens.get("refresh_token"):                                # Microsoft replaces it now and then
            db.table("cloud_accounts").update({"token_enc": encrypt_secret(tokens["refresh_token"])}).eq("id", account["id"]).execute()
        token = tokens["access_token"]
        # bookings before busy times, so the entry just made is already in the answer
        if account.get("calendar_on"):
            result.update(sync_bookings(db, account, provider, token, now))
            result["busy"] = copy_busy(db, account, provider, token, now)
        if account.get("mail_on"):
            result["mail"] = file_mail(db, account, provider, token, now)
    except ProviderError as error:
        result["error"] = str(error)
        if error.reconnect:                                            # old busy times must not block a calendar that cannot be read
            db.table("external_busy").delete().eq("user_id", account["user_id"]).eq("provider", account["provider"]).execute()
    except Exception as error:
        logger.warning("cloud sync of account %s failed: %s", account.get("id"), type(error).__name__)
        result["error"] = "The last sync did not finish. It will be tried again."
    db.table("cloud_accounts").update({"last_sync_at": now.isoformat(), "last_error": result["error"]}).eq("id", account["id"]).execute()
    return result
