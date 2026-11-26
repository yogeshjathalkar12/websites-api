"""tests/test_billing_checkout.py: the Pro checkout is closed, and a payment can complete an upgrade only once, only for a recent Pro order.
Razorpay and the database are stand-ins; no network.
"""
import os
import sys
import time
import types

for _name in ("EMAIL_TRACKING_SIGNING_SECRET", "UNSUBSCRIBE_SIGNING_SECRET"):
    os.environ.setdefault(_name, "x" * 40)

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

try:
    import resend  # noqa: F401  (the mail library notifications use; not needed here)
except ModuleNotFoundError:
    sys.modules["resend"] = types.ModuleType("resend")

from raptor import billing_router as br


class FakeOrders:
    def __init__(self):
        self.orders, self.created = {}, 0

    def create(self, data):
        self.created += 1
        return {"id": "new", **data}

    def fetch(self, order_id):
        return self.orders[order_id]


class FakeRazorpay:
    def __init__(self):
        self.order = FakeOrders()
        self.utility = self

    def verify_payment_signature(self, params):
        if params["razorpay_signature"] != "good":
            raise br.razorpay.errors.SignatureVerificationError("bad")


class Query:
    def __init__(self, db, table):
        self.db, self.table, self.op, self.payload, self.filters = db, table, None, None, {}

    def insert(self, row):
        self.op, self.payload = "insert", row
        return self

    def update(self, row):
        self.op, self.payload = "update", row
        return self

    def delete(self):
        self.op = "delete"
        return self

    def eq(self, key, value):
        self.filters[key] = value
        return self

    def execute(self):
        if self.table == "raptor_topups" and self.op == "insert":
            if self.payload["payment_id"] in self.db.payments:
                raise Exception('{"code": "23505", "message": "duplicate key value"}')
            self.db.payments[self.payload["payment_id"]] = self.payload
        elif self.table == "raptor_topups" and self.op == "delete":
            self.db.payments.pop(self.filters["payment_id"], None)
        elif self.table == "raptor_users" and self.op == "update":
            if self.db.fail_upgrade:
                raise Exception("database down")
            self.db.upgrades.append((self.filters["user_id"], self.payload))
        return type("R", (), {"data": []})()


class FakeDb:
    def __init__(self):
        self.payments, self.upgrades, self.fail_upgrade = {}, [], False

    def table(self, name):
        return Query(self, name)


@pytest.fixture
def world(monkeypatch):
    rz, db = FakeRazorpay(), FakeDb()
    monkeypatch.setattr(br, "razorpay_client", rz)
    monkeypatch.setattr(br, "supabase", db)
    monkeypatch.setattr(br, "_billing_user_id", lambda user_id, require_owner=False: "org-1")
    monkeypatch.setattr(br, "send_notification", lambda **kwargs: None)
    app = FastAPI()
    app.include_router(br.router, prefix="/billing")
    app.dependency_overrides[br.get_current_user] = lambda: "user-1"
    return TestClient(app), rz, db


def order(kind="pro_upgrade", amount=499900, age=60):
    return {"notes": {"type": kind}, "amount": amount, "created_at": time.time() - age}


def verify(client, order_id="o1", payment="pay1", signature="good"):
    return client.post("/billing/verify-payment", json={"razorpay_order_id": order_id, "razorpay_payment_id": payment, "razorpay_signature": signature})


def test_no_new_pro_order_can_be_created(world):
    client, rz, _ = world
    r = client.post("/billing/create-order")
    assert r.status_code == 410
    assert "pricing" in r.json()["detail"]
    assert rz.order.created == 0


def test_a_payment_for_a_recent_pro_order_upgrades_once_only(world):
    client, rz, db = world
    rz.order.orders["o1"] = order()
    assert verify(client).status_code == 200
    again = verify(client)
    assert again.status_code == 200 and "already" in again.json()["message"].lower()
    assert len(db.upgrades) == 1                                   # the second use changes nothing
    assert db.upgrades[0] == ("org-1", {"plan": "Pro", "total_credits": 500, "credits": 500})


@pytest.mark.parametrize("bad", [order(kind="topup", amount=70000), order(amount=70000), {"notes": None, "amount": 499900, "created_at": 0}])
def test_a_top_up_or_wrong_amount_order_never_upgrades(world, bad):
    client, rz, db = world
    rz.order.orders["o1"] = bad
    assert verify(client).status_code == 400
    assert db.upgrades == [] and db.payments == {}


def test_an_old_unpaid_order_cannot_be_used_after_the_closing(world):
    client, rz, db = world
    rz.order.orders["o1"] = order(age=3 * 24 * 3600)
    assert verify(client).status_code == 410
    assert db.upgrades == []


def test_a_bad_signature_is_refused(world):
    client, rz, db = world
    rz.order.orders["o1"] = order()
    assert verify(client, signature="forged").status_code == 400
    assert db.upgrades == []


def test_if_the_upgrade_fails_the_same_payment_can_be_tried_again(world):
    client, rz, db = world
    rz.order.orders["o1"] = order()
    db.fail_upgrade = True
    assert verify(client).status_code == 500
    assert db.payments == {}
    db.fail_upgrade = False
    assert verify(client).status_code == 200
    assert len(db.upgrades) == 1
