"""raptor/search_router.py: web search for the Raptor desktop app (prospect search, email and person finders, competitor radar).

The search keys (raptor/serp.py: Bright Data, then SerpAPI) live here on the server so they never ship inside the desktop app. Who may search: a signed-in Raptor user, checked
by the same Supabase sign-in check every other Raptor route uses (raptor_auth.get_current_user). Each user is limited per minute and per day so
one account cannot drain the shared search quota.

Mounted at /api/raptor/search:  GET /api/raptor/search?query=...   with   Authorization: Bearer <the user's Supabase token>
Returns SerpAPI's JSON, or Bright Data's answer written the same way (the desktop reads organic_results, ads, local_results).

Needs on this service: BRIGHTDATA_API_KEY + BRIGHTDATA_ZONE, or SERPAPI_KEY (more keys: SERPAPI_KEYS), or both.
"""
import logging
import threading
import time
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException

from . import serp
from .utility.raptor_auth import get_current_user, require_feature

log = logging.getLogger("raptor_search")

router = APIRouter()

PER_MINUTE = 40
PER_DAY = 600
MAX_QUERY = 500
MAX_LOCATION = 120
MAX_START = 90                 # result pages: start = 0, 10, ... 90

_calls: dict = {}          # user id -> list of call times (monotonic seconds), newest last
_calls_lock = threading.Lock()


def _check_limits(user_id: str, now: float) -> None:
    """Raises 429 if this user searched too often. Records the call otherwise. Resets when the server restarts, which is fine for a safety limit."""
    with _calls_lock:
        recent = [t for t in _calls.get(user_id, []) if now - t < 86400]
        if len(recent) >= PER_DAY:
            raise HTTPException(status_code=429, detail="Daily search limit reached. It resets within 24 hours.")
        if sum(1 for t in recent if now - t < 60) >= PER_MINUTE:
            raise HTTPException(status_code=429, detail="Too many searches. Try again in a minute.")
        recent.append(now)
        _calls[user_id] = recent
        if len(_calls) > 5000:                      # keep memory bounded: forget users with no call today
            for uid in [u for u, ts in _calls.items() if not ts or now - ts[-1] >= 86400]:
                _calls.pop(uid, None)


@router.get("")
def search(query: str, location: Optional[str] = None, gl: Optional[str] = None, start: Optional[int] = None, engine: Optional[str] = None,
           user_id: str = Depends(get_current_user)):
    """`location` ("Pune, Maharashtra, India") and `gl` (a two-letter country code) ask Google for that place; both are optional.
    `start` asks for a later page of results (10 = the second). `engine=maps` searches Google Maps listings instead of web pages; the place
    then belongs in the query itself. Each page and each Maps search counts as one search."""
    query = (query or "").strip()
    if not query or len(query) > MAX_QUERY:
        raise HTTPException(status_code=400, detail="Invalid query")
    location = " ".join((location or "").split())[:MAX_LOCATION] or None
    gl = (gl or "").strip().lower()
    gl = gl if len(gl) == 2 and gl.isalpha() else None
    if engine not in (None, "", "maps"):
        raise HTTPException(status_code=400, detail="Unknown search engine")
    start = start if isinstance(start, int) and 0 < start <= MAX_START else None

    if not serp.configured():
        raise HTTPException(status_code=500, detail="Search is not set up on the server yet.")

    # searches cost money: only plans with the desktop engine (and the earlier plans) may make them
    require_feature(user_id, "desktop_engine", "Prospect search is part of Raptor Core and above. See https://shoonyaorigins.com/ventures/raptor/pricing/")
    _check_limits(user_id, time.monotonic())

    params = {"q": query}
    if engine == "maps":
        params.update({"engine": "google_maps", "type": "search"})
    else:
        if location:
            params["location"] = location
        if gl:
            params["gl"] = gl
        if start:
            params["start"] = start
    try:
        return serp.search(params, timeout=20, patient=False)
    except serp.SerpError as e:
        log.error("Search failed (%s): %s", e.kind, e)
        if e.kind == "used_up":
            raise HTTPException(status_code=503, detail="Raptor's searches for this month are used up. Please try again later.")
        raise HTTPException(status_code=502, detail="Upstream search request failed")
