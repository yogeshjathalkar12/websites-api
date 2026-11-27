"""tests/test_crm_automations.py: the CRM automation run (raptor/crm/automations_router.py) against a stand-in database that, like the
real one, refuses a column that does not exist. No network."""
import os
import sys
import types
from datetime import datetime, timedelta, timezone

import pytest
from fastapi import HTTPException

from raptor.crm import automations_router as ar

NOW = datetime.now(timezone.utc)
COLUMNS = {                              # the live tables (db snapshot of the Raptor repository)
    "automations": "id owner_id name trigger_type trigger_days action_type action_message action_webhook_url enabled last_run_at created_at created_by",
    "automation_runs": "id owner_id automation_id contact_id deal_id action_taken ran_at created_by",
    "contacts": "id owner_id name status last_interaction_at created_at assignee_id",
    "deals": "id owner_id title stage value updated_at closed_at contact_id company_id assignee_id",
    "pipeline_stages": "id owner_id key label type sort_order",
    "tasks": "id owner_id created_by assignee_id title notes due_at done_at contact_id deal_id",
    "interactions": "id owner_id contact_id type content created_at direction created_by",
}


def ago(days):
    return (NOW - timedelta(days=days)).isoformat()


class Query:
    def __init__(self, db, table):
        assert table in COLUMNS, f"no table {table}"
        self.db, self.table, self.filters, self.op, self.payload, self.top, self.sort = db, table, [], "select", None, None, None

    def _col(self, name):
        if name not in COLUMNS[self.table].split():
            raise RuntimeError(f"column {self.table}.{name} does not exist")
        return name

    def select(self, columns="*"):
        if columns != "*":
            for c in columns.split(","):
                self._col(c.strip())
        return self

    def eq(self, c, v):
        self.filters.append(lambda r, c=self._col(c): r.get(c) == v)
        return self

    def in_(self, c, values):
        self.filters.append(lambda r, c=self._col(c): r.get(c) in values)
        return self

    def lt(self, c, v):
        self.filters.append(lambda r, c=self._col(c): r.get(c) is not None and r[c] < v)
        return self

    def gte(self, c, v):
        self.filters.append(lambda r, c=self._col(c): r.get(c) is not None and r[c] >= v)
        return self

    def or_(self, text):
        cutoff = text.split("last_interaction_at.lt.")[1].split(",")[0]
        self.filters.append(lambda r: r.get("last_interaction_at") is None or r["last_interaction_at"] < cutoff)
        return self

    def order(self, c, desc=False):
        self.sort = (self._col(c), desc)
        return self

    def limit(self, n):
        self.top = n
        return self

    def insert(self, row):
        for c in row:
            self._col(c)
        self.op, self.payload = "insert", row
        return self

    def update(self, row):
        for c in row:
            self._col(c)
        self.op, self.payload = "update", row
        return self

    def execute(self):
        rows = self.db.setdefault(self.table, [])
        if self.op == "insert":
            rows.append({"id": f"{self.table}-{len(rows)}", "ran_at": NOW.isoformat(), **self.payload})
            return types.SimpleNamespace(data=[rows[-1]])
        found = [r for r in rows if all(f(r) for f in self.filters)]
        if self.op == "update":
            for r in found:
                r.update(self.payload)
        if self.sort:
            found = sorted(found, key=lambda r: r.get(self.sort[0]) or "", reverse=self.sort[1])
        return types.SimpleNamespace(data=[dict(r) for r in found[:self.top]])


@pytest.fixture
def db(monkeypatch):
    data = {}
    monkeypatch.setattr(ar, "supabase", types.SimpleNamespace(table=lambda name: Query(data, name)))
    monkeypatch.setattr(ar, "AUTOMATION_CRON_SECRET", "s3cret")
    return data


def rule(db, trigger, action="create_reminder", rid="r1", **extra):
    row = {"id": rid, "owner_id": "org", "name": "Chase", "trigger_type": trigger, "trigger_days": 3, "action_type": action,
           "action_message": "Call them", "enabled": True, "created_at": ago(10), **extra}
    db.setdefault("automations", []).append(row)
    return row


def run(dry=False):
    return ar.run_automations(dry_run=dry, x_automation_secret="s3cret")


