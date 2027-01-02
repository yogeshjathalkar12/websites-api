"""raptor/serp.py: one place that asks Google for results, through whichever search service can answer.

Used by search_router.py (the desktop app's searches) and audit/search.py (the Company Audit). Callers give SerpAPI's parameters and get SerpAPI's
answer shape, whoever answered, so nothing else has to know which service was used.

Order:
  1. Bright Data, when BRIGHTDATA_API_KEY and BRIGHTDATA_ZONE are set. Its 5,000 free searches a month do NOT stop by themselves: afterwards it goes
     on and bills the account. So the free searches left are asked first (the key needs the "Finance" or "Admin" permission for that) and Raptor
     stops at RESERVE. When that question cannot be answered, Bright Data is not used at all.
  2. SerpAPI: SERPAPI_KEY, then every key in SERPAPI_KEYS (separated by commas). A key with no searches left is rested and the next one is asked.
Keys are never logged or returned.

What Bright Data is NOT used for: a company's position in Google (search(steady=True)). Compared on 2027-01-02 with SerpAPI's answers for one company, Google
showed Bright Data's visitors a different first page nearly every time (the company #1 in one and nowhere in the next), so a position read there would be a
claim we cannot show. Finding companies, Google Maps listings and news were right.
"""
from __future__ import annotations

import logging
import os
import re
import threading
import time
from urllib.parse import urlencode, urlsplit, quote

import requests

log = logging.getLogger("raptor_serp")

SERPAPI_URL = "https://serpapi.com/search.json"
BRIGHT_URL = "https://api.brightdata.com/request"
BRIGHT_CREDITS_URL = "https://api.brightdata.com/trials/free_tier"
RESERVE = 50                  # free Bright Data searches never touched, so that two servers asking at once cannot run into paid ones
CREDITS_FOR = 300             # seconds an answer about the free searches is trusted
CREDITS_EVERY = 25            # ... and at most this many searches
REST_EMPTY = 6 * 3600         # a SerpAPI key without searches, or refused, is asked again after this
REST_BUSY = 300               # a key that is only going too fast
RETRY_AFTER = 16              # Bright Data refuses the same question for 15 seconds after Google refused it
COUNTRY = {"india": "in", "united states": "us", "usa": "us", "united kingdom": "gb", "uk": "gb", "nigeria": "ng", "united arab emirates": "ae", "uae": "ae",
           "singapore": "sg", "australia": "au", "canada": "ca", "germany": "de", "france": "fr", "spain": "es", "south africa": "za", "kenya": "ke"}

_lock = threading.Lock()
_rest: dict = {}              # key -> time until which it is left alone
_credits = {"left": None, "at": 0.0, "since": 0}


class SerpError(Exception):
    """A plain-words reason. kind: not_set | used_up | failed"""

    def __init__(self, kind: str, message: str):
        super().__init__(message)
        self.kind = kind


def serpapi_keys() -> list:
    out = []
    for k in ((os.getenv("SERPAPI_KEY") or "") + "," + (os.getenv("SERPAPI_KEYS") or "")).split(","):        # several keys may stand in either
        k = k.strip().strip("\"'")
        if k and k not in out:
            out.append(k)
    return out


def _bright():
    key, zone = (os.getenv("BRIGHTDATA_API_KEY") or "").strip(), (os.getenv("BRIGHTDATA_ZONE") or "").strip()
    return (key, zone) if key and zone else None


def configured() -> bool:
    return bool(_bright() or serpapi_keys())


# ---- Bright Data ------------------------------------------------------------------------------------------------------------------------------

def _take_free(key: str, count: int) -> bool:
    """True when `count` more searches are certainly still free. They are counted at once."""
    with _lock:
        now = time.monotonic()
        if _credits["left"] is None or now - _credits["at"] > CREDITS_FOR or _credits["since"] >= CREDITS_EVERY:
            try:
                r = requests.get(BRIGHT_CREDITS_URL, headers={"Authorization": "Bearer " + key}, timeout=10)
                body = r.json() if r.status_code == 200 else {}
                left = int(body["left_credits"]) if body.get("is_enabled") else 0
                if r.status_code != 200:
                    log.warning("Bright Data would not say how many free searches are left (HTTP %s); not used. The key needs the Finance permission.", r.status_code)
            except (requests.RequestException, ValueError, KeyError, TypeError, AttributeError) as e:
                log.warning("Bright Data's free searches could not be read (%s); not used", type(e).__name__)
                left = 0
            _credits.update(left=left, at=now, since=0)
        if _credits["left"] - _credits["since"] - count < RESERVE:
            return False
        _credits["since"] += count
        return True


