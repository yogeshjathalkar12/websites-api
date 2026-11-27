"""tests/test_plans.py: the five plans on the server - who gets which feature, expiry, the search lock, top-ups, the team's seats and the
monthly credit refill. The database is a stand-in; no network.
"""
import os
import sys
import types
from datetime import datetime, timedelta, timezone

for _name in ("EMAIL_TRACKING_SIGNING_SECRET", "UNSUBSCRIBE_SIGNING_SECRET"):
    os.environ.setdefault(_name, "x" * 40)
try:
    import resend  # noqa: F401
except ModuleNotFoundError:
    sys.modules["resend"] = types.ModuleType("resend")

import pytest
from fastapi import HTTPException

from raptor import team_router
from raptor.utility import plans, raptor_auth

NOW = datetime(2026, 12, 1, tzinfo=timezone.utc)


def row(plan, **extra):
    return {"plan": plan, "grandfathered": False, "extra_users": 0, "monthly_credits": None, "plan_expires_at": None, **extra}


@pytest.mark.parametrize("plan, automation, engine, sdr, brain", [
    ("Free", False, False, False, False), ("Reach", True, False, False, False), ("Core", True, True, False, False),
    ("SDR", True, True, True, False), ("Brain", True, True, True, True),
    ("Pro", True, True, True, True), ("prime", True, True, True, True), ("Enterprise", True, True, True, True), ("Typo", False, False, False, False),
])
def test_each_plan_has_exactly_its_features(plan, automation, engine, sdr, brain):
    got = plans.entitlements(row(plan), NOW)["features"]
    assert ("automation" in got, "desktop_engine" in got, "ai_sdr" in got, "brain" in got) == (automation, engine, sdr, brain)


def test_limits_extra_users_and_agreed_credits():
    assert plans.entitlements(row("Free"), NOW)["limits"]["users"] == 3
    assert plans.entitlements(row("SDR", extra_users=2, monthly_credits=3000), NOW)["limits"] == {"users": 7, "contacts": None, "researched": None, "contacted": 750, "credits": 3000}
    assert set(plans.entitlements(row("Pro"), NOW)["limits"].values()) == {None}
    assert set(plans.entitlements(row("Free", grandfathered=True), NOW)["limits"].values()) == {None}
    assert plans.entitlements(None, NOW)["limits"]["users"] == 3                          # no row yet: a new account


def test_an_ended_plan_is_free_after_three_days_and_blocks_nothing():
    ended = lambda days: row("Brain", plan_expires_at=(NOW - timedelta(days=days)).isoformat())
    assert plans.entitlements(ended(2), NOW)["key"] == "brain"
    late = plans.entitlements(ended(4), NOW)
    assert late["expired"] and late["features"] == ["crm"] and set(late["limits"].values()) == {None}
    assert plans.entitlements(row("Core", plan_expires_at="2026-11-30T00:00:00Z"), NOW)["key"] == "core"
    assert plans.entitlements(row("Core", plan_expires_at="not a date"), NOW)["key"] == "core"


def test_before_the_database_change_the_old_plan_names_behave_as_before():
    assert "automation" in plans.entitlements({"plan": "Pro"}, NOW)["features"]
    assert plans.entitlements({"plan": "Free"}, NOW)["features"] == ["crm"]


class Table:
    def __init__(self, db, name):
        self.db, self.name = db, name

    def select(self, *a, **k):
        return self

    def eq(self, *a):
        return self

    def in_(self, *a):
        return self

    def limit(self, n):
        return self

    def execute(self):
        if self.db.broken:
            raise RuntimeError("down")
        if self.name == "raptor_users":
            return types.SimpleNamespace(data=[self.db.row] if self.db.row else [], count=None)
        return types.SimpleNamespace(data=[], count=self.db.members)


class Db:
    def __init__(self, row=None, members=0, broken=False):
        self.row, self.members, self.broken = row, members, broken

    def table(self, name):
        return Table(self, name)


@pytest.fixture
def server(monkeypatch):
    def use(**kw):
        db = Db(**kw)
        monkeypatch.setattr(raptor_auth, "supabase", db)
        monkeypatch.setattr(raptor_auth, "_billing_user_id", lambda uid, require_owner=False: "org")
        return db
    return use


def test_the_feature_check_refuses_with_a_403_and_a_502_when_unreadable(server):
    server(row=row("Reach"))
    raptor_auth.require_pro("u")                                                    # automation: allowed
    with pytest.raises(HTTPException) as e:
        raptor_auth.require_feature("u", "desktop_engine")
    assert e.value.status_code == 403
    server(broken=True)
    with pytest.raises(HTTPException) as e:
        raptor_auth.require_pro("u")
    assert e.value.status_code == 502


def test_seats_are_refused_only_when_the_plan_is_full():
    full = Db(row=row("Core"), members=3)
    with pytest.raises(HTTPException) as e:
        team_router._require_free_seat(full, "org")
    assert e.value.status_code == 409 and "3 users" in e.value.detail
    team_router._require_free_seat(Db(row=row("Core"), members=2), "org")
    team_router._require_free_seat(Db(row=row("Core", extra_users=1), members=3), "org")
    team_router._require_free_seat(Db(row=row("Pro"), members=40), "org")
    team_router._require_free_seat(Db(row=row("Free", grandfathered=True), members=9), "org")
    team_router._require_free_seat(Db(row={"plan": "Free"}, members=9), "org")        # database change not run yet
    team_router._require_free_seat(Db(broken=True), "org")                            # left to the database's own check
