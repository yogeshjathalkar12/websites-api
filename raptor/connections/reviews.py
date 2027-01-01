"""Google reviews: the public star rating, the number of reviews and the latest written reviews of a business, through the official
Places API. Two ways to connect:
  * just the company's name or its Google Maps link: read with RAPTOR'S key (GOOGLE_PLACES_API_KEY on the server), once a day, and at most
    PLACES_CHECKS_PER_DAY lookups a day over all customers (default 30: Google gives 1,000 of these a month free, then bills us);
  * with the customer's OWN Google key: on their bill, every hour. It is stored encrypted and never shown again.
Without GOOGLE_PLACES_API_KEY only the second way is offered, as before. Both see the same public data: Google's five latest reviews.

Per sync: one Place Details request."""
from __future__ import annotations

import json
import os
import re
import time
from datetime import datetime, timezone
from typing import Optional
from urllib.parse import unquote_plus, urlparse

import httpx

from . import net
from .registry import ConnectResult, Connector, ConnectorError, Field, Signal, register

API = "https://places.googleapis.com/v1"
_PLACE_ID = re.compile(r"^ChIJ[0-9A-Za-z_-]{10,}$")
DETAIL_FIELDS = "id,displayName,formattedAddress,rating,userRatingCount,googleMapsUri,reviews"


SHARED_INTERVAL = 24 * 3600
_MAPS_SHORT = ("maps.app.goo.gl", "goo.gl", "g.page", "share.google")
_used = {"day": "", "n": 0}          # lookups made today with our key (in memory: a restart starts the day again)
_seen: dict = {}                     # place -> (when, details): connecting reads a place once, not twice


def shared_key() -> str:
    return (os.environ.get("GOOGLE_PLACES_API_KEY") or "").strip()


def _take_shared() -> bool:
    """Counts one lookup with our key; False when today's are used up."""
    try:
        limit = int(os.environ.get("PLACES_CHECKS_PER_DAY") or 30)
    except ValueError:
        limit = 30
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    if _used["day"] != today:
        _used.update(day=today, n=0)
    if _used["n"] >= limit:
        return False
    _used["n"] += 1
    return True


def _is_google(host: str) -> bool:
    return bool(re.match(r"^(www\.|maps\.)?google\.[a-z]{2,3}(\.[a-z]{2})?$", host))


def from_link(text: str) -> str:
    """A Google Maps link -> the business name in it (or its Place ID). Anything that is not a link comes back unchanged."""
    text = (text or "").strip()
    bare = re.match(r"^(maps\.app\.goo\.gl|goo\.gl|g\.page|(www\.|maps\.)?google\.[a-z.]{2,6})/", text, re.I)
    if bare:
        text = "https://" + text
    if not re.match(r"^https?://", text, re.I):
        return text
    url = "https://" + text.split("://", 1)[1]
    for _ in range(4):
        parsed = urlparse(url)
        host = (parsed.hostname or "").lower()
        if _is_google(host):
            place = re.search(r"[?&](?:query_place_id|place_id|placeid)=([\w-]+)", url) or re.search(r"place_id:([\w-]+)", url)
            if place and _PLACE_ID.match(place.group(1)):
                return place.group(1)
            name = re.search(r"/maps/(?:place|search)/([^/@?]+)", url) or re.search(r"[?&](?:q|query)=([^&]+)", url)
            if name and unquote_plus(name.group(1)).strip():
                return unquote_plus(name.group(1)).strip()
            break
        if host not in _MAPS_SHORT:
            break
        try:                                 # a short link: only where it points is read, never the page
            resp = httpx.get(net.assert_public_url(url, _MAPS_SHORT), timeout=15, follow_redirects=False)
        except httpx.HTTPError:
            raise ConnectorError("Could not reach Google right now. Try again in a minute.")
        target = (resp.headers.get("location") or "") if resp.status_code in (301, 302, 303, 307, 308) else ""
        if not target:
            break
        url = str(httpx.URL(url).join(target))
    raise ConnectorError("Raptor could not read a business from that link. Type the business name with its city instead.")


def _headers(key: str, fields: str) -> dict:
    return {"X-Goog-Api-Key": key, "X-Goog-FieldMask": fields, "Content-Type": "application/json"}


def _check(resp: httpx.Response) -> dict:
    if resp.status_code == 200:
        return resp.json()
    if resp.status_code == 403:
        raise ConnectorError("Google did not accept this key. Make sure “Places API (New)” is turned on and billing is enabled for that Google Cloud project, and that the key is not limited to other APIs.")
    if resp.status_code == 400:
        raise ConnectorError("Google did not accept this key or place. Check the key and try again.")
    if resp.status_code == 404:
        raise ConnectorError("No business was found for that place. Search again with the business name and city.")
    if resp.status_code == 429:
        raise ConnectorError("Google's limit for your key is used up. It resets by itself; try again later.")
    raise ConnectorError("Google did not accept the request (%s)." % resp.status_code)


def find_place(key: str, text: str) -> str:
    text = (text or "").strip()
    if _PLACE_ID.match(text):
        return text
    if len(text) < 3:
        raise ConnectorError("Type the business name and city, or paste its Place ID.")
    try:
        resp = httpx.post(f"{API}/places:searchText", json={"textQuery": text[:200]}, headers=_headers(key, "places.id,places.displayName,places.formattedAddress"), timeout=20)
    except httpx.HTTPError:
        raise ConnectorError("Could not reach Google right now. Try again in a minute.")
    places = _check(resp).get("places") or []
    if not places:
        raise ConnectorError("No business was found for that. Try the business name with the city, or paste its Place ID.")
    return places[0]["id"]