def _bright_urls(params: dict) -> list:
    """The Google address(es) for one question. Google gives ten results a page, so 20 results are two pages (two searches)."""
    engine, q = params.get("engine") or "google", str(params.get("q") or "")
    gl = params.get("gl") or COUNTRY.get(str(params.get("location") or "").split(",")[-1].strip().lower())      # without it Google answers as in the USA
    extra = {**({"gl": gl} if gl else {}), "hl": params.get("hl") or "en"}
    if engine == "google_maps":
        return ["https://www.google.com/maps/search/%s/?%s" % (quote(q, safe=""), urlencode({**extra, "brd_json": 1}))]
    base = {"q": q, **extra, "brd_json": 1}
    if engine == "google_news":
        return ["https://www.google.com/search?" + urlencode({**base, "tbm": "nws"})]
    if engine != "google":
        return []
    if params.get("location"):
        base["uule"] = ",".join(x.strip() for x in str(params["location"]).split(",") if x.strip())
    first = int(params.get("start") or 0)
    pages = 2 if int(params.get("num") or 10) > 10 else 1
    return ["https://www.google.com/search?" + urlencode({**base, **({"start": first + 10 * i} if first + i else {})}) for i in range(pages)]


def _number(value, kind):
    try:
        return kind(str(value).replace(",", "").strip("() "))
    except (TypeError, ValueError):
        return None


def _list(data: dict, name: str) -> list:
    v = data.get(name)
    return [x for x in v if isinstance(x, dict)] if isinstance(v, list) else []


def _link(r: dict) -> str:
    """The page's own address. Google hides many behind google.com/goto; where Bright Data could not open one, the website's name is still printed
    beside the result, so the website (without the page) is given. Nothing is given when even that is missing."""
    link = str(r.get("link") or r.get("url") or "")
    if link.startswith("/"):
        link = "https://www.google.com" + link
    if not re.match(r"https?://(www\.)?google\.[a-z.]+/(goto|url)\?", link):
        return link
    m = re.match(r"(https?://)?((?:[\w-]+\.)+[a-zA-Z]{2,})(?![\w+])", str(r.get("display_link") or ""))
    return ((m.group(1) or "https://") + m.group(2) + "/") if m else ""


def _place(p: dict, i: int, rounded: bool = False) -> dict:
    """`rounded`: the small list inside a web search, where Google writes "1.4K" and Bright Data reads it as 1,400 or as 14,000. Such a count is left out."""
    site = p.get("site") or p.get("website") or p.get("link") or ""
    site = "" if "google." in urlsplit(str(site)).netloc or str(site).startswith("/") else site               # Google's own link is not the company's website
    kind = p.get("type") or p.get("category") or p.get("categories")
    if isinstance(kind, list):
        kind = kind[0] if kind else None
    if isinstance(kind, dict):
        kind = kind.get("title")
    reviews = _number(p.get("reviews_cnt") if p.get("reviews_cnt") is not None else p.get("reviews"), int)
    if rounded and reviews and reviews >= 1000 and reviews % 100 == 0:
        reviews = None
    out = {"position": i, "title": p.get("name") or p.get("title"), "website": site or None, "phone": p.get("phone"), "address": p.get("address"),
           "type": kind, "description": p.get("description"), "rating": _number(p.get("rating"), float), "reviews": reviews}
    return {k: v for k, v in out.items() if v not in (None, "")}


def _as_serpapi(params: dict, pages: list) -> dict:
    """Bright Data's answer written the way SerpAPI writes it (only the parts Raptor reads)."""
    engine, first = params.get("engine") or "google", int(params.get("start") or 0)
    if engine == "google_maps":
        rows = [r for d in pages for r in (_list(d, "organic") or _list(d, "places") or _list(d, "snack_pack"))]
        return {"local_results": [_place(r, i) for i, r in enumerate(rows, 1) if r.get("name") or r.get("title")]}
    if engine == "google_news":
        rows = [r for d in pages for r in (_list(d, "news") or _list(d, "organic"))]
        return {"news_results": [{"position": i, "title": r.get("title"), "link": _link(r), "source": {"name": r.get("source") or ""}, "date": r.get("date") or "",
                                  "snippet": r.get("description") or ""} for i, r in enumerate(rows, 1)]}
    organic, seen = [], set()
    for d in pages:
        for r in _list(d, "organic"):
            link = _link(r)
            if not link or (link, r.get("title")) in seen:
                continue
            seen.add((link, r.get("title")))
            organic.append({"position": first + len(organic) + 1, "title": r.get("title") or "", "link": link, "displayed_link": r.get("display_link") or "",
                            "snippet": r.get("description") or ""})
    out = {"organic_results": organic}
    top = pages[0]
    ads = [{"position": i, "title": a.get("title") or "", "link": _link(a), "displayed_link": a.get("display_link") or "", "description": a.get("description") or ""}
           for i, a in enumerate([a for d in pages for a in _list(d, "top_ads") + _list(d, "bottom_ads")], 1)]
    if ads:
        out["ads"] = ads
    pack = [_place(p, i, rounded=True) for i, p in enumerate([p for p in _list(top, "snack_pack") if not p.get("sponsored")], 1)]
    if pack:
        out["local_results"] = {"places": pack}
    return out


