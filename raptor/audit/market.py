"""raptor/audit/market.py: "Market snapshot": who customers find when they search for what this company sells.

Built only from the Google searches the audit already ran (up to 5 phrases the person entered, plus the company's own name), so it costs no
extra searches. For each business that shows up it works out:
  - search visibility: 100 would mean first on every search, 0 means not in the top 20 on any (the average of (21 - position) / 20 over the
    searches), so it is a plain, repeatable number, not a guess;
  - how many of the searches it appeared in and its best position;
  - its Google map rating and review count when it showed in the map pack, and whether it pays for ads on these searches.
Directories, social networks and news sites are listed apart, because customers see them but they are not competitors.

Nothing is invented: a business that was not in the results is not shown, and a missing rating stays empty. The snapshot is a picture of one day
from one place, and the report says so. When fewer than 3 competitors were entered, the most visible businesses can be added to the competitor
comparison, marked "found by Raptor".
"""
from __future__ import annotations

import re
from statistics import median
from urllib.parse import urlparse

from .common import normalize_site, now_iso, registrable

DEPTH = 20                          # how deep Google results are read (search.RESULTS)
MAX_PLAYERS = 10

# Websites customers see on these searches that are not businesses competing for the sale: directories, listings, social, news, reference.
DIRECTORIES = {
    "google.com", "google.co.in", "youtube.com", "facebook.com", "instagram.com", "linkedin.com", "twitter.com", "x.com", "pinterest.com",
    "reddit.com", "quora.com", "wikipedia.org", "wikitravel.org", "wikiwand.com", "medium.com", "tumblr.com", "slideshare.net", "issuu.com",
    "scribd.com", "magzter.com", "yourstory.com", "prnewswire.com", "businesswire.com", "pressreader.com",
    "tripadvisor.com", "tripadvisor.in", "booking.com", "agoda.com", "expedia.com", "makemytrip.com", "goibibo.com", "yatra.com", "trivago.in",
    "trivago.com", "airbnb.com", "airbnb.co.in", "holidayiq.com", "thrillophilia.com", "tripoto.com", "compareretreats.com", "bookretreats.com",
    "justdial.com", "sulekha.com", "indiamart.com", "tradeindia.com", "yelp.com", "clutch.co", "g2.com", "capterra.com", "trustpilot.com",
    "goodfirms.co", "glassdoor.com", "ambitionbox.com", "naukri.com", "indeed.com", "crunchbase.com", "zaubacorp.com", "tofler.in",
    "amazon.in", "amazon.com", "flipkart.com", "olx.in",
    "indiatimes.com", "hindustantimes.com", "ndtv.com", "thehindu.com", "indianexpress.com", "forbes.com", "outlookindia.com", "outlooktraveller.com",
    "cntraveller.in", "travelandleisure.com", "lonelyplanet.com", "timeout.com", "tatlerasia.com", "mrandmrssmith.com", "virtuoso.com",
    "businesstoday.in", "livemint.com", "financialexpress.com", "moneycontrol.com", "news18.com", "firstpost.com", "deccanchronicle.com",
}
_DIRECTORY_WORDS = ("news", "times", "magazine", "directory", "listing", "reviews")


def is_directory(reg: str) -> bool:
    return reg in DIRECTORIES or any(w in reg.split(".")[0] for w in _DIRECTORY_WORDS)


def _host(link: str) -> str:
    try:
        return (urlparse(link or "").hostname or "").lower().removeprefix("www.")
    except ValueError:
        return ""


def _squash(text: str) -> str:
    return re.sub(r"[^a-z0-9]", "", (text or "").lower())


def _stem(reg: str) -> str:
    """'atmantan.com' -> 'atmantan': what a business's own name usually contains."""
    return _squash(reg.split(".")[0])


def _name_from_title(title: str, reg: str):
    """A page title's first part that contains the site's own name ('Atmantan: Luxury Wellness Retreat' -> 'Atmantan'); None for slogans and broken text,
    so the address is shown instead of a headline that is not the company's name."""
    if not title or "\ufffd" in title:
        return None
    stem = _stem(reg)
    for part in re.split(r"\s+[|\-\u2013\u2014\u00b7]\s+|:\s+", title):
        part = part.strip()
        if stem and 2 < len(part) <= 40 and stem in _squash(part):
            return part
    return None


