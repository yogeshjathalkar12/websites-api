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
    "automations": "id owner_id name trigger_type trigger_days action_type action_message action_webhook_url enabled last_run_at created_at created_by trigger_value action_value conditions counts_from baseline_at",
    "automation_runs": "id owner_id automation_id contact_id deal_id task_id action_taken ran_at created_by",
    "contacts": "id owner_id name status last_interaction_at created_at assignee_id deleted_at tags",
    "deals": "id owner_id title stage value created_at updated_at closed_at contact_id company_id assignee_id deleted_at tags",
    "pipeline_stages": "id owner_id key label type sort_order",
    "tasks": "id owner_id created_by assignee_id title notes due_at done_at contact_id deal_id",
    "interactions": "id owner_id contact_id type content created_at direction created_by",
    "org_members": "org_id user_id status",
    "lead_score_rules": "id owner_id field op value points",
    "record_history": "id org_id table_name record_id actor_id action label changes created_at",
    "notifications": "owner_id type display_mode title body action_label action_url",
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
        if columns not in ("*", "*, companies(name)"):
            for c in columns.split(","):
                self._col(c.strip())
        return self

    def range(self, first, last):
        self.skip, self.top = first, last - first + 1
        return self

    def eq(self, c, v):
        if c == "changes->stage->>to":
            self._col("changes")
            self.filters.append(lambda r: ((r.get("changes") or {}).get("stage") or {}).get("to") == v)
            return self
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

    def is_(self, c, v):
        assert v == "null"
        self.filters.append(lambda r, c=self._col(c): r.get(c) is None)
        return self

    def order(self, c, desc=False):
        self.sort = (self._col(c), desc)
        return self

    def limit(self, n):
        self.top = n
        return self

    def insert(self, row):
        for one in (row if isinstance(row, list) else [row]):
            for c in one:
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
            for one in (self.payload if isinstance(self.payload, list) else [self.payload]):
                rows.append({"id": f"{self.table}-{len(rows)}", "ran_at": NOW.isoformat(), **one})
            return types.SimpleNamespace(data=[rows[-1]])
        found = [r for r in rows if all(f(r) for f in self.filters)]
        if self.op == "update":
            for r in found:
                r.update(self.payload)
        if self.sort:
            found = sorted(found, key=lambda r: r.get(self.sort[0]) or "", reverse=self.sort[1])
        skip = getattr(self, "skip", 0)
        return types.SimpleNamespace(data=[dict(r) for r in found[skip:None if self.top is None else skip + self.top]])


REMINDERS = []                           # calls of the database function, and what it answers


@pytest.fixture
def db(monkeypatch):
    data = {}
    REMINDERS.clear()

    def rpc(name, args):
        assert name in ("task_reminders_run", "crm_trash_purge_old")
        if name == "task_reminders_run":
            REMINDERS.append(args)
        return types.SimpleNamespace(execute=lambda: types.SimpleNamespace(data=2))
    monkeypatch.setattr(ar, "supabase", types.SimpleNamespace(table=lambda name: Query(data, name), rpc=rpc))
    monkeypatch.setattr(ar, "AUTOMATION_CRON_SECRET", "s3cret")
    monkeypatch.setattr(ar.booking_mail_router, "flush_due", lambda: 0)
    monkeypatch.setattr(ar.task_digest, "run", lambda: 0)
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


def test_the_run_also_sends_due_task_reminders_but_a_dry_run_does_not(db):
    assert run()["task_reminders"] == 2 and len(REMINDERS) == 1
    assert "task_reminders" not in run(dry=True) and len(REMINDERS) == 1


def test_a_database_without_reminders_does_not_stop_the_run(db, monkeypatch):
    def broken(name, args):
        raise RuntimeError("Could not find the function public.task_reminders_run")
    monkeypatch.setattr(ar.supabase, "rpc", broken)
    rule(db, "deal_stalled")
    deal(db, "d1", "lead")
    out = run()
    assert out["task_reminders"] == 0 and out["actions_taken"] == 1 and out["errors"] == []


def test_records_in_the_recycle_bin_are_left_alone(db):
    rule(db, "deal_stalled", rid="s")
    rule(db, "contact_no_reply", rid="c")
    rule(db, "deal_won", rid="w")
    gone = {"deleted_at": ago(1)}
    deal(db, "open-gone", "lead", **gone)
    deal(db, "won-gone", "won", closed_at=ago(1), **gone)
    db["contacts"] = [{"id": "cx", "owner_id": "org", "name": "Gone", "status": "hot", "last_interaction_at": None, "created_at": ago(90), **gone}]
    out = run()
    assert out["actions_taken"] == 0 and out["emptied_from_bin"] == 2 and "tasks" not in db


def newer(db, trigger, action, value=None, **extra):
    return rule(db, trigger, action=action, rid=extra.pop("rid", "n1"), trigger_days=extra.pop("days", 0), action_value=value, **extra)


