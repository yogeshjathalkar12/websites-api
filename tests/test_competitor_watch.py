"""raptor/competitor_watch.py: watching pages while PCs are off, and the weekly digest. The database, the web and the mail service are
stand-ins."""
import copy
from datetime import datetime, timedelta, timezone

import pytest

from raptor import competitor_watch as watcher
from raptor.audit import fetcher

NOW = datetime(2026, 11, 27, 12, 0, tzinfo=timezone.utc)


class Query:
    def __init__(self, db, table):
        self.db, self.table, self.filters, self.action, self.payload, self.options = db, table, [], "select", None, {}

    def select(self, *a):
        return self

    def insert(self, row):
        self.action, self.payload = "insert", row
        return self

    def update(self, row):
        self.action, self.payload = "update", row
        return self

    def upsert(self, row, **options):
        self.action, self.payload, self.options = "upsert", row, options
        return self

    def eq(self, c, v):
        self.filters.append(lambda r: r.get(c) == v)
        return self

    def neq(self, c, v):
        self.filters.append(lambda r: r.get(c) != v)
        return self

    def is_(self, c, v):
        self.filters.append(lambda r: r.get(c) is None)
        return self

    def in_(self, c, values):
        self.filters.append(lambda r: r.get(c) in values)
        return self

    def gte(self, c, v):
        self.filters.append(lambda r: str(r.get(c)) >= v)
        return self

    def order(self, *a, **k):
        return self

    def limit(self, *a):
        return self

    def execute(self):
        if self.table in self.db.broken:
            raise RuntimeError("relation does not exist")
        rows = self.db.tables.setdefault(self.table, [])
        found = [r for r in rows if all(f(r) for f in self.filters)]
        if self.action == "insert":
            rows.append(dict(self.payload))
            found = [self.payload]
        elif self.action == "upsert":
            keys = self.options.get("on_conflict", "id").split(",")
            same = [r for r in rows if all(r.get(k) == self.payload.get(k) for k in keys)]
            if not same:
                rows.append({"status": "new", "created_at": NOW.isoformat(), **self.payload})
            elif not self.options.get("ignore_duplicates"):
                same[0].update(self.payload)
            found = [self.payload]
        elif self.action == "update":
            for r in found:
                r.update(self.payload)
        return type("Answer", (), {"data": copy.deepcopy(found)})()


class Database:
    def __init__(self, **tables):
        self.tables, self.broken = tables, set()

    def table(self, name):
        return Query(self, name)


HOME = '<html><body><nav><a href="/pricing">Pricing</a></nav><h1>Rotas for factories</h1><p>Trusted by 300 factories</p><script>var x=1</script></body></html>'
PRICING = "<html><body><h1>Pricing</h1><p>Starter ₹3,900 per month</p><p>Team $199 per month</p></body></html>"


class Web:
    def __init__(self):
        self.pages = {"https://acme.test/": HOME, "https://acme.test/pricing": PRICING}
        self.robots = "User-agent: *\nDisallow: /private/"
        self.asked = []

    def fetch(self, url, **k):
        self.asked.append(url)
        if url.endswith("/robots.txt"):
            body, status = self.robots, 200
        else:
            body, status = self.pages.get(url, ""), 200 if url in self.pages else 404
        return fetcher.Fetched(url=url, final_url=url, status=status, body=body)


@pytest.fixture
def world(monkeypatch):
    db = Database(
        competitor_watch=[{"owner_id": "org", "cloud_watch": True, "weekly_digest": True, "last_digest_at": None}],
        raptor_users=[{"user_id": "org", "plan": "Core", "plan_expires_at": None, "grandfathered": False}],
        competitors=[{"id": "c1", "owner_id": "org", "name": "Acme <Rival>", "url": "https://acme.test/", "watch": {}, "archived": False}],
        competitor_pages=[], competitor_updates=[],
        org_members=[{"org_id": "org", "status": "active", "email": "a@x.test"}, {"org_id": "org", "status": "removed", "email": "gone@x.test"},
                     {"org_id": "org", "status": "active", "email": "b@x.test"}],
    )
    web = Web()
    monkeypatch.setattr(watcher, "supabase", db)
    monkeypatch.setattr(watcher.fetcher, "fetch", web.fetch)
    sent = []
    monkeypatch.setattr(watcher.mail, "_key", lambda: "key")
    monkeypatch.setattr(watcher.mail, "send_email", lambda to, subject, body, sender: sent.append((to, subject, body)))
    return db, web, sent


def test_the_first_visit_only_remembers_and_a_price_change_is_reported_once(world):
    db, web, _ = world
    assert watcher.watch(NOW) == {"pages": 2, "changes": 0, "failed": 0}
    assert {p["page"] for p in db.tables["competitor_pages"]} == {"home", "pricing"}
    assert watcher.watch(NOW + timedelta(hours=2))["pages"] == 0                          # not due yet
    web.pages["https://acme.test/pricing"] = PRICING.replace("3,900", "4,900")
    assert watcher.watch(NOW + timedelta(hours=13))["changes"] == 1
    update = db.tables["competitor_updates"][0]
    assert update["kind"] == "price" and update["significance"] == "high" and update["owner_id"] == "org" and update["competitor_id"] == "c1"
    assert update["details"]["prices"] == [199, 4900] and "3900" in update["summary"] and "4900" in update["summary"]
    assert update["dedupe_key"].startswith("price:")
    watcher.watch(NOW + timedelta(hours=30))
    assert len(db.tables["competitor_updates"]) == 1


