"""HubSpot, add-only in both directions. CLOSED until the server has HUBSPOT_SYNC_OPEN set: written from HubSpot's public API documentation and
tested against stand-ins only, never against a real HubSpot account.

The rule that makes it safe to try: nothing is ever overwritten or deleted, on either side.
  * HubSpot -> Raptor: a HubSpot contact whose email Raptor does not have is added (with its company, by name). Deals are not copied:
    adding a deal here can start automatic outreach.
  * Raptor -> HubSpot: a contact added in Raptor after connecting, with an email HubSpot does not have, is added there; the summary of a call
    with such a contact is added to them as a note, once.
The customer brings their own private-app token (stored encrypted by the connections router). Each pass is capped.
"""
from __future__ import annotations

import html
from datetime import datetime, timezone
from typing import Optional

import httpx

from .registry import ConnectResult, Connector, ConnectorError, Field, Signal, register

API = "https://api.hubapi.com"                  # a fixed address: nothing a person types is called
TIMEOUT = 20
PULL_PAGES = 5                                   # 100 each, newest changes first on later passes
PUSH_LIMIT = 50
NOTE_TO_CONTACT = 202                            # HubSpot's own association type id for a note on a contact
PROPERTIES = ("email", "firstname", "lastname", "phone", "company", "jobtitle")


def _http(method: str, path: str, token: str, **kwargs) -> dict:
    try:
        response = httpx.request(method, API + path, headers={"Authorization": f"Bearer {token}"}, timeout=TIMEOUT, **kwargs)
    except httpx.HTTPError as err:
        raise ConnectorError(f"HubSpot could not be reached ({type(err).__name__}).")
    if response.status_code in (401, 403):
        raise ConnectorError("HubSpot did not accept the token. Check the private app and that it may read and write contacts and notes.")
    if response.status_code == 429:
        raise ConnectorError("HubSpot asked us to slow down. The next pass will carry on.")
    if response.status_code >= 300:
        raise ConnectorError(f"HubSpot answered with an error ({response.status_code}).")
    return response.json() if response.content else {}


def _db():
    from .router import _db as database
    return database()


def _exists_in_hubspot(token: str, email: str) -> Optional[str]:
    found = _http("POST", "/crm/v3/objects/contacts/search", token, json={
        "filterGroups": [{"filters": [{"propertyName": "email", "operator": "EQ", "value": email}]}], "properties": ["email"], "limit": 1})
    results = found.get("results") or []
    return results[0]["id"] if results else None


def _rows(query) -> list:
    return query.execute().data or []


def _raptor_emails(db, org: str, emails: list) -> set:
    """Which of these Raptor already has, binned ones included (someone deleted them on purpose)."""
    have = set()
    for start in range(0, len(emails), 100):
        batch = emails[start:start + 100]
        for row in _rows(db.table("contacts").select("email").eq("owner_id", org).in_("email", batch + [e.title() for e in batch])):
            have.add(str(row.get("email") or "").lower())
    return have


def _company_id(db, org: str, name: str, known: dict) -> Optional[str]:
    name = (name or "").strip()[:200]
    if not name:
        return None
    key = name.lower()
    if key not in known:
        found = _rows(db.table("companies").select("id").eq("owner_id", org).ilike("name", name.replace("%", r"\%").replace("_", r"\_")).limit(1))
        known[key] = found[0]["id"] if found else _rows(db.table("companies").insert({"owner_id": org, "name": name, "created_by": org}))[0]["id"]
    return known[key]


def pull(db, org: str, token: str, after: Optional[str]) -> tuple:
    """(how many contacts were added to Raptor, where to carry on from)."""
    added, companies = 0, {}
    for _ in range(PULL_PAGES):
        params = {"limit": 100, "properties": ",".join(PROPERTIES)}
        if after:
            params["after"] = after
        page = _http("GET", "/crm/v3/objects/contacts", token, params=params)
        people = [r.get("properties") or {} for r in page.get("results") or []]
        emails = [str(p.get("email") or "").strip().lower() for p in people]
        have = _raptor_emails(db, org, [e for e in emails if e])
        for person, email in zip(people, emails):
            if "@" not in email or email in have:
                continue
            first, last = (person.get("firstname") or "").strip(), (person.get("lastname") or "").strip()
            db.table("contacts").insert({
                "owner_id": org, "created_by": org, "email": email, "first_name": first or None, "last_name": last or None,
                "name": (f"{first} {last}".strip() or email)[:200], "phone": (person.get("phone") or None),
                "job_title": (person.get("jobtitle") or "")[:160] or None, "company_id": _company_id(db, org, person.get("company"), companies),
            }).execute()
            have.add(email)
            added += 1
        after = ((page.get("paging") or {}).get("next") or {}).get("after")
        if not after:
            break
    return added, after                           # None = reached the end: the next pass starts again and finds only what is new


