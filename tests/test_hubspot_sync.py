"""HubSpot add-only sync (raptor/connections/hubspot.py) against stand-ins for HubSpot and the database."""
import itertools

import pytest

from raptor.connections import hubspot, registry
from raptor.connections.registry import ConnectorError


class Result:
    def __init__(self, data):
        self.data = data


class Query:
    def __init__(self, db, name):
        self.db, self.name, self.filters, self.action = db, name, [], None

    def select(self, *_a):
        return self

    def order(self, *_a):
        return self

    def limit(self, *_a):
        return self

    def eq(self, c, v):
        self.filters.append(lambda r: r.get(c) == v)
        return self

    def in_(self, c, values):
        self.filters.append(lambda r: r.get(c) in values)
        return self

    def ilike(self, c, v):
        self.filters.append(lambda r: str(r.get(c) or "").lower() == v.replace("\\", "").lower())
        return self

    def gte(self, c, v):
        self.filters.append(lambda r: str(r.get(c) or "") >= v)
        return self

    def is_(self, c, _null):
        self.filters.append(lambda r: r.get(c) is None)
        return self

    def insert(self, row):
        row = {"id": f"{self.name}-{next(self.db.ids)}", **row}
        self.db.tables.setdefault(self.name, []).append(row)
        self.action = [row]
        return self

    def update(self, values):
        self.action = ("update", values)
        return self

    def execute(self):
        if isinstance(self.action, list):
            return Result(self.action)
        rows = [r for r in self.db.tables.get(self.name, []) if all(f(r) for f in self.filters)]
        if self.action:
            for r in rows:
                r.update(self.action[1])
        return Result(rows)


class Db:
    def __init__(self, **tables):
        self.tables, self.ids = tables, itertools.count(1)

    def table(self, name):
        return Query(self, name)


class Hub:
    def __init__(self, contacts):
        self.contacts, self.created, self.notes, self.methods = contacts, [], [], []

    def __call__(self, method, path, token, **kw):
        assert token == "pat-1"
        self.methods.append(method)
        if path.endswith("/search"):
            email = kw["json"]["filterGroups"][0]["filters"][0]["value"]
            found = [c for c in self.contacts + self.created if c["properties"]["email"].lower() == email]
            return {"results": [{"id": found[0]["id"]}] if found else []}
        if path == "/crm/v3/objects/notes":
            self.notes.append(kw["json"])
            return {"id": "n1"}
        if method == "POST":
            row = {"id": f"h{len(self.created) + 100}", "properties": kw["json"]["properties"]}
            self.created.append(row)
            return row
        return {"results": self.contacts}


def world(monkeypatch):
    hub = Hub([{"id": "h1", "properties": {"email": "Asha@Globex.test", "firstname": "Asha", "lastname": "Rao", "company": "Globex"}},
               {"id": "h2", "properties": {"email": "old@x.test", "firstname": "Changed In HubSpot"}},
               {"id": "h3", "properties": {"email": "binned@x.test"}}])
    db = Db(contacts=[{"id": "c1", "owner_id": "org", "email": "old@x.test", "first_name": "Kept", "created_at": "2025-01-01", "deleted_at": None},
                      {"id": "c2", "owner_id": "org", "email": "binned@x.test", "created_at": "2025-01-01", "deleted_at": "2026-01-01"},
                      {"id": "c3", "owner_id": "org", "email": "new@raptor.test", "first_name": "Nia", "created_at": "2027-01-01", "deleted_at": None}],
            calls=[{"id": "k1", "owner_id": "org", "contact_id": "c3", "summary": "Wants <b>pricing</b>", "next_steps": "Send it", "started_at": "2027-01-02"}],
            companies=[], connections=[{"id": "x", "owner_id": "org", "config": {"since": "2026-06-01"}}])
    monkeypatch.setattr(hubspot, "_http", hub)
    monkeypatch.setattr(hubspot, "_db", lambda: db)
    return hub, db


def test_adds_only_what_is_missing_on_each_side_and_changes_nothing(monkeypatch):
    hub, db = world(monkeypatch)
    signals = registry.REGISTRY["hubspot"].sync(db.tables["connections"][0], "pat-1")
    added = [c for c in db.tables["contacts"] if c["id"].startswith("contacts-")]
    assert [(c["email"], c["name"]) for c in added] == [("asha@globex.test", "Asha Rao")]
    assert db.tables["companies"][0]["name"] == "Globex"
    assert next(c for c in db.tables["contacts"] if c["id"] == "c1")["first_name"] == "Kept"            # never overwritten
    assert [c["properties"]["email"] for c in hub.created] == ["new@raptor.test"]
    assert set(hub.methods) <= {"GET", "POST"}                                                         # nothing is updated or deleted there
    note = hub.notes[0]
    assert "&lt;b&gt;pricing" in note["properties"]["hs_note_body"] and note["associations"][0]["types"][0]["associationTypeId"] == 202
    assert {s.name for s in signals} == {"contacts_added_to_raptor", "contacts_added_to_hubspot", "call_notes_added"}


def test_a_second_pass_adds_nothing(monkeypatch):
    hub, db = world(monkeypatch)
    connector = registry.REGISTRY["hubspot"]
    connector.sync(db.tables["connections"][0], "pat-1")
    assert connector.sync(db.tables["connections"][0], "pat-1") == []
    assert len(hub.notes) == 1 and len(hub.created) == 1


def test_closed_until_the_server_opens_it(monkeypatch):
    monkeypatch.delenv("HUBSPOT_SYNC_OPEN", raising=False)
    assert not registry.REGISTRY["hubspot"].available()
    monkeypatch.setenv("HUBSPOT_SYNC_OPEN", "1")
    assert registry.REGISTRY["hubspot"].available()


def test_a_missing_token_is_said_plainly():
    with pytest.raises(ConnectorError):
        registry.REGISTRY["hubspot"].connect({"token": "  "})