def test_counters_and_tiny_edits_on_a_home_page_are_not_news():
    old = ["Rotas for factories", "Trusted by 300 factories", "About us"]
    assert watcher.finding("home", "u", old, ["Rotas for factories", "Trusted by 312 factories", "About us"]) is None
    assert watcher.finding("home", "u", old, ["Rotas for factories", "A new line", "Trusted by 300 factories", "About us"]) is None
    big = watcher.finding("home", "u", old, ["Now with AI scheduling", "Free for 10 workers", "New: mobile app", "About us"])
    assert big["kind"] == "page" and big["significance"] == "low" and big["details"]["removed"]
    assert watcher.finding("pricing", "u", ["Plans", "₹10"], ["Plans", "₹10"]) is None


def test_the_same_change_gets_the_same_key_as_on_a_pc():
    import hashlib
    entry = watcher.finding("pricing", "u", ["$10"], ["$12"])
    assert entry["dedupe_key"] == "price:" + hashlib.sha1("pricing|['$12']|['$10']".encode()).hexdigest()


def test_text_prices_and_links_are_read_from_a_page():
    lines, links = watcher.read_page(HOME)
    assert lines == ["Pricing", "Rotas for factories", "Trusted by 300 factories"] and links == ["/pricing"]
    assert watcher.prices(["Starter ₹3,900", "Team $199.50 or 20 EUR", "since 2019", "300 factories"]) == [20, 199.5, 3900]
    assert watcher.read_page("<<<not html")[0] is not None


def test_a_site_that_forbids_or_refuses_is_left_alone(world):
    db, web, _ = world
    web.robots = "User-agent: *\nDisallow: /"
    assert watcher.watch(NOW) == {"pages": 1, "changes": 0, "failed": 1}
    assert web.asked == ["https://acme.test/robots.txt"]                          # the page itself is never asked for
    assert db.tables["competitor_pages"][0]["failures"] == 1
    for n in range(1, 6):
        watcher.watch(NOW + timedelta(hours=13 * n))
    count = db.tables["competitor_pages"][0]["failures"]
    watcher.watch(NOW + timedelta(hours=13 * 6))
    assert db.tables["competitor_pages"][0]["failures"] == count                  # after five failures, weekly only


@pytest.mark.parametrize("change", [
    lambda db: db.tables["competitor_watch"][0].update(cloud_watch=False),
    lambda db: db.tables["raptor_users"][0].update(plan="Free"),
    lambda db: db.tables["raptor_users"][0].update(plan="Reach"),
    lambda db: db.tables["competitors"][0].update(archived=True),
    lambda db: db.tables["competitors"][0].update(watch={"paused": True}),
])
def test_nothing_is_read_unless_switched_on_paid_and_watched(world, change):
    db, web, _ = world
    change(db)
    watcher.watch(NOW)
    assert web.asked == []


def test_a_database_without_the_tables_changes_nothing(world):
    db, web, sent = world
    db.broken = {"competitor_watch"}
    assert watcher.watch(NOW) == {"pages": 0, "changes": 0, "failed": 0} and watcher.digest(NOW) == 0 and sent == []


def add_update(db, **over):
    db.tables["competitor_updates"].append({"owner_id": "org", "competitor_id": "c1", "title": "Prices <up>", "summary": "x", "url": "javascript:alert(1)",
                                            "significance": "high", "status": "new", "created_at": (NOW - timedelta(days=2)).isoformat(), "happened_at": NOW.isoformat(), **over})


def test_the_digest_goes_once_a_week_to_active_members_and_escapes_everything(world):
    db, _, sent = world
    assert watcher.digest(NOW) == 0 and db.tables["competitor_watch"][0]["last_digest_at"] is None      # nothing to report
    add_update(db)
    add_update(db, title="hidden one", status="hidden")
    add_update(db, title="old one", created_at=(NOW - timedelta(days=20)).isoformat())
    assert watcher.digest(NOW) == 2
    assert sorted(s[0] for s in sent) == ["a@x.test", "b@x.test"]
    subject, body = sent[0][1], sent[0][2]
    assert subject == "Competitors this week: 1 update" and "Acme &lt;Rival&gt;" in body and "Prices &lt;up&gt;" in body
    assert "javascript:" not in body and "hidden one" not in body and "old one" not in body and watcher.APP_URL in body
    assert watcher.digest(NOW + timedelta(days=1)) == 0
    add_update(db, created_at=(NOW + timedelta(days=6)).isoformat())
    assert watcher.digest(NOW + timedelta(days=7)) == 2


def test_if_no_email_leaves_the_week_is_not_used_up(world, monkeypatch):
    db, _, _ = world
    add_update(db)

    def fail(*a):
        raise RuntimeError("provider down")
    monkeypatch.setattr(watcher.mail, "send_email", fail)
    assert watcher.digest(NOW) == 0 and db.tables["competitor_watch"][0]["last_digest_at"] is None
    monkeypatch.setattr(watcher.mail, "_key", lambda: "")
    assert watcher.digest(NOW) == 0
