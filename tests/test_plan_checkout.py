"""Buying a plan online: the shop stays closed until opened, the price is the server's, only real payments count. No network."""
import hashlib
import hmac
import json
import os
import sys
import time
from types import SimpleNamespace

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
os.environ.setdefault("SUPABASE_URL", "")

from fastapi import FastAPI, HTTPException  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from raptor import plan_checkout as pc  # noqa: E402

SECRET, HOOK = "key-secret", "hook-secret"


class Shop:
    def __init__(self):
        self.orders, self.applied, self.problem, self.fail_apply, self.members = {}, [], None, False, {"boss": ("org1", True, "active"), "rep": ("org1", False, "active")}
        self.order = SimpleNamespace(create=self._create, fetch=lambda i: self.orders[i])

    def _create(self, data):
        order = {"id": f"order_{len(self.orders) + 1}", "created_at": time.time(), **data}
        self.orders[order["id"]] = order
        return order

    # the database
    def table(self, _name):
        shop = self

        class Q:
            def select(self, *_a):
                return self

            def eq(self, _k, v):
                self.v = v
                return self

            def limit(self, _n):
                return self

            def execute(self):
                m = shop.members.get(self.v)
                return SimpleNamespace(data=[{"org_id": m[0], "is_owner": m[1], "status": m[2]}] if m else [])
        return Q()

    def rpc(self, name, args):
        def execute():
            if name == "plan_purchase_problem":
                return SimpleNamespace(data=self.problem)
            if self.fail_apply:
                raise RuntimeError("database down")
            seen = any(a["p_order_id"] == args["p_order_id"] for a in self.applied)
            if not seen:
                self.applied.append(args)
            return SimpleNamespace(data={"applied": not seen, "already": seen, "plan": args["p_plan"]})
        return SimpleNamespace(execute=execute)


@pytest.fixture
def shop(monkeypatch):
    s = Shop()
    monkeypatch.setattr(pc, "supabase", s)
    monkeypatch.setattr(pc, "_client", lambda: s)
    for k, v in {"PLAN_CHECKOUT_OPEN": "1", "RAZORPAY_KEY_ID": "rzp_test_x", "RAZORPAY_KEY_SECRET": SECRET, "RAZORPAY_WEBHOOK_SECRET": HOOK}.items():
        monkeypatch.setenv(k, v)
    monkeypatch.delenv("PLAN_TAX_PERCENT", raising=False)
    return s


def refused(call, status, text=""):
    with pytest.raises(HTTPException) as caught:
        call()
    assert caught.value.status_code == status and text in caught.value.detail


def paid(order_id, payment="pay_1", secret=SECRET):
    return pc.VerifyRequest(razorpay_order_id=order_id, razorpay_payment_id=payment,
                            razorpay_signature=hmac.new(secret.encode(), f"{order_id}|{payment}".encode(), hashlib.sha256).hexdigest())


def test_closed_unless_opened(shop, monkeypatch):
    monkeypatch.setenv("PLAN_CHECKOUT_OPEN", "yes")
    assert pc.status()["open"] is False
    refused(lambda: pc.create_order(pc.OrderRequest(plan="Core", months=1), "boss"), 403, "not open yet")
    assert shop.orders == {}


def test_the_price_is_the_servers_with_tax_when_set(shop, monkeypatch):
    out = pc.create_order(pc.OrderRequest(plan="Core", months=12), "boss")
    assert out["amount"] == 25000000 and shop.orders[out["order_id"]]["notes"]["org_id"] == "org1"
    monkeypatch.setenv("PLAN_TAX_PERCENT", "18")
    assert pc.create_order(pc.OrderRequest(plan="Reach", months=1), "boss")["amount"] == 1770000
    for bad in ("junk", "-5", "90"):
        monkeypatch.setenv("PLAN_TAX_PERCENT", bad)
        assert pc.tax_percent() == 0


def test_who_and_what_may_be_ordered(shop):
    refused(lambda: pc.create_order(pc.OrderRequest(plan="Core", months=1), "rep"), 403, "owner")
    for plan, months in (("SDR", 1), ("Core", 3), ("free", 1)):
        refused(lambda: pc.create_order(pc.OrderRequest(plan=plan, months=months), "boss"), 422)
    shop.problem = "Your current plan still has time left."
    refused(lambda: pc.create_order(pc.OrderRequest(plan="Core", months=1), "boss"), 409, "time left")
    assert pc.create_order.__name__ and shop.orders == {}


def test_a_verified_payment_is_applied_once(shop, monkeypatch):
    order = pc.create_order(pc.OrderRequest(plan="Core", months=1), "boss")["order_id"]
    monkeypatch.setenv("PLAN_CHECKOUT_OPEN", "0")                          # closing the shop does not cheat someone who paid
    assert pc.verify(paid(order), "boss")["applied"]
    assert pc.verify(paid(order), "boss")["already"]
    assert shop.applied[0]["p_org"] == "org1" and shop.applied[0]["p_amount_paise"] == 2500000


def test_false_payments_are_refused(shop):
    order = pc.create_order(pc.OrderRequest(plan="Core", months=1), "boss")["order_id"]
    refused(lambda: pc.verify(paid(order, secret="wrong"), "boss"), 400, "signature")
    shop.members["other"] = ("org2", True, "active")
    refused(lambda: pc.verify(paid(order), "other"), 403, "another account")
    shop.orders[order]["amount"] = 100
    refused(lambda: pc.verify(paid(order), "boss"), 400, "amount")
    shop.orders[order].update(amount=2500000, notes={"type": "topup", "org_id": "org1"})
    refused(lambda: pc.verify(paid(order), "boss"), 400, "not for a plan")
    shop.orders[order].update(notes={"type": "plan", "plan": "Core", "months": "1", "org_id": "org1"}, created_at=time.time() - 90000)
    refused(lambda: pc.verify(paid(order), "boss"), 410)
    assert shop.applied == []


def test_paid_but_not_applied_says_so(shop):
    order = pc.create_order(pc.OrderRequest(plan="Core", months=1), "boss")["order_id"]
    shop.fail_apply = True
    refused(lambda: pc.verify(paid(order), "boss"), 500, order)


def test_the_webhook(shop):
    app = FastAPI()
    app.include_router(pc.router, prefix="/c")
    web = TestClient(app)
    order = pc.create_order(pc.OrderRequest(plan="Reach", months=1), "boss")["order_id"]

    def send(event, secret=HOOK):
        body = json.dumps(event).encode()
        return web.post("/c/webhook", content=body, headers={"x-razorpay-signature": hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()})
    event = {"event": "order.paid", "payload": {"order": {"entity": shop.orders[order]}, "payment": {"entity": {"id": "pay_9"}}}}
    assert send(event, "wrong").status_code == 400
    assert send(event).json()["applied"] is True and send(event).json()["already"] is True
    assert send({"event": "payment.failed"}).json() == {"ignored": True}
    assert send({"event": "order.paid", "payload": {}}).status_code == 400
    other = {"event": "order.paid", "payload": {"order": {"entity": {"id": "o", "notes": {"type": "topup"}}}, "payment": {"entity": {"id": "p"}}}}
    assert send(other).json() == {"ignored": True}
    assert len(shop.applied) == 1
