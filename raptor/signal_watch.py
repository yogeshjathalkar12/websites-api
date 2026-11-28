"""raptor/signal_watch.py: signs worth acting on, from the public pages of companies a team chose to watch.

db/migrations/2026-12-01_c_company_signals.sql. Run from the scheduled automation call (crm/automations_router.py).

For each watched company with a website: the home page and the careers, news and about pages it links to are read at most every three days.
Only lines that are NEW since the last visit are looked at, and only plain word rules decide (hiring, funding, expansion, a new leader), so
every signal is a sentence that is really on the page. The first visit only remembers what the page says. No AI.

It uses the audit's safe fetcher (public addresses only, identifies itself, stops when a site refuses) and follows robots.txt.
"""
import hashlib
import logging
import os
import re
import time
from datetime import datetime, timedelta, timezone
from typing import Optional
from urllib.parse import urljoin, urlparse

from supabase import Client, create_client

from raptor.audit import fetcher
from raptor.competitor_watch import _allowed, _paid_organizations, _when, read_page

logger = logging.getLogger("signal_watch")

SUPABASE_URL = os.environ.get("CRM_SUPABASE_URL") or os.environ.get("SUPABASE_URL")
SUPABASE_KEY = os.environ.get("CRM_SUPABASE_KEY") or os.environ.get("SUPABASE_KEY")      # service_role key, not the public one
supabase: Optional[Client] = create_client(SUPABASE_URL, SUPABASE_KEY) if SUPABASE_URL and SUPABASE_KEY else None

COMPANIES_PER_RUN = 20
SECONDS_PER_RUN = 35
EVERY = timedelta(days=3)
SLOW_EVERY = timedelta(days=14)      # after repeated failures
GIVE_UP_AFTER = 5
PER_COMPANY = 8

_PAGES = {
    "careers": re.compile(r"/(careers?|jobs?|join[-_ ]?us|work[-_ ]with[-_ ]us|openings|vacancies|hiring)(?:[./?#_-]|$)", re.I),
    "news": re.compile(r"/(news|press|newsroom|media|press[-_ ]releases?|blog|announcements?|updates)(?:[./?#_-]|$)", re.I),
    "about": re.compile(r"/(about|about[-_ ]us|company|who[-_ ]we[-_ ]are|team|leadership)(?:[./?#_-]|$)", re.I),
}
_ROLE = r"(?:engineer|developer|manager|executive|representative|designer|analyst|consultant|specialist|associate|director|intern|officer|architect|lead|accountant|recruiter)"
_RULES = [
    ("funding", re.compile(r"\b(?:raise[sd]?|secure[sd]?|bag(?:s|ged)?|close[sd]?|announce[sd]?)\b.{0,80}\b(?:funding|funds|round|series\s?[a-f]\b|seed|investment|capital)"
                           r"|\bseries\s?[a-f]\s+(?:funding|round)\b|\bfunding round\b", re.I)),
    ("leadership", re.compile(r"\b(?:appoint(?:s|ed)?|welcomes?|announce[sd]?|joins? (?:us )?as|named|promot(?:es|ed))\b.{0,90}\b(?:ceo|cto|cfo|coo|cmo|cro|chief [a-z]+ officer|vice president|vp\b|head of|managing director|president|co-?founder)", re.I)),
    ("expansion", re.compile(r"\b(?:new (?:office|branch|facility|plant|warehouse|showroom|centre|center)|(?:opens?|opened|inaugurate[sd]?) (?:a |an |its )?(?:new )?(?:office|branch|facility|plant|warehouse|showroom|store|centre|center)"
                             r"|expand(?:s|ed|ing)? (?:to|into)\b|(?:launch(?:es|ed)?|begins?) operations\b)", re.I)),
    ("hiring", re.compile(r"\b(?:we(?:'| a|’)re hiring|now hiring|is hiring|are hiring|hiring (?:for|now)|(?:current |job )openings?\b.{0,60}\b" + _ROLE + r"|walk-?in (?:drive|interview))", re.I)),
]
_JOB_TITLE = re.compile(r"\b" + _ROLE + r"s?\b", re.I)
_NOT_NEWS = re.compile(r"cookie|privacy|terms of|subscribe|sign (?:in|up)|all rights reserved|©", re.I)


def classify(line: str, page: str) -> Optional[str]:
    """The kind of sign a new line is, or None. On a careers page a short line naming a role counts as an opening."""
    line = " ".join((line or "").split())
    if len(line) < 12 or len(line) > 300 or _NOT_NEWS.search(line):
        return None
    for kind, rule in _RULES:
        if rule.search(line):
            return kind
    if page == "careers" and len(line) <= 90 and _JOB_TITLE.search(line) and not line.endswith((".", "?", "!")):
        return "hiring"
    return None


def pages_of(home: str, links: list) -> dict:
    """{page: address} on the same site, the first link of each sort."""
    host = urlparse(home).netloc.lower().removeprefix("www.")
    found = {}
    for link in links:
        try:
            address = urljoin(home, link).split("#")[0]
            target = urlparse(address)
        except ValueError:
            continue
        if target.scheme not in ("http", "https") or target.netloc.lower().removeprefix("www.") != host:
            continue
        for page, rule in _PAGES.items():
            if page not in found and rule.search(target.path):
                found[page] = address
    return found


