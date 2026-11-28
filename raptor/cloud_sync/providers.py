"""What Raptor asks Google and Microsoft for, and nothing more.

Both are read with the person's own consent:
  Google     openid email, gmail.readonly (a RESTRICTED scope: Google reviews the app and requires a yearly security assessment before
             more than test users may connect), calendar.events and calendar.freebusy (sensitive: reviewed).
  Microsoft  offline_access openid email User.Read Mail.Read Calendars.ReadWrite (publisher verification recommended; some companies
             need their admin to approve).
Written from the providers' published interfaces; not yet tried against live accounts."""
from __future__ import annotations

import os
from datetime import datetime, timezone
from email.utils import getaddresses, parsedate_to_datetime
from typing import Optional
from urllib.parse import urlencode

import httpx

TIMEOUT = 20
GMAIL = "https://gmail.googleapis.com/gmail/v1/users/me"
GCAL = "https://www.googleapis.com/calendar/v3"
GRAPH = "https://graph.microsoft.com/v1.0"


class ProviderError(Exception):
    """The provider did not do it. `reconnect` means the person has to sign in again."""

    def __init__(self, message: str, reconnect: bool = False):
        super().__init__(message)
        self.reconnect = reconnect


def _request(method: str, url: str, **kw) -> dict:
    try:
        res = httpx.request(method, url, timeout=TIMEOUT, **kw)
    except httpx.HTTPError:
        raise ProviderError("The provider could not be reached.")
    if res.status_code in (200, 201):
        try:
            return res.json()
        except ValueError:
            return {}
    if res.status_code == 204:
        return {}
    try:
        body = res.json()
    except ValueError:
        body = {}
    if res.status_code in (404, 410) and method == "DELETE":
        return {}                                   # already gone
    code = body.get("error") if isinstance(body.get("error"), str) else ""
    if code == "invalid_grant" or res.status_code == 401:
        raise ProviderError("The sign-in is no longer valid. Connect the account again.", reconnect=True)
    raise ProviderError(f"The provider answered {res.status_code}.")


def _parse(text: str) -> Optional[datetime]:
    try:
        moment = datetime.fromisoformat(str(text).replace("Z", "+00:00")[:32])
    except ValueError:
        return None
    return moment if moment.tzinfo else moment.replace(tzinfo=timezone.utc)


