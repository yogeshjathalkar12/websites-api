"""Company watching: which new lines count, and what is written. No network."""
import os
import sys
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
os.environ.setdefault("SUPABASE_URL", "")

from raptor import signal_watch as sw  # noqa: E402


@pytest.mark.parametrize("line,page,kind", [
    ("Acme raises Rs 40 crore in Series A funding", "news", "funding"),
    ("We have secured seed investment from local angels", "home", "funding"),
    ("Acme appoints Priya Nair as Chief Technology Officer", "news", "leadership"),
    ("We welcome Ravi Kumar, our new Head of Sales", "about", "leadership"),
    ("Acme opens new office in Pune this month", "news", "expansion"),
    ("We are expanding into the Middle East", "home", "expansion"),
    ("We're hiring across sales and support teams", "home", "hiring"),
    ("Senior Sales Executive - Mumbai", "careers", "hiring"),
    ("Senior Sales Executive - Mumbai", "home", None),
    ("Our engineers are the best in the industry and care deeply about customers.", "careers", None),
    ("Read our cookie policy to learn about new office cookies", "home", None),
    ("Subscribe to hear about funding round news", "news", None),
    ("We raise the bar on quality every day", "home", None),
    ("hiring", "home", None),
    ("A manager's guide to " + "x" * 400, "careers", None),
])
def test_classify(line, page, kind):
    assert sw.classify(line, page) == kind


def test_only_new_lines_count():
    old = ["Acme opens new office in Pune this month"]
    assert sw.signals_from(old, ["acme  opens new office in Pune this month", "Acme raises $2 million in a funding round"], "news") == [("funding", "Acme raises $2 million in a funding round")]


def test_pages_stay_on_the_same_site():
    pages = sw.pages_of("https://www.acme.test/", ["/careers", "https://evil.test/news", "https://acme.test/press-releases", "/about-us#team", "mailto:a@b.test", "http://[bad"])
    assert pages == {"careers": "https://www.acme.test/careers", "news": "https://acme.test/press-releases", "about": "https://www.acme.test/about-us"}


class Query:
    def __init__(self, db, name):
        self.db, self.name, self.filters, self.change = db, name, [], None

    def select(self, *_a):
        return self

    def eq(self, k, v):
        self.filters.append(lambda r: r.get(k) == v)
        return self

    def limit(self, _n):
        return self

    def update(self, change):
        self.change = change
        return self

    def upsert(self, row, on_conflict="", ignore_duplicates=False):
        rows = self.db.tables.setdefault(self.name, [])
        keys = on_conflict.split(",")
        same = [r for r in rows if all(r.get(k) == row.get(k) for k in keys)]
        if not same:
            rows.append(dict(row))
        elif not ignore_duplicates:
            same[0].update(row)
        return SimpleNamespace(execute=lambda: SimpleNamespace(data=[]))

    def execute(self):
        if self.name in self.db.broken:
            raise RuntimeError("no table")
        rows = [r for r in self.db.tables.get(self.name, []) if all(f(r) for f in self.filters)]
        if self.change is not None:
            for r in rows:
                r.update(self.change)
        return SimpleNamespace(data=[dict(r) for r in rows])


class DB:
    def __init__(self, tables):
        self.tables, self.broken = tables, set()

    def table(self, name):
        return Query(self, name)


@pytest.fixture
def world(monkeypatch):
    db = DB({"company_watch": [{"company_id": "c1", "owner_id": "o1", "checked_at": None, "last_problem": None}],
             "companies": [{"id": "c1", "owner_id": "o1", "name": "Acme", "website_url": "acme.test"}], "company_pages": [], "company_signals": []})
    site = {"https://acme.test": '<a href="/careers">Careers</a><p>Welcome to Acme and our products</p>', "https://acme.test/careers": "<p>Join us today and grow</p>"}
    monkeypatch.setattr(sw, "supabase", db)
    monkeypatch.setattr(sw, "_paid_organizations", lambda ids: set(ids))
    monkeypatch.setattr(sw, "_allowed", lambda url, cache: True)
    monkeypatch.setattr(sw.fetcher, "fetch", lambda url, **_k: SimpleNamespace(ok=url in site, body=site.get(url, ""), refused=False))
    return db, site


def test_first_visit_remembers_then_new_lines_become_signals_once(world):
    db, site = world
    now = datetime(2026, 11, 1, tzinfo=timezone.utc)
    assert sw.watch(now) == {"companies": 1, "pages": 2, "signals": 0}
    site["https://acme.test/careers"] += "<ul><li>Backend Developer - Pune</li></ul>"
    site["https://acme.test"] += "<p>Acme raises Rs 5 crore in seed funding</p>"
    assert sw.watch(now + timedelta(days=1))["companies"] == 0          # not due yet
    assert sw.watch(now + timedelta(days=4))["signals"] == 2
    kinds = sorted((s["kind"], s["url"]) for s in db.tables["company_signals"])
    assert kinds == [("funding", "https://acme.test"), ("hiring", "https://acme.test/careers")]
    assert sw.watch(now + timedelta(days=8))["signals"] == 0 and len(db.tables["company_signals"]) == 2


def test_problems_are_noted_and_slow_the_checking_down(world):
    db, site = world
    site.clear()
    now = datetime(2026, 11, 1, tzinfo=timezone.utc)
    for step in range(5):
        assert sw.watch(now + timedelta(days=4 * step))["companies"] == 1
    assert db.tables["company_watch"][0]["last_problem"] == "5:The site could not be read this time."
    assert sw.watch(now + timedelta(days=21))["companies"] == 0
    assert sw.watch(now + timedelta(days=31))["companies"] == 1


def test_no_website_unpaid_deleted_and_missing_tables(world, monkeypatch):
    db, _ = world
    db.tables["companies"][0]["website_url"] = ""
    sw.watch()
    assert "No website" in db.tables["company_watch"][0]["last_problem"]
    db.tables["company_watch"][0]["checked_at"] = None
    db.tables["companies"][0]["deleted_at"] = "2026-01-01"
    assert sw.watch()["companies"] == 0
    monkeypatch.setattr(sw, "_paid_organizations", lambda ids: set())
    db.tables["companies"][0]["deleted_at"] = None
    assert sw.watch()["companies"] == 0
    db.broken.add("company_watch")
    assert sw.watch() == {"companies": 0, "pages": 0, "signals": 0}
