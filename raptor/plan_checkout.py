"""raptor/plan_checkout.py: buying Raptor Reach or Core online with Razorpay.

CLOSED until the owner of Raptor opens it: set PLAN_CHECKOUT_OPEN=1 (with RAZORPAY_KEY_ID and RAZORPAY_KEY_SECRET) on the server. Open it
only after the PC app that knows these plan names is released. Prices are the published ones; PLAN_TAX_PERCENT (default 0) is added on top.
RAZORPAY_WEBHOOK_SECRET lets Razorpay confirm a payment itself, for a buyer who closes the page too early.

The server decides everything: the price comes from this file (never from the browser), a payment is believed only after Razorpay's own
signature and order are checked, and the database records it and sets the plan in one step, once
(db/migrations/2026-12-03_b_plan_purchases.sql).
"""
import hashlib
import hmac
import json
import logging
import os
import time
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel
from supabase import Client, create_client

from raptor.utility.raptor_auth import get_current_user

logger = logging.getLogger("plan_checkout")
router = APIRouter()

SUPABASE_URL = os.environ.get("CRM_SUPABASE_URL") or os.environ.get("SUPABASE_URL")
SUPABASE_KEY = os.environ.get("CRM_SUPABASE_KEY") or os.environ.get("SUPABASE_KEY")      # service_role key, not the public one
supabase: Optional[Client] = create_client(SUPABASE_URL, SUPABASE_KEY) if SUPABASE_URL and SUPABASE_KEY else None

# rupees, as published on the pricing page; raptor_plan_rules decides what each includes
PRICES = {"Reach": {1: 15000, 12: 150000}, "Core": {1: 25000, 12: 250000}}
ORDER_VALID_SECONDS = 24 * 3600


def is_open() -> bool:
    return os.environ.get("PLAN_CHECKOUT_OPEN", "").strip() == "1"


def tax_percent() -> float:
    try:
        value = float(os.environ.get("PLAN_TAX_PERCENT", "0") or 0)
    except ValueError:
        return 0.0
    return value if 0 <= value <= 50 else 0.0


def amount_paise(plan: str, months: int) -> int:
    return int(round(PRICES[plan][months] * 100 * (1 + tax_percent() / 100)))


def _client():
    """The Razorpay client, or None when keys are missing."""
    key, secret = os.environ.get("RAZORPAY_KEY_ID"), os.environ.get("RAZORPAY_KEY_SECRET")
    if not key or not secret:
        return None
    import razorpay
    return razorpay.Client(auth=(key, secret))


def _ready():
    if not supabase:
        raise HTTPException(status_code=500, detail="Database credentials missing on server.")
    client = _client()
    if not client:
        raise HTTPException(status_code=503, detail="Online payment is not set up yet. Write to us and we will set your plan.")
    return client


def _owner_org(user_id: str) -> str:
    rows = supabase.table("org_members").select("org_id, is_owner, status").eq("user_id", user_id).limit(1).execute().data or []
    if not rows:
        return user_id                     # a one-person account that has not been set up as an organization
    if rows[0].get("status") != "active" or not rows[0].get("is_owner"):
        raise HTTPException(status_code=403, detail="Only the organization's owner can buy a plan.")
    return rows[0]["org_id"]


def _problem(org: str, plan: str) -> Optional[str]:
    try:
        return supabase.rpc("plan_purchase_problem", {"p_org": org, "p_plan": plan}).execute().data
    except Exception as error:
        logger.warning("plan_purchase_problem failed: %s", str(error)[:200])
        raise HTTPException(status_code=409, detail="Online plans are not set up yet (database update 2026-12-03_b_plan_purchases.sql).")


@router.get("/status")
def status():
    ready = bool(supabase and _client())
    return {"open": is_open() and ready, "tax_percent": tax_percent(),
            "plans": [{"plan": plan, "months": months, "price": price, "total": amount_paise(plan, months) / 100}
                      for plan, prices in PRICES.items() for months, price in prices.items()]}


class OrderRequest(BaseModel):
    plan: str
    months: int