def _iso(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _people(*values: str) -> list:
    return [a.strip().lower() for _, a in getaddresses([v for v in values if v]) if "@" in a]


class Provider:
    name = ""
    auth_url = token_url = ""
    scopes: tuple = ()
    extra_auth: dict = {}

    def keys(self) -> tuple:
        prefix = f"CLOUD_{'GOOGLE' if self.name == 'google' else 'MS'}"
        return os.environ.get(f"{prefix}_CLIENT_ID", ""), os.environ.get(f"{prefix}_CLIENT_SECRET", "")

    def ready(self) -> bool:
        return all(self.keys())

    def consent_url(self, redirect_uri: str, state: str) -> str:
        client_id, _ = self.keys()
        return self.auth_url + "?" + urlencode({"client_id": client_id, "redirect_uri": redirect_uri, "response_type": "code",
                                                "scope": " ".join(self.scopes), "state": state, **self.extra_auth})

    def _token(self, data: dict) -> dict:
        client_id, secret = self.keys()
        return _request("POST", self.token_url, data={"client_id": client_id, "client_secret": secret, **data})

    def exchange(self, code: str, redirect_uri: str) -> dict:
        """-> {'refresh_token', 'access_token', 'email'}"""
        answer = self._token({"grant_type": "authorization_code", "code": code, "redirect_uri": redirect_uri})
        if not answer.get("refresh_token") or not answer.get("access_token"):
            raise ProviderError("The provider did not give lasting access. Try connecting again.")
        return {"refresh_token": answer["refresh_token"], "access_token": answer["access_token"], "email": self.address(answer["access_token"])}

    def refresh(self, refresh_token: str) -> dict:
        """-> {'access_token', 'refresh_token' (when the provider gave a new one)}"""
        answer = self._token({"grant_type": "refresh_token", "refresh_token": refresh_token})
        if not answer.get("access_token"):
            raise ProviderError("The sign-in is no longer valid. Connect the account again.", reconnect=True)
        return answer


class Google(Provider):
    name = "google"
    auth_url = "https://accounts.google.com/o/oauth2/v2/auth"
    token_url = "https://oauth2.googleapis.com/token"
    scopes = ("openid", "email", "https://www.googleapis.com/auth/gmail.readonly",
              "https://www.googleapis.com/auth/calendar.events", "https://www.googleapis.com/auth/calendar.freebusy")
    extra_auth = {"access_type": "offline", "prompt": "consent"}

    def _h(self, token):
        return {"Authorization": f"Bearer {token}"}

    def address(self, token: str) -> str:
        return str(_request("GET", "https://openidconnect.googleapis.com/v1/userinfo", headers=self._h(token)).get("email") or "").lower()

    def messages(self, token: str, since: datetime, limit: int) -> list:
        """Headers and the provider's short preview, oldest first. Drafts, spam and bin are not looked at."""
        found, page = [], None
        while len(found) < 500:
            params = {"q": f"after:{int(since.timestamp())} -in:drafts -in:spam -in:trash", "maxResults": 100}
            if page:
                params["pageToken"] = page
            answer = _request("GET", f"{GMAIL}/messages", headers=self._h(token), params=params)
            found += [m["id"] for m in answer.get("messages") or []]
            page = answer.get("nextPageToken")
            if not page:
                break
        out = []
        for ident in list(reversed(found))[:limit]:                  # the list comes newest first
            item = _request("GET", f"{GMAIL}/messages/{ident}", headers=self._h(token),
                            params=[("format", "metadata")] + [("metadataHeaders", h) for h in ("From", "To", "Cc", "Subject", "Date", "Message-ID", "Auto-Submitted")])
            head = {h["name"].lower(): h["value"] for h in (item.get("payload") or {}).get("headers") or []}
            try:
                when = datetime.fromtimestamp(int(item["internalDate"]) / 1000, timezone.utc)
            except (KeyError, ValueError):
                try:
                    when = parsedate_to_datetime(head.get("date", ""))
                except (TypeError, ValueError):
                    continue
            out.append({"id": head.get("message-id") or ident, "from": _people(head.get("from", "")), "to": _people(head.get("to", ""), head.get("cc", "")),
                        "subject": head.get("subject", ""), "preview": item.get("snippet", ""), "at": when,
                        "automatic": head.get("auto-submitted", "no").lower() != "no"})
        return out

    def busy(self, token: str, start: datetime, end: datetime) -> list:
        answer = _request("POST", f"{GCAL}/freeBusy", headers=self._h(token),
                          json={"timeMin": _iso(start), "timeMax": _iso(end), "items": [{"id": "primary"}]})
        calendar = (answer.get("calendars") or {}).get("primary")
        if calendar is None or calendar.get("errors"):
            raise ProviderError("The calendar could not be read.")
        return [(a, b) for a, b in ((_parse(x.get("start")), _parse(x.get("end"))) for x in calendar.get("busy") or []) if a and b and b > a]

    def create_event(self, token: str, event: dict) -> str:
        answer = _request("POST", f"{GCAL}/calendars/primary/events", headers=self._h(token),
                          json={"summary": event["title"], "description": event["notes"], "location": event["location"],
                                "start": {"dateTime": _iso(event["start"])}, "end": {"dateTime": _iso(event["end"])}})
        if not answer.get("id"):
            raise ProviderError("The calendar entry was not made.")
        return answer["id"]

    def delete_event(self, token: str, event_id: str) -> None:
        _request("DELETE", f"{GCAL}/calendars/primary/events/{event_id}", headers=self._h(token))


class Microsoft(Provider):
    name = "microsoft"
    auth_url = "https://login.microsoftonline.com/common/oauth2/v2.0/authorize"
    token_url = "https://login.microsoftonline.com/common/oauth2/v2.0/token"
    scopes = ("offline_access", "openid", "email", "User.Read", "Mail.Read", "Calendars.ReadWrite")
    extra_auth = {"prompt": "select_account"}

    def _h(self, token):
        return {"Authorization": f"Bearer {token}", "Prefer": 'outlook.timezone="UTC"'}

    def address(self, token: str) -> str:
        me = _request("GET", f"{GRAPH}/me", headers=self._h(token))
        return str(me.get("mail") or me.get("userPrincipalName") or "").lower()

    def messages(self, token: str, since: datetime, limit: int) -> list:
        answer = _request("GET", f"{GRAPH}/me/messages", headers=self._h(token), params={
            "$filter": f"receivedDateTime gt {_iso(since)}", "$orderby": "receivedDateTime", "$top": min(limit, 100),
            "$select": "subject,from,toRecipients,ccRecipients,receivedDateTime,bodyPreview,internetMessageId,isDraft"})

        def address(entry):
            return str(((entry or {}).get("emailAddress") or {}).get("address") or "").strip().lower()
        out = []
        for item in answer.get("value") or []:
            when = _parse(item.get("receivedDateTime"))
            if item.get("isDraft") or not when:
                continue
            out.append({"id": item.get("internetMessageId") or item.get("id"), "from": [a for a in [address(item.get("from"))] if a],
                        "to": [a for a in (address(x) for x in (item.get("toRecipients") or []) + (item.get("ccRecipients") or [])) if a],
                        "subject": item.get("subject") or "", "preview": item.get("bodyPreview") or "", "at": when, "automatic": False})
        return out

    def busy(self, token: str, start: datetime, end: datetime) -> list:
        url, params, out = f"{GRAPH}/me/calendarView", {"startDateTime": _iso(start), "endDateTime": _iso(end), "$top": 200,
                                                        "$select": "start,end,showAs,isCancelled"}, []
        for _page in range(10):
            answer = _request("GET", url, headers=self._h(token), params=params)
            for item in answer.get("value") or []:
                if item.get("isCancelled") or item.get("showAs") in ("free", "workingElsewhere"):
                    continue
                a, b = _parse((item.get("start") or {}).get("dateTime", "")[:19]), _parse((item.get("end") or {}).get("dateTime", "")[:19])
                if a and b and b > a:
                    out.append((a, b))
            url, params = answer.get("@odata.nextLink"), None
            if not url:
                return out
            if not url.startswith(GRAPH):
                break
        raise ProviderError("The calendar has too many entries to read.")

    def create_event(self, token: str, event: dict) -> str:
        answer = _request("POST", f"{GRAPH}/me/events", headers=self._h(token), json={
            "subject": event["title"], "body": {"contentType": "text", "content": event["notes"]}, "location": {"displayName": event["location"]},
            "start": {"dateTime": _iso(event["start"])[:-1], "timeZone": "UTC"}, "end": {"dateTime": _iso(event["end"])[:-1], "timeZone": "UTC"}})
        if not answer.get("id"):
            raise ProviderError("The calendar entry was not made.")
        return answer["id"]

    def delete_event(self, token: str, event_id: str) -> None:
        _request("DELETE", f"{GRAPH}/me/events/{event_id}", headers=self._h(token))


PROVIDERS = {"google": Google(), "microsoft": Microsoft()}
