"""raptor/competitor_watch.py: watching competitors' public pages while every PC is off, and the weekly digest.

Both are OFF unless an organization's owner switched them on (table competitor_watch,
db/migrations/2026-11-30_h_competitor_feed.sql). Run from the scheduled automation call (crm/automations_router.py).

watch(): for each such organization, reads the home and pricing page of each competitor on its list at most as often as the team chose
(12 hours unless changed), compares the text with what was there last time and writes what changed to the team's feed. No AI. It uses the
audit's safe fetcher (only public addresses, identifies itself, stops when a site refuses) and follows the site's robots.txt.

digest(): once a week, an email to the organization's active members listing what appeared in the feed, only when there is something.

Nothing here logs an address of a person, and every failure is contained: the CRM automations must run whatever happens here.
"""
import hashlib
import html
import logging
import os
import re
import time
from datetime import datetime, timedelta, timezone
from html.parser import HTMLParser
from typing import Optional
from urllib.parse import urljoin, urlparse
from urllib.robotparser import RobotFileParser

from supabase import Client, create_client

from raptor.audit import fetcher
from raptor.crm import booking_mail_router as mail
from raptor.utility import plans

logger = logging.getLogger("competitor_watch")

SUPABASE_URL = os.environ.get("CRM_SUPABASE_URL") or os.environ.get("SUPABASE_URL")
SUPABASE_KEY = os.environ.get("CRM_SUPABASE_KEY") or os.environ.get("SUPABASE_KEY")      # service_role key, not the public one
supabase: Optional[Client] = create_client(SUPABASE_URL, SUPABASE_KEY) if SUPABASE_URL and SUPABASE_KEY else None

PAGES_PER_RUN = 30
SECONDS_PER_RUN = 40
DEFAULT_HOURS = 12
GIVE_UP_AFTER = 5                 # failures in a row, then only once a week
KEPT_LINES = 1500
MIN_CHANGED_LINES = 3             # fewer on a home page is usually rotating text
DIGEST_EVERY = timedelta(days=6, hours=20)
APP_URL = "https://shoonyaorigins.com/ventures/raptor/app/#/competitors/updates"

_BLOCK = {"p", "div", "li", "tr", "td", "th", "h1", "h2", "h3", "h4", "h5", "h6", "br", "section", "article", "header", "footer", "nav", "table", "ul", "ol"}
_PRICE = re.compile(r"(?:[$€£₹¥]|\b(?:usd|eur|gbp|inr|rs\.?)\s?)\s?(\d[\d,]*(?:\.\d+)?)|(\d[\d,]*(?:\.\d+)?)\s?(?:[€₹]|\b(?:usd|eur|gbp|inr)\b)", re.I)