def push(db, org: str, token: str, since: str, noted: list) -> tuple:
    """(contacts added to HubSpot, notes added, the call ids noted so far)."""
    created = notes = 0
    people = _rows(db.table("contacts").select("id, email, first_name, last_name, phone, job_title, created_at").eq("owner_id", org)
                   .gte("created_at", since).is_("deleted_at", "null").order("created_at").limit(PUSH_LIMIT * 4))
    ids = {}
    for person in people:
        email = str(person.get("email") or "").strip().lower()
        if "@" not in email:
            continue
        hubspot_id = _exists_in_hubspot(token, email)
        if not hubspot_id:
            if created >= PUSH_LIMIT:
                continue
            properties = {"email": email, "firstname": person.get("first_name"), "lastname": person.get("last_name"),
                          "phone": person.get("phone"), "jobtitle": person.get("job_title")}
            hubspot_id = _http("POST", "/crm/v3/objects/contacts", token, json={"properties": {k: v for k, v in properties.items() if v}})["id"]
            created += 1
        ids[person["id"]] = hubspot_id
    done = set(noted)
    calls = _rows(db.table("calls").select("id, contact_id, summary, next_steps, started_at").eq("owner_id", org)
                  .gte("started_at", since).order("started_at").limit(PUSH_LIMIT * 4))
    for call in calls:
        if call["id"] in done or not call.get("summary") or call.get("contact_id") not in ids or notes >= PUSH_LIMIT:
            continue
        body = f"<p><b>Call summary (from Raptor)</b></p><p>{html.escape(call['summary'][:3000])}</p>"
        if call.get("next_steps"):
            body += f"<p>Next: {html.escape(call['next_steps'][:500])}</p>"
        _http("POST", "/crm/v3/objects/notes", token, json={
            "properties": {"hs_timestamp": call["started_at"], "hs_note_body": body},
            "associations": [{"to": {"id": ids[call["contact_id"]]}, "types": [{"associationCategory": "HUBSPOT_DEFINED", "associationTypeId": NOTE_TO_CONTACT}]}]})
        done.add(call["id"])
        notes += 1
    return created, notes, list(done)[-2000:]


class HubSpot(Connector):
    provider = "hubspot"
    title = "HubSpot"
    description = "Adds new contacts both ways and puts call summaries on HubSpot contacts. Never changes or deletes anything."
    channel = "crm"
    category = "data"
    server_env = ("HUBSPOT_SYNC_OPEN",)
    min_sync_interval = 900
    unavailable_note = "HubSpot sync is being tested and is not open yet."
    fields = [Field("token", "Private app token", placeholder="pat-...", secret=True,
                    help="HubSpot > Settings > Integrations > Private Apps. Allow reading and writing contacts, and notes.")]

    def connect(self, inputs: dict) -> ConnectResult:
        token = str((inputs or {}).get("token") or "").strip()
        if not token:
            raise ConnectorError("Paste the private app token.")
        _http("GET", "/crm/v3/objects/contacts", token, params={"limit": 1})
        return ConnectResult(external_id="hubspot", label="HubSpot", secret=token,
                             config={"since": datetime.now(timezone.utc).isoformat(), "after": None, "noted": []})

    def sync(self, connection: dict, secret: Optional[str]) -> list:
        if not secret:
            raise ConnectorError("The HubSpot token is missing. Connect again.")
        db, org = _db(), connection["owner_id"]
        config = dict(connection.get("config") or {})
        config.setdefault("since", datetime.now(timezone.utc).isoformat())
        pulled, config["after"] = pull(db, org, secret, config.get("after"))
        pushed, notes, config["noted"] = push(db, org, secret, config["since"], config.get("noted") or [])
        db.table("connections").update({"config": config}).eq("id", connection["id"]).execute()
        now = datetime.now(timezone.utc)
        stamp = now.strftime("%Y-%m-%dT%H:%M")
        return [Signal("metric", name, value=float(value), occurred_at=now, dedupe_key=f"{name}:{stamp}")
                for name, value in (("contacts_added_to_raptor", pulled), ("contacts_added_to_hubspot", pushed), ("call_notes_added", notes)) if value]


register(HubSpot())