def test_new_triggers_act_once_and_only_on_what_happened_after_the_rule(db):
    newer(db, "contact_created", "add_tag", "new-lead")
    db["contacts"] = [{"id": "old", "owner_id": "org", "name": "Old", "created_at": ago(40), "tags": []},
                      {"id": "fresh", "owner_id": "org", "name": "Fresh", "created_at": ago(1), "tags": ["VIP"]},
                      {"id": "theirs", "owner_id": "else", "name": "No", "created_at": ago(1), "tags": []}]
    assert run()["actions_taken"] == 1
    assert run()["actions_taken"] == 0
    assert [c["tags"] for c in db["contacts"]] == [[], ["VIP", "new-lead"], []]


def test_a_waiting_time_is_respected_and_conditions_narrow(db):
    newer(db, "deal_created", "notify", days=2, conditions={"min_value": "1000", "tag": "big"}, action_message="Look")
    deal(db, "young", "lead", created_at=ago(1), value=5000, tags=["Big"])
    deal(db, "small", "lead", created_at=ago(5), value=10, tags=["big"])
    deal(db, "untagged", "lead", created_at=ago(5), value=5000, tags=[])
    deal(db, "yes", "lead", created_at=ago(5), value=5000, tags=["BIG"], assignee_id="rep")
    assert run()["actions_taken"] == 1
    note = db["notifications"][0]
    assert note["owner_id"] == "rep" and note["body"] == "yes: Look" and note["action_url"] == "/crm/pipeline?open=yes"


def test_reaching_a_stage_can_assign_to_an_active_person_only(db):
    db["org_members"] = [{"org_id": "org", "user_id": "closer", "status": "active"}, {"org_id": "org", "user_id": "gone", "status": "removed"}]
    newer(db, "deal_in_stage", "assign", "closer", trigger_value="negotiation", rid="a")
    newer(db, "deal_in_stage", "assign", "gone", trigger_value="negotiation", rid="b")
    newer(db, "deal_in_stage", "assign", "closer", trigger_value=None, rid="c")
    deal(db, "moved", "negotiation", created_at=ago(60), assignee_id="org")
    deal(db, "elsewhere", "lead", created_at=ago(60))
    moved(db, "moved", "negotiation", 1)
    out = run()
    assert out["actions_taken"] == 1 and out["errors"] == [] and db["deals"][0]["assignee_id"] == "closer" and db["deals"][1].get("assignee_id") is None


def test_overdue_tasks_and_status_changes(db):
    newer(db, "task_overdue", "set_status", "hot")
    db["contacts"] = [{"id": "c1", "owner_id": "org", "name": "Asha", "status": "cold"}]
    db["tasks"] = [{"id": "t1", "owner_id": "org", "title": "Call", "due_at": ago(1), "done_at": None, "contact_id": "c1"},
                   {"id": "t2", "owner_id": "org", "title": "Done", "due_at": ago(1), "done_at": ago(0), "contact_id": "c1"},
                   {"id": "t3", "owner_id": "org", "title": "Ancient", "due_at": ago(90), "done_at": None, "contact_id": "c1"}]
    assert run()["actions_taken"] == 1 and db["contacts"][0]["status"] == "hot"
    assert db["automation_runs"][0]["task_id"] == "t1" and run()["actions_taken"] == 0


def test_a_status_that_does_not_exist_changes_nothing(db):
    newer(db, "contact_created", "set_status", "deleted")
    db["contacts"] = [{"id": "c1", "owner_id": "org", "name": "A", "status": "cold", "created_at": ago(1)}]
    assert run()["actions_taken"] == 0 and db["contacts"][0]["status"] == "cold" and not db.get("automation_runs")


def moved(db, did, stage, days):
    db.setdefault("record_history", []).append({"org_id": "org", "table_name": "deals", "record_id": did, "action": "update",
                                                "changes": {"stage": {"from": "lead", "to": stage}}, "created_at": ago(days)})


def test_only_a_real_move_into_the_stage_counts_and_the_wait_is_time_in_the_stage(db):
    newer(db, "deal_in_stage", "add_tag", "due", trigger_value="negotiation", days=3)
    deal(db, "sat-there", "negotiation", created_at=ago(60), updated_at=ago(1), tags=[])      # edited, but moved before the rule
    moved(db, "sat-there", "negotiation", 40)
    deal(db, "just-moved", "negotiation", created_at=ago(60), tags=[])
    moved(db, "just-moved", "negotiation", 1)
    deal(db, "long-enough", "negotiation", created_at=ago(60), tags=[])
    moved(db, "long-enough", "negotiation", 5)
    deal(db, "moved-back", "negotiation", created_at=ago(60), tags=[])
    moved(db, "moved-back", "negotiation", 8)
    moved(db, "moved-back", "negotiation", 1)
    deal(db, "born-there", "negotiation", created_at=ago(4), tags=[])
    deal(db, "left-again", "lead", created_at=ago(60), tags=[])
    moved(db, "left-again", "negotiation", 5)
    run()
    assert sorted(d["id"] for d in db["deals"] if d["tags"] == ["due"]) == ["born-there", "long-enough"]