class _Text(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.lines, self._now, self._skip, self.links = [], [], 0, []

    def handle_starttag(self, tag, attrs):
        if tag in ("script", "style", "noscript", "svg", "template"):
            self._skip += 1
        if tag in _BLOCK:
            self._end()
        if tag == "a":
            href = dict(attrs).get("href")
            if href:
                self.links.append(href)

    def handle_endtag(self, tag):
        if tag in ("script", "style", "noscript", "svg", "template"):
            self._skip = max(0, self._skip - 1)
        if tag in _BLOCK:
            self._end()

    def handle_data(self, data):
        if not self._skip:
            self._now.append(data)

    def _end(self):
        line = " ".join("".join(self._now).split())
        self._now = []
        if len(line) > 1:
            self.lines.append(line[:400])

    def done(self):
        self._end()
        seen, out = set(), []
        for line in self.lines:
            if line not in seen:
                seen.add(line)
                out.append(line)
        return out[:KEPT_LINES]


def read_page(body: str):
    parser = _Text()
    try:
        parser.feed(body or "")
        parser.close()
    except Exception:
        pass
    return parser.done(), parser.links


def prices(lines) -> list:
    found = set()
    for line in lines:
        for a, b in _PRICE.findall(line):
            try:
                value = float((a or b).replace(",", ""))
            except ValueError:
                continue
            if 0 < value < 10_000_000:
                found.add(int(value) if value.is_integer() else value)
    return sorted(found)


def differences(old: list, new: list, home: bool):
    """(added, removed) lines. On a home page, lines that differ only in their digits (counters) are not changes."""
    had, has = set(old), set(new)
    added = [l for l in new if l not in had]
    removed = [l for l in old if l not in has]
    if home:
        shape = lambda l: re.sub(r"\d+", "0", l)
        counters = {shape(l) for l in added} & {shape(l) for l in removed}
        added = [l for l in added if shape(l) not in counters]
        removed = [l for l in removed if shape(l) not in counters]
    return added, removed


def _digest_of(*parts) -> str:
    # the same rule as the PC app (raptor/competitor/cloud.py), so the same change seen by both is one entry
    return hashlib.sha1("|".join(str(p) for p in parts).encode("utf-8"), usedforsecurity=False).hexdigest()   # only spots repeats


def finding(page: str, url: str, old: list, new: list) -> Optional[dict]:
    """The feed entry for a changed page, or None when the change is not worth an entry."""
    added, removed = differences(old, new, home=page == "home")
    if not added and not removed:
        return None
    details = {"added": [l[:300] for l in added[:15]], "removed": [l[:300] for l in removed[:15]]}
    if page == "pricing":
        before, after = prices(old), prices(new)
        if after and before != after:
            details.update(min=after[0], max=after[-1], prices=after[:12])
            return {"kind": "price", "title": "Pricing page: the listed prices changed", "significance": "high", "url": url, "details": details,
                    "summary": f"Before: {', '.join(map(str, before[:8])) or 'none listed'}. Now: {', '.join(map(str, after[:8]))}.",
                    "dedupe_key": f"price:{_digest_of(page, sorted(added), sorted(removed))}"}
    if len(added) + len(removed) < MIN_CHANGED_LINES:
        return None
    kind = "price" if page == "pricing" else "page"
    return {"kind": kind, "title": f"{page.title()} page changed", "significance": "medium" if page == "pricing" else "low", "url": url, "details": details,
            "summary": f"{len(added)} lines added, {len(removed)} removed.", "dedupe_key": f"{kind}:{_digest_of(page, sorted(added), sorted(removed))}"}


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _when(value) -> Optional[datetime]:
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def _allowed(url: str, cache: dict) -> Optional[bool]:
    """What the site's robots.txt says; None when it cannot be read just now (the page is left for later)."""
    parts = urlparse(url)
    host = f"{parts.scheme}://{parts.netloc}"
    if host not in cache:
        got = fetcher.fetch(host + "/robots.txt", max_bytes=200_000)
        if got.ok:
            rules = RobotFileParser()
            rules.parse(got.body.splitlines())
            cache[host] = rules
        elif not got.error and 400 <= got.status < 500:
            cache[host] = True                        # no rules published
        else:
            cache[host] = None
    rules = cache[host]
    if rules is None or rules is True:
        return rules
    return rules.can_fetch("RaptorAudit", url)


def _pages_of(competitor: dict, links: list) -> dict:
    """{page: address} to watch besides the home page: the pricing page the team named, or the one the home page links to."""
    watch = competitor.get("watch") or {}
    custom = watch.get("custom_pages") if isinstance(watch.get("custom_pages"), dict) else {}
    disabled = set(watch.get("disabled_pages") or [])
    out = {}
    pricing = custom.get("pricing")
    if not pricing:
        home = urlparse(competitor["url"]).netloc.removeprefix("www.")
        for link in links:
            address = urljoin(competitor["url"], link)
            target = urlparse(address)
            if target.netloc.removeprefix("www.") == home and re.search(r"/(pricing|prices|plans)(?:[./?#-]|$)", target.path, re.I):
                pricing = address.split("#")[0]
                break
    if pricing and "pricing" not in disabled:
        out["pricing"] = pricing
    return out


def _paid_organizations(ids: list) -> set:
    rows = supabase.table("raptor_users").select("user_id, plan, plan_expires_at, grandfathered").in_("user_id", ids).execute().data or []
    return {r["user_id"] for r in rows if "desktop_engine" in plans.entitlements(r)["features"]}


def watch(now: datetime = None) -> dict:
    """One pass. Returns counts: pages read, changes written, pages that could not be read."""
    summary = {"pages": 0, "changes": 0, "failed": 0}
    if not supabase:
        return summary
    now = now or _now()
    started = time.monotonic()
    try:
        orgs = [r["owner_id"] for r in supabase.table("competitor_watch").select("owner_id").eq("cloud_watch", True).execute().data or []]
        if not orgs:
            return summary
        orgs = list(_paid_organizations(orgs))
        if not orgs:
            return summary
        competitors = supabase.table("competitors").select("id, owner_id, name, url, watch, archived").in_("owner_id", orgs).eq("archived", False).execute().data or []
        ids = [c["id"] for c in competitors]
        stored = supabase.table("competitor_pages").select("competitor_id, page, hash, lines, failures, checked_at").in_("competitor_id", ids).execute().data if ids else []
    except Exception as error:
        logger.info("competitor watch did not run: %s", str(error)[:200])
        return summary
    known = {(r["competitor_id"], r["page"]): r for r in stored or []}

    def due(competitor):
        entry = known.get((competitor["id"], "home"))
        return (_when(entry["checked_at"]) if entry else None) or datetime(2000, 1, 1, tzinfo=timezone.utc)

    robots: dict = {}
    for competitor in sorted(competitors, key=due):
        if summary["pages"] >= PAGES_PER_RUN or time.monotonic() - started > SECONDS_PER_RUN:
            break
        choices = competitor.get("watch") or {}
        if choices.get("paused"):
            continue
        hours = choices.get("check_interval_hours") or DEFAULT_HOURS
        entry = known.get((competitor["id"], "home"))
        if entry and entry.get("failures", 0) >= GIVE_UP_AFTER:
            hours = max(hours, 24 * 7)
        if entry and now - due(competitor) < timedelta(hours=max(1, hours) - 1):
            continue
        try:
            _watch_one(competitor, known, robots, summary, now)
        except Exception:
            summary["failed"] += 1
            logger.exception("competitor %s could not be checked", competitor.get("id"))
    return summary


def _watch_one(competitor: dict, known: dict, robots: dict, summary: dict, now: datetime) -> None:
    queue = [("home", competitor["url"])]
    while queue:
        page, address = queue.pop(0)
        before = known.get((competitor["id"], page))
        allowed = _allowed(address, robots)
        got = fetcher.fetch(address) if allowed else None
        summary["pages"] += 1
        lines, links = read_page(got.body) if got is not None and got.ok and not got.refused else ([], [])
        row = {"competitor_id": competitor["id"], "page": page, "checked_at": now.isoformat()}
        if not lines:
            summary["failed"] += 1
            row.update(failures=(before or {}).get("failures", 0) + 1, hash=(before or {}).get("hash", ""), lines=(before or {}).get("lines", []))
        else:
            fingerprint = hashlib.sha1("\n".join(lines).encode("utf-8"), usedforsecurity=False).hexdigest()
            row.update(failures=0, hash=fingerprint, lines=lines)
            if page == "home":
                queue.extend(_pages_of(competitor, links).items())
            if before and before.get("hash") and before["hash"] != fingerprint:
                entry = finding(page, address, before.get("lines") or [], lines)
                if entry:
                    supabase.table("competitor_updates").upsert(
                        {**entry, "owner_id": competitor["owner_id"], "competitor_id": competitor["id"], "happened_at": now.isoformat()},
                        on_conflict="owner_id,competitor_id,dedupe_key", ignore_duplicates=True).execute()
                    summary["changes"] += 1
        supabase.table("competitor_pages").upsert(row, on_conflict="competitor_id,page").execute()


def digest_html(updates: list, names: dict) -> str:
    rows = []
    for u in updates[:30]:
        link = u.get("url") if str(u.get("url") or "").lower().startswith(("http://", "https://")) else ""
        source = f' <a href="{html.escape(link, quote=True)}">source</a>' if link else ""
        summary = f"<br><span style=\"color:#555\">{html.escape(str(u.get('summary') or '')[:300])}</span>" if u.get("summary") else ""
        rows.append(f"<li style=\"margin-bottom:10px\"><b>{html.escape(names.get(u.get('competitor_id'), 'A competitor'))}</b>: "
                    f"{html.escape(str(u.get('title') or ''))}{source}{summary}</li>")
    more = f"<p>and {len(updates) - 30} more.</p>" if len(updates) > 30 else ""
    return (f"<p>What changed with your competitors in the last week:</p><ul>{''.join(rows)}</ul>{more}"
            f'<p><a href="{APP_URL}">Open the full list in Raptor</a></p>'
            "<p style=\"color:#777;font-size:12px\">Your organization's owner switched this weekly email on under Competitors &gt; Settings, "
            "and can switch it off there.</p>")


def digest(now: datetime = None) -> int:
    """Number of emails sent."""
    if not supabase or not mail._key():
        return 0
    now = now or _now()
    try:
        rows = supabase.table("competitor_watch").select("owner_id, last_digest_at").eq("weekly_digest", True).execute().data or []
        due = [r for r in rows if not r.get("last_digest_at") or now - (_when(r["last_digest_at"]) or now) >= DIGEST_EVERY]
        paid = _paid_organizations([r["owner_id"] for r in due]) if due else set()
    except Exception as error:
        logger.info("competitor digest did not run: %s", str(error)[:200])
        return 0
    sent = 0
    for row in due:
        org = row["owner_id"]
        if org not in paid:
            continue
        try:
            updates = (supabase.table("competitor_updates").select("competitor_id, title, summary, url, significance, happened_at")
                       .eq("owner_id", org).neq("status", "hidden").gte("created_at", (now - timedelta(days=7)).isoformat())
                       .order("happened_at", desc=True).limit(100).execute().data or [])
            if not updates:
                continue
            names = {c["id"]: c["name"] for c in supabase.table("competitors").select("id, name").eq("owner_id", org).execute().data or []}
            people = [m["email"] for m in supabase.table("org_members").select("email").eq("org_id", org).eq("status", "active").execute().data or [] if m.get("email")]
            if not people:
                continue
            # taken before sending, and only if nobody else took it meanwhile: never two digests
            claim = supabase.table("competitor_watch").update({"last_digest_at": now.isoformat()}).eq("owner_id", org)
            claim = claim.eq("last_digest_at", row["last_digest_at"]) if row.get("last_digest_at") else claim.is_("last_digest_at", "null")
            if not claim.execute().data:
                continue
            order = {"high": 0, "medium": 1, "low": 2}
            body = digest_html(sorted(updates, key=lambda u: order.get(u.get("significance"), 2)), names)
            delivered = 0
            for address in people[:50]:
                try:
                    mail.send_email(address, f"Competitors this week: {len(updates)} update{'s' if len(updates) != 1 else ''}", body, "Raptor")
                    delivered += 1
                except Exception as error:
                    logger.warning("a competitor digest was not sent: %s", str(error)[:200])      # never the address
            if not delivered:
                supabase.table("competitor_watch").update({"last_digest_at": row.get("last_digest_at")}).eq("owner_id", org).execute()
            sent += delivered
        except Exception:
            logger.exception("competitor digest failed for one organization")
    return sent