def place_details(key: str, place_id: str) -> dict:
    try:
        resp = httpx.get(f"{API}/places/{place_id}", headers=_headers(key, DETAIL_FIELDS), timeout=20)
    except httpx.HTTPError:
        raise ConnectorError("Could not reach Google right now. Try again in a minute.")
    return _check(resp)


def _time(raw) -> Optional[datetime]:
    try:
        return datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
    except ValueError:
        return None


class GoogleReviews(Connector):
    provider = "google_reviews"
    channel = "reviews"
    title = "Google reviews"
    description = "Watch your star rating and read new reviews as they arrive."
    category = "data"
    fields = [
        Field("place", "Business", "for example: Acme Interiors, Pune", "The business name with its city, or the Place ID."),
        Field("api_key", "Your Google API key", "AIza…", "Stored encrypted and never shown again.", secret=True),
    ]
    help = [
        "Only with your own key: in Google Cloud, use a project of yours with billing turned on, and enable “Places API (New)”.",
        "Create an API key (APIs and Services, Credentials). It stays on your own Google bill: a check costs a fraction of a rupee.",
        "Paste the key and the business name with its city. Raptor then reads the public rating and the latest reviews.",
        "Google shows up to five recent reviews per check. Raptor keeps each one it sees, so the list grows over time.",
    ]
    min_sync_interval = 3600

    def form_fields(self) -> list:
        if not shared_key():
            return self.fields
        return [Field("place", "Business name or Google Maps link", "for example: Acme Interiors, Pune", "The business name with its city, or the link you get from Share in Google Maps."),
                Field("api_key", "Your own Google API key", "leave empty to start", "Without a key Raptor checks once a day. With your own key it checks every hour. Stored encrypted and never shown again.", secret=True, required=False)]

    def describe(self) -> dict:
        out = super().describe()
        if shared_key():
            out["help"] = ["Type your company name with its city, or paste its Google Maps link, and press Connect. That is all you need.",
                           "Google shows up to five recent reviews per check. Raptor keeps each one it sees, so the list grows over time.",
                           "To check every hour: in Google Cloud, turn on “Places API (New)” in a project of yours with billing, create an API key and paste it below."]
        return out

    def interval_for(self, connection: dict) -> int:
        return SHARED_INTERVAL if (connection.get("config") or {}).get("shared_key") else self.min_sync_interval

    def connect(self, inputs: dict) -> ConnectResult:
        key = (inputs.get("api_key") or "").strip()
        shared = not key and bool(shared_key())
        if not shared and len(key) < 20:
            raise ConnectorError("Paste your Google API key.")
        place = from_link(inputs.get("place") or "")
        if shared:
            if len(place) < 3:
                raise ConnectorError("Type the business name and city, or paste its Google Maps link.")
            if not _take_shared():
                raise ConnectorError("Raptor's free Google lookups for today are used up. Try again tomorrow, or add your own Google key to connect now.")
            key = shared_key()
        try:
            place_id = find_place(key, place)
            data = place_details(key, place_id)
        except ConnectorError as err:
            if shared and ("key" in str(err)):       # our key, so nothing the customer can repair
                raise ConnectorError("Google lookups are not working on Raptor's side right now. Try again later, or add your own Google key.")
            raise
        if shared:
            _seen[place_id] = (time.monotonic(), data)
        name = (data.get("displayName") or {}).get("text") or "Your business"
        return ConnectResult(external_id=place_id, label=name[:100],
                             secret=json.dumps({"shared": True} if shared else {"api_key": key}),      # our own key is never written to the database
                             config={"shared_key": shared, "place_id": place_id, "address": data.get("formattedAddress", ""), "maps_url": data.get("googleMapsUri", "")})

    def _shared_details(self, place_id: str) -> Optional[dict]:
        when, data = _seen.pop(place_id, (0, None))
        if data is not None and time.monotonic() - when < 300:
            return data
        if not shared_key() or not _take_shared():
            return None
        try:
            return place_details(shared_key(), place_id)
        except ConnectorError as err:
            if "No business was found" in str(err):
                raise
            return None                              # our key or Google is having a bad day: not the customer's fault

    def sync(self, connection: dict, secret: Optional[str]) -> list:
        try:
            saved = json.loads(secret or "{}") or {}
        except ValueError:
            saved = {}
        if saved.get("shared"):
            data = self._shared_details(connection["external_id"])
            if data is None:
                return []                            # not today: the numbers already read stay, tomorrow goes on
        elif saved.get("api_key"):
            data = place_details(saved["api_key"], connection["external_id"])
        else:
            raise ConnectorError("This connection has no saved key. Remove it and add it again.")
        now = datetime.now(timezone.utc)
        day = now.strftime("%Y-%m-%d")
        out = []
        entity = {"place": (data.get("displayName") or {}).get("text", ""), "maps_url": data.get("googleMapsUri", "")}
        if isinstance(data.get("rating"), (int, float)):
            out.append(Signal("metric", "rating", float(data["rating"]), entity=entity, occurred_at=now, dedupe_key=f"rating:{day}"))
        if isinstance(data.get("userRatingCount"), (int, float)):
            out.append(Signal("metric", "review_count", float(data["userRatingCount"]), entity=entity, occurred_at=now, dedupe_key=f"review_count:{day}"))
        for review in data.get("reviews") or []:
            rid = review.get("name")
            text = ((review.get("text") or review.get("originalText") or {}).get("text") or "").strip()
            stars = review.get("rating")
            if not rid or not isinstance(stars, (int, float)):
                continue
            out.append(Signal("mention", "review", float(stars), text_value=text[:1500],
                              entity={"author": (review.get("authorAttribution") or {}).get("displayName", ""), "rating": stars, "maps_url": data.get("googleMapsUri", "")},
                              occurred_at=_time(review.get("publishTime")) or now, dedupe_key=f"review:{rid}"))
        return out


register(GoogleReviews())