@router.post("/order")
def create_order(req: OrderRequest, user_id: str = Depends(get_current_user)):
    if not is_open():
        raise HTTPException(status_code=403, detail="Buying online is not open yet. Write to us and we will set your plan.")
    client = _ready()
    if req.plan not in PRICES or req.months not in PRICES[req.plan]:
        raise HTTPException(status_code=422, detail="That plan is not sold online.")
    org = _owner_org(user_id)
    problem = _problem(org, req.plan)
    if problem:
        raise HTTPException(status_code=409, detail=problem)
    amount = amount_paise(req.plan, req.months)
    try:
        order = client.order.create(data={
            "amount": amount, "currency": "INR", "receipt": f"plan_{org[:8]}_{int(time.time())}",
            "notes": {"type": "plan", "plan": req.plan, "months": str(req.months), "org_id": org, "user_id": user_id},
        })
    except Exception as error:
        logger.warning("could not create an order: %s", str(error)[:200])
        raise HTTPException(status_code=502, detail="The payment service did not answer. Try again in a minute.")
    return {"order_id": order["id"], "amount": order["amount"], "currency": order["currency"], "key_id": os.environ.get("RAZORPAY_KEY_ID")}


def _apply(order: dict, payment_id: str) -> dict:
    """Records a paid order and sets the plan. The order's own notes (written by this server) say what was bought."""
    notes = order.get("notes") or {}
    plan, org = notes.get("plan"), notes.get("org_id")
    try:
        months = int(notes.get("months"))
    except (TypeError, ValueError):
        months = 0
    if notes.get("type") != "plan" or plan not in PRICES or months not in PRICES.get(plan, {}) or not org:
        raise HTTPException(status_code=400, detail="This payment is not for a plan.")
    # the price may have changed since the order was made: what was charged must at least be the published price before tax
    if int(order.get("amount") or 0) < PRICES[plan][months] * 100 or order.get("currency") != "INR":
        raise HTTPException(status_code=400, detail="The amount does not match the plan.")
    try:
        result = supabase.rpc("plan_purchase_apply", {
            "p_org": org, "p_plan": plan, "p_months": months, "p_payment_id": payment_id, "p_order_id": order["id"],
            "p_amount_paise": int(order["amount"]), "p_user": notes.get("user_id"),
        }).execute().data
    except Exception as error:
        logger.error("PAID BUT NOT APPLIED, needs a person: order %s: %s", order.get("id"), str(error)[:300])
        raise HTTPException(status_code=500, detail=f"Your payment went through but the plan was not set. Write to us with this order number: {order.get('id')}")
    return result


class VerifyRequest(BaseModel):
    razorpay_order_id: str
    razorpay_payment_id: str
    razorpay_signature: str


@router.post("/verify")
def verify(req: VerifyRequest, user_id: str = Depends(get_current_user)):
    # not refused when the shop has closed meanwhile: someone who paid still gets what they paid for
    client = _ready()
    secret = os.environ.get("RAZORPAY_KEY_SECRET", "")
    expected = hmac.new(secret.encode(), f"{req.razorpay_order_id}|{req.razorpay_payment_id}".encode(), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected, req.razorpay_signature or ""):
        raise HTTPException(status_code=400, detail="Invalid payment signature.")
    org = _owner_org(user_id)
    try:
        order = client.order.fetch(req.razorpay_order_id)
    except Exception:
        raise HTTPException(status_code=502, detail="Could not look up the order. Your plan will be set automatically, or write to us.")
    if (order.get("notes") or {}).get("org_id") != org:
        raise HTTPException(status_code=403, detail="This order belongs to another account.")
    if time.time() - float(order.get("created_at") or 0) > ORDER_VALID_SECONDS:
        raise HTTPException(status_code=410, detail=f"This order is old. Write to us with the order number: {req.razorpay_order_id}")
    return _apply(order, req.razorpay_payment_id)


@router.post("/webhook")
async def webhook(request: Request):
    """Razorpay telling the server itself that an order was paid."""
    secret = os.environ.get("RAZORPAY_WEBHOOK_SECRET", "")
    if not secret or not supabase:
        raise HTTPException(status_code=503, detail="Not set up.")
    body = await request.body()
    if len(body) > 200_000:
        raise HTTPException(status_code=413, detail="Too large.")
    expected = hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected, request.headers.get("x-razorpay-signature", "")):
        raise HTTPException(status_code=400, detail="Invalid signature.")
    try:
        event = json.loads(body)
        if event.get("event") != "order.paid":
            return {"ignored": True}
        order = event["payload"]["order"]["entity"]
        payment_id = event["payload"]["payment"]["entity"]["id"]
    except (ValueError, KeyError, TypeError):
        raise HTTPException(status_code=400, detail="Unexpected message.")
    if (order.get("notes") or {}).get("type") != "plan":
        return {"ignored": True}          # credit top-ups and other orders are handled elsewhere
    return _apply(order, payment_id)