def deal(db, did, stage, **extra):
    db.setdefault("deals", []).append({"id": did, "owner_id": "org", "title": did, "stage": stage, "updated_at": ago(30), "contact_id": "c1", **extra})


def test_rules_that_are_switched_on_run_and_switched_off_ones_do_not(db):
    rule(db, "deal_stalled", rid="on")
    rule(db, "deal_stalled", rid="blank", enabled=None)
    rule(db, "deal_stalled", rid="off", enabled=False)
    deal(db, "d1", "lead")
    out = run()
    assert out["errors"] == [] and out["rules_checked"] == 2 and out["actions_taken"] == 2
    assert [r.get("last_run_at") is not None for r in db["automations"]] == [True, True, False]


def test_the_secret_is_still_required(db):
    with pytest.raises(HTTPException) as refused:
        ar.run_automations(x_automation_secret="wrong")
    assert refused.value.status_code == 401


def test_a_company_with_its_own_stages_is_matched_by_their_kind(db):
    for key, kind in (("new-key", "open"), ("signed-key", "won"), ("dead-key", "lost")):
        db.setdefault("pipeline_stages", []).append({"owner_id": "org", "key": key, "label": key, "type": kind})
    rule(db, "deal_stalled", rid="stalled")
    rule(db, "deal_won", rid="won", action_message="")
    deal(db, "open-one", "new-key")
    deal(db, "old-default", "lead")                              # not one of this company's stages
    deal(db, "lost-one", "dead-key")
    deal(db, "signed", "signed-key", closed_at=ago(1))
    run()
    assert sorted((t["deal_id"], t["title"]) for t in db["tasks"]) == [("open-one", "Call them"), ("signed", "Deal won: signed.")]


def test_without_saved_stages_the_default_ones_count(db):
    rule(db, "deal_stalled")
    deal(db, "a", "negotiation")
    deal(db, "b", "won", closed_at=ago(1))
    run()
    assert [t["deal_id"] for t in db["tasks"]] == ["a"]


def test_a_new_won_rule_leaves_the_old_wins_alone(db):
    rule(db, "deal_won")
    deal(db, "before", "won", closed_at=ago(400))
    deal(db, "imported", "won", closed_at=None)
    deal(db, "after", "won", closed_at=ago(2))
    run()
    run()
    assert [t["deal_id"] for t in db["tasks"]] == ["after"]      # and only once


def test_a_reminder_is_a_task_for_the_person_responsible(db):
    rule(db, "contact_no_reply")
    db["contacts"] = [{"id": "c1", "owner_id": "org", "name": "Asha", "status": "hot", "last_interaction_at": ago(9), "created_at": ago(90), "assignee_id": "rep"},
                      {"id": "c2", "owner_id": "org", "name": "Ben", "status": "active", "last_interaction_at": None, "created_at": ago(90), "assignee_id": None},
                      {"id": "c3", "owner_id": "other", "name": "Not ours", "status": "hot", "last_interaction_at": None, "created_at": ago(90)}]
    run()
    tasks = {t["contact_id"]: t for t in db["tasks"]}
    assert set(tasks) == {"c1", "c2"}
    assert tasks["c1"]["assignee_id"] == "rep" and tasks["c2"]["assignee_id"] == "org"
    assert tasks["c1"]["title"] == "Call them" and "Asha" in tasks["c1"]["notes"] and tasks["c1"]["due_at"]
    assert "reminders" not in db
    run()
    assert len(db["tasks"]) == 2                                 # not again within the rule's days


def test_a_dry_run_writes_nothing(db):
    rule(db, "deal_stalled")
    deal(db, "d1", "lead")
    out = run(dry=True)
    assert out["actions_taken"] == 1 and "tasks" not in db and not db.get("automation_runs") and db["automations"][0].get("last_run_at") is None


def test_a_note_still_goes_on_the_contact(db):
    rule(db, "deal_stalled", action="log_note")
    db["contacts"] = [{"id": "c1", "owner_id": "org", "name": "Asha", "last_interaction_at": None}]
    deal(db, "d1", "lead")
    run()
    assert db["interactions"][0]["type"] == "note" and db["contacts"][0]["last_interaction_at"]