def _points(position) -> int:
    return max(0, DEPTH + 1 - position) if position else 0


def build(inputs: dict, rankings: list, company_reviews: dict | None = None) -> dict:
    """-> the market snapshot for the report. rankings = search.run's rows (they carry `positions`); company_reviews = the google_reviews check."""
    reg, company = inputs["site"]["registrable"], inputs["company"]
    rows = [r for r in rankings if r.get("query")]
    if not rows:
        return {"available": False, "reason": "No searches could be run, so there is no market picture yet.", "generated_at": now_iso()}
    keyword_rows = [r for r in rows if r.get("kind") == "keyword"]
    use = keyword_rows or rows
    n = len(use)
    entered = {c["registrable"] for c in inputs.get("competitors", []) if c.get("registrable")}

    players: dict = {}

    def attach_place(p: dict, place: dict) -> None:
        p["in_map"] += 1
        if place.get("title") and (not p["name"] or _stem(p["registrable"]) in _squash(place["title"])):
            p["name"] = place["title"].split(" | ")[0].strip()[:60]       # a Google business name beats a page title (without its tagline)
        if place.get("rating") is not None and (p["reviews"] is None or (place.get("reviews") or 0) >= p["reviews"]):
            p["rating"], p["reviews"] = place.get("rating"), place.get("reviews") or 0

    def player(host: str):
        r = registrable(host)
        p = players.setdefault(r, {"registrable": r, "host": host, "name": None, "found_in": 0, "best": None, "points": 0, "in_map": 0, "rating": None,
                                   "reviews": None, "ads": 0, "kind": "directory" if is_directory(r) else "business"})
        return p

    for row in use:
        for reg_host, pos in (row.get("positions") or {}).items():
            p = player(reg_host)
            p["found_in"] += 1
            p["points"] += _points(pos)
            p["best"] = pos if p["best"] is None else min(p["best"], pos)
        for t in row.get("top") or []:
            if t.get("domain") and registrable(t["domain"]) in players and players[registrable(t["domain"])]["host"] in (registrable(t["domain"]), t["domain"]):
                players[registrable(t["domain"])]["host"] = t["domain"]
        for place in row.get("map_pack") or []:
            if place.get("domain"):
                attach_place(player(place["domain"]), place)
        for adv in row.get("advertisers") or []:
            player(adv)["ads"] += 1

    # map-pack businesses that list no website: matched to a business already seen when its name contains that business's own name
    for row in use:
        for place in row.get("map_pack") or []:
            if place.get("domain"):
                continue
            squashed = _squash(place.get("title"))
            owner = next((q for q in players.values() if q["kind"] == "business" and _stem(q["registrable"]) and _stem(q["registrable"]) in squashed), None)
            if owner:
                attach_place(owner, place)

    # a name to show: the Google business name, else the part of a page title that holds the site's own name, else the address
    for row in use:
        for t in row.get("top") or []:
            d = t.get("domain")
            if d and registrable(d) in players and not players[registrable(d)]["name"]:
                players[registrable(d)]["name"] = _name_from_title(t.get("title"), registrable(d))

    def shape(p: dict) -> dict:
        return {"name": p["name"] or p["registrable"], "host": p["host"], "registrable": p["registrable"], "is_company": p["registrable"] == reg,
                "entered": p["registrable"] in entered, "kind": p["kind"], "visibility": round(100 * p["points"] / (DEPTH * n)) if n else 0,
                "found_in": p["found_in"], "of": n, "best": p["best"], "in_map": p["in_map"], "rating": p["rating"], "reviews": p["reviews"], "ads": p["ads"]}

    shaped = sorted((shape(p) for p in players.values()), key=lambda s: (-s["visibility"], s["best"] if s["best"] is not None else 99, s["name"]))
    businesses = [s for s in shaped if s["kind"] == "business"]
    me = next((s for s in shaped if s["is_company"]), None)
    if me is None:
        me = {"name": company, "host": inputs["site"]["host"], "registrable": reg, "is_company": True, "entered": False, "kind": "business", "visibility": 0,
              "found_in": 0, "of": n, "best": None, "in_map": 0, "rating": None, "reviews": None, "ads": 0}
        if company_reviews and isinstance(company_reviews.get("evidence"), dict):
            me["rating"], me["reviews"] = company_reviews["evidence"].get("rating"), company_reviews["evidence"].get("reviews")
    elif company_reviews and me["rating"] is None and isinstance(company_reviews.get("evidence"), dict):
        me["rating"], me["reviews"] = company_reviews["evidence"].get("rating"), company_reviews["evidence"].get("reviews")

    top = [s for s in businesses if not s["is_company"]][: MAX_PLAYERS - 1]
    table = sorted(top + [me], key=lambda s: (-s["visibility"], s["best"] if s["best"] is not None else 99, s["name"]))
    directories = [s for s in shaped if s["kind"] == "directory"][:6]

    gaps = []
    for row in use:
        pos = row.get("position")
        if pos is None or pos > 10:
            leader = next((t for t in row.get("top") or [] if t.get("domain") and not is_directory(registrable(t["domain"])) and registrable(t["domain"]) != reg), None)
            gaps.append({"query": row["query"], "position": pos, "leader": leader["domain"] if leader else None})

    pack_ratings, pack_reviews = [], []
    seen = set()
    for row in use:
        for place in row.get("map_pack") or []:
            key = place.get("domain") or place.get("title")
            if key and key not in seen and place.get("rating") is not None:
                seen.add(key)
                pack_ratings.append(float(place["rating"]))
                pack_reviews.append(int(place.get("reviews") or 0))
    benchmark = None
    if pack_ratings:
        benchmark = {"businesses": len(pack_ratings), "median_rating": round(median(pack_ratings), 1), "median_reviews": int(median(pack_reviews)),
                     "most_reviews": max(pack_reviews), "company_rating": me["rating"], "company_reviews": me["reviews"]}

    advertisers = sorted({s["host"] for s in shaped if s["ads"] and s["registrable"] != reg and s["kind"] == "business"})
    ad_searches = sum(1 for r in use if r.get("advertisers"))

    lead = [s for s in businesses if not s["is_company"]][:3]
    if lead:
        headline = "Across %d search%s, the businesses customers see most are %s." % (
            n, "" if n == 1 else "es", ", ".join("%s (%d%%)" % (s["name"], s["visibility"]) for s in lead))
    else:
        headline = "No other businesses stood out across these searches."
    headline += " This company appeared in %d of %d search%s with a visibility of %d%%." % (me["found_in"], n, "" if n == 1 else "es", me["visibility"])
    note = None
    if not keyword_rows:
        note = "Only the company's own name was searched, so this is not yet a market view. Enter up to 5 phrases customers would search to see the market."

    return {"available": True, "headline": headline, "note": note, "searches": [r["query"] for r in use], "kind": "keywords" if keyword_rows else "brand",
            "searched_from": next((r.get("location") for r in use if r.get("location")), None), "date": use[0].get("date"),
            "players": table, "directories": directories, "gaps": gaps, "benchmark": benchmark,
            "ads": {"searches_with_ads": ad_searches, "of": n, "advertisers": advertisers[:8]}, "generated_at": now_iso(),
            "how": "Visibility is the average over these searches of how high a business ranked in Google's top %d: 100 means first on every search and 0 means "
                   "in the top %d on none. Map ratings are shown only for businesses that appeared in Google's map pack. A snapshot of one day from one place." % (DEPTH, DEPTH)}


def suggest_competitors(market: dict, inputs: dict, limit: int) -> list:
    """The most visible businesses that are not the company, not entered already and not directories, as site dicts marked auto, for the comparison."""
    if limit <= 0 or not market or not market.get("available"):
        return []
    have = {c.get("registrable") for c in inputs.get("competitors", [])} | {inputs["site"]["registrable"]}
    out = []
    for p in market.get("players", []):
        if len(out) >= limit:
            break
        if p["is_company"] or p["kind"] != "business" or p["registrable"] in have or p["found_in"] == 0:
            continue
        site = normalize_site(p["host"])
        if site:
            site["auto"] = True
            out.append(site)
    return out