def _bright_page(conf, url: str, timeout: float, patient: bool = True):
    """One page -> (answer or None, was it only refused for now?)"""
    body = {"zone": conf[1], "url": url, "format": "raw"}
    if patient and "site%3A" in url:                                                                 # a search for pages OF one site (a person's profile): the full address is the point.
        body["headers"], timeout = {"x-unblock-resolve-links": "all"}, max(timeout, 75)  # Opening Google's links takes about a minute, so only then.
    elif patient and "/maps/" in url:
        timeout = max(timeout, 90)                                                       # a Maps list often takes 30 to 60 seconds
    try:
        r = requests.post(BRIGHT_URL, headers={"Authorization": "Bearer " + conf[0]}, json=body, timeout=timeout)
        why = str(r.headers.get("x-brd-error-code") or "")
        data = r.json() if r.status_code == 200 else None
    except (requests.RequestException, ValueError) as e:
        why, data = (why if isinstance(e, ValueError) else type(e).__name__), None
    if isinstance(data, dict) and set(data) & {"organic", "general", "news", "snack_pack", "places"}:
        return data, False
    log.warning("Bright Data gave no usable answer (%s)", why[:60] or "no reason given")
    return None, why in ("captcha", "failed_query_rejected", "verifying", "")


def _ask_bright(params: dict, timeout: float, patient: bool = True):
    """-> the answer, or None when Bright Data cannot be used for this (the next service is asked)."""
    conf, urls = _bright(), _bright_urls(params)
    if not conf or not urls or not _take_free(conf[0], len(urls)):
        return None
    pages = []
    for url in urls:
        data, for_now = _bright_page(conf, url, timeout, patient)
        if data is None and for_now and patient and not _serpapi_ready():                            # nobody else can answer: wait and ask once more
            time.sleep(RETRY_AFTER)
            data, _ = _bright_page(conf, url, timeout) if _take_free(conf[0], 1) else (None, False)
        if data is None:
            if pages:
                break                                                                    # the first page is there: better ten results than none
            return None
        pages.append(data)
    out = _as_serpapi(params, pages)
    if params.get("engine") == "google_maps" and not out["local_results"] and _take_free(conf[0], 1):
        # Maps opens ONE matching place directly and Bright Data then sends nothing: Google's list of local businesses does have it
        data, _ = _bright_page(conf, "https://www.google.com/search?" + urlencode({"q": params.get("q") or "", "tbm": "lcl", "hl": "en", "gl": params.get("gl") or "in", "brd_json": 1}), timeout)
        if data:
            out = {"local_results": [_place(r, i, rounded=True) for i, r in enumerate(_list(data, "organic") or _list(data, "snack_pack"), 1) if r.get("name") or r.get("title")]}
    return out


# ---- SerpAPI ----------------------------------------------------------------------------------------------------------------------------------

def _serpapi_ready() -> bool:
    now = time.monotonic()
    return any(_rest.get(k, 0) <= now for k in serpapi_keys())


def _ask_serpapi(params: dict, timeout: float) -> dict:
    keys = serpapi_keys()
    if not keys:
        if not _bright():
            raise SerpError("not_set", "Search is not set up on the server yet.")
        empty = (_credits["left"] or 0) - _credits["since"] <= RESERVE
        raise SerpError("used_up" if empty else "failed", "The free searches of this month are used up." if empty else "The search service did not answer.")
    now, problem = time.monotonic(), None
    for key in keys:
        if _rest.get(key, 0) > now:
            continue
        try:
            r = requests.get(SERPAPI_URL, params={**params, "api_key": key}, timeout=timeout)
        except requests.RequestException as e:                                           # the service is down: another key would not help
            raise SerpError("failed", "The search service did not answer (%s)." % type(e).__name__)
        if r.status_code in (401, 403, 429):
            try:
                words = str((r.json() or {}).get("error") or "").lower()
            except (ValueError, AttributeError):
                words = ""
            busy = r.status_code == 429 and "run out" not in words
            _rest[key] = now + (REST_BUSY if busy else REST_EMPTY)
            problem = "The search service answered HTTP %d." % r.status_code
            continue
        if r.status_code != 200:
            raise SerpError("failed", "The search service answered HTTP %d." % r.status_code)
        try:
            return r.json()
        except ValueError:
            raise SerpError("failed", "The search service gave an answer that could not be read.")
    raise SerpError("used_up", problem or "The searches of this month are used up.")


def search(params: dict, timeout: float = 30.0, steady: bool = False, patient: bool = True) -> dict:
    """One question to Google. `steady`: the order of the results will be told to somebody, so only SerpAPI may answer.
    `patient=False`: somebody is waiting (the desktop app gives up after 15 seconds), so nothing is asked twice or the slow way. `params` are SerpAPI's (engine, q, location, gl, start, num). Raises SerpError with a plain-words reason."""
    if not configured():
        raise SerpError("not_set", "Search is not set up on the server yet.")
    answer = None if steady else _ask_bright(params, timeout, patient)
    return answer if answer is not None else _ask_serpapi(params, timeout)