def signals_from(old: list, new: list, page: str) -> list:
    """[(kind, line)] for the lines that were not there before."""
    before = {" ".join(str(x).lower().split()) for x in old}
    out = []
    for line in new:
        if " ".join(line.lower().split()) in before:
            continue
        kind = classify(line, page)
        if kind:
            out.append((kind, " ".join(line.split())))
    return out


def _key(kind: str, line: str) -> str:
    return f"{kind}:{hashlib.sha1(line.lower().encode('utf-8'), usedforsecurity=False).hexdigest()}"   # only spots repeats


def _address(url: str) -> str:
    url = (url or "").strip()
    if not url:
        return ""
    return url if re.match(r"^https?://", url, re.I) else f"https://{url}"


def _check(company: dict, known: dict, robots: dict, summary: dict, now: datetime) -> Optional[str]:
    """Looks at one company. Returns what went wrong, in words, or None."""
    home = _address(company.get("website_url"))
    if not home:
        return "No website is saved for this company."
    queue, found, problem = [("home", home)], [], None
    while queue:
        page, address = queue.pop(0)
        before = known.get((company["id"], page))
        allowed = _allowed(address, robots)
        if allowed is False:
            if page == "home":
                problem = "The site asks automated visitors not to read it."
            continue
        got = fetcher.fetch(address) if allowed else None
        summary["pages"] += 1
        lines, links = read_page(got.body) if got is not None and got.ok and not got.refused else ([], [])
        row = {"company_id": company["id"], "page": page, "url": address, "checked_at": now.isoformat()}
        if not lines:
            row.update(failures=(before or {}).get("failures", 0) + 1, hash=(before or {}).get("hash", ""), lines=(before or {}).get("lines", []))
            if page == "home":
                problem = "The site could not be read this time."
        else:
            row.update(failures=0, hash=hashlib.sha1("\n".join(lines).encode("utf-8"), usedforsecurity=False).hexdigest(), lines=lines)
            if page == "home":
                queue.extend(pages_of(address, links).items())
            if before and before.get("hash"):
                found += [(kind, line, address) for kind, line in signals_from(before.get("lines") or [], lines, page)]
        supabase.table("company_pages").upsert(row, on_conflict="company_id,page").execute()
    seen = set()
    for kind, line, address in found:
        key = _key(kind, line)
        if key in seen or len(seen) >= PER_COMPANY:
            continue
        seen.add(key)
        supabase.table("company_signals").upsert(
            {"owner_id": company["owner_id"], "company_id": company["id"], "kind": kind, "title": line[:400], "url": address[:2000],
             "dedupe_key": key, "found_at": now.isoformat()}, on_conflict="company_id,dedupe_key", ignore_duplicates=True).execute()
        summary["signals"] += 1
    return problem


def watch(now: datetime = None) -> dict:
    summary = {"companies": 0, "pages": 0, "signals": 0}
    if not supabase:
        return summary
    now = now or datetime.now(timezone.utc)
    try:
        watched = supabase.table("company_watch").select("company_id, owner_id, checked_at, last_problem").execute().data or []
    except Exception as error:
        logger.info("company watching did not run: %s", str(error)[:200])
        return summary

    def due(row):
        last = _when(row.get("checked_at"))
        return last is None or now - last >= (SLOW_EVERY if str(row.get("last_problem") or "").startswith(f"{GIVE_UP_AFTER}:") else EVERY)

    waiting = sorted((r for r in watched if due(r)), key=lambda r: str(r.get("checked_at") or ""))
    paid = _paid_organizations(sorted({r["owner_id"] for r in waiting})) if waiting else set()
    started, robots = time.monotonic(), {}
    for row in [r for r in waiting if r["owner_id"] in paid][:COMPANIES_PER_RUN]:
        if time.monotonic() - started > SECONDS_PER_RUN:
            break
        try:
            rows = supabase.table("companies").select("*").eq("id", row["company_id"]).eq("owner_id", row["owner_id"]).limit(1).execute().data or []
            if not rows or rows[0].get("deleted_at"):
                continue
            company = rows[0]
            stored = supabase.table("company_pages").select("company_id, page, hash, lines, failures").eq("company_id", company["id"]).execute().data or []
            problem = _check(company, {(s["company_id"], s["page"]): s for s in stored}, robots, summary, now)
            summary["companies"] += 1
            old = re.match(r"^(\d+):", str(row.get("last_problem") or ""))
            count = min(GIVE_UP_AFTER, (int(old.group(1)) if old else 0) + 1)
            supabase.table("company_watch").update({"checked_at": now.isoformat(), "last_problem": f"{count}:{problem}" if problem else None}).eq("company_id", company["id"]).execute()
        except Exception as error:
            logger.warning("one watched company could not be checked: %s", type(error).__name__)
    return summary