def test_a_rule_switched_on_again_leaves_what_happened_before(db):
    newer(db, "contact_created", "add_tag", "t", counts_from=ago(2))
    db["contacts"] = [{"id": "while-off", "owner_id": "org", "name": "A", "created_at": ago(5), "tags": []},
                      {"id": "after", "owner_id": "org", "name": "B", "created_at": ago(1), "tags": []}]
    assert run()["actions_taken"] == 1 and db["contacts"][0]["tags"] == []


def test_a_change_undone_by_hand_stays_undone(db):
    newer(db, "contact_created", "add_tag", "t")
    db["contacts"] = [{"id": "c1", "owner_id": "org", "name": "A", "created_at": ago(1), "tags": ["T"]}]
    run()
    db["contacts"][0]["tags"] = []
    run()
    assert db["contacts"][0]["tags"] == []


def test_an_overdue_task_never_makes_another_task(db):
    newer(db, "task_overdue", "create_reminder")
    db["tasks"] = [{"id": "t1", "owner_id": "org", "title": "Call", "due_at": ago(1), "done_at": None}]
    assert run()["actions_taken"] == 0 and len(db["tasks"]) == 1


def test_times_with_few_decimals_are_read():
    assert ar._when("2026-11-27T10:00:00.12345+00:00") < ar._when("2026-11-27T10:00:00.2Z")


def score_setup(db, contacts, **extra):
    newer(db, "contact_score", "add_tag", "hot-lead", trigger_value="20", **extra)
    db["lead_score_rules"] = [{"id": "s1", "owner_id": "org", "field": "job_title", "op": "contains", "value": "head", "points": 15},
                              {"id": "s2", "owner_id": "org", "field": "status", "op": "is", "value": "hot", "points": 10},
                              {"id": "s3", "owner_id": "else", "field": "status", "op": "filled", "value": "", "points": 100}]
    db["contacts"] = [{"id": c[0], "owner_id": "org", "name": c[0], "job_title": c[1], "status": c[2], "tags": []} for c in contacts]


def test_a_score_rule_first_notes_who_is_there_then_acts_once_on_newcomers(db):
    COLUMNS["contacts"] += "" if "job_title" in COLUMNS["contacts"] else " job_title companies"
    score_setup(db, [("already", "Head of IT", "hot"), ("later", "Head of Ops", "cold")])
    assert run(dry=True)["actions_taken"] == 0 and not db.get("automation_runs")
    assert run()["actions_taken"] == 0
    assert [r["contact_id"] for r in db["automation_runs"]] == ["already"] and db["automations"][0]["baseline_at"]
    db["contacts"][1]["status"] = "hot"
    assert run()["actions_taken"] == 1 and db["contacts"][1]["tags"] == ["hot-lead"] and db["contacts"][0]["tags"] == []
    db["contacts"][1]["tags"] = []
    assert run()["actions_taken"] == 0 and db["contacts"][1]["tags"] == []


def test_without_rules_or_a_number_a_score_rule_does_nothing(db):
    score_setup(db, [("a", "Head", "hot")])
    db["lead_score_rules"] = []
    run()
    assert not db["automations"][0].get("baseline_at")
    db["automations"][0]["trigger_value"] = "soon"
    assert run()["errors"] == []


def test_scores_are_read_like_the_screen_reads_them():
    from raptor.crm.scoring import score_contact
    contact = {"status": "Hot", "tags": ["VIP"], "companies": {"name": "Acme Pvt"}, "custom_fields": {"f1": "12"}, "email": "",
               "last_interaction_at": (NOW - timedelta(days=3, hours=1)).isoformat()}
    rules = [{"field": f, "op": o, "value": v, "points": p} for f, o, v, p in (
        ("status", "is", " hot ", 1), ("tags", "is", "vip", 2), ("company", "contains", "acme", 4), ("cf:f1", "over", "10", 8),
        ("email", "empty", "", 16), ("days_since_contact", "under", "4", 32), ("email", "contains", "x", 64), ("status", "contains", "", 128),
        ("cf:f1", "under", "abc", 256), ("phone", "filled", "", 512))]
    assert score_contact(contact, rules, NOW) == 63
    assert score_contact({}, [{"field": "days_since_contact", "op": "empty", "value": "", "points": 5}], NOW) == 5


def test_a_webhook_carries_the_record_and_its_contact(db, monkeypatch):
    sent = []
    monkeypatch.setattr(ar, "_is_safe_webhook_url", lambda url: True)
    monkeypatch.setattr(ar.requests, "post", lambda url, json, timeout: sent.append(json) or types.SimpleNamespace(status_code=200))
    newer(db, "deal_created", "webhook", action_webhook_url="https://hooks.example/x")
    db["contacts"] = [{"id": "c1", "owner_id": "org", "name": "Asha", "status": "hot", "deleted_at": None}]
    deal(db, "d1", "lead", created_at=ago(1), value=50, tags=["web"])
    assert run()["actions_taken"] == 1
    body = sent[0]
    assert body["record"]["title"] == "d1" and body["record"]["value"] == 50 and "owner_id" not in body["record"]
    assert body["contact"]["name"] == "Asha" and "owner_id" not in body["contact"] and body["deal_id"] == "d1"
