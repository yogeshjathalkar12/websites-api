"""Emailing a quote: who may, to whom, and what is sent. No network."""
import os
import sys
import uuid
from types import SimpleNamespace

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
os.environ.setdefault("SUPABASE_URL", "")

from fastapi import HTTPException  # noqa: E402

from raptor.crm import quote_mail_router as q  # noqa: E402
from test_chat_alerts import DB  # noqa: E402

ORG, OWNER, SELLER, VIEWER = "o1", "u-owner", "u-seller", "u-viewer"
QUOTE = str(uuid.uuid4())


@pytest.fixture
def world(monkeypatch):
    db = DB({
        "org_members": [
            {"user_id": OWNER, "org_id": ORG, "status": "active", "is_owner": True, "permissions": {}, "email": "boss@acme.test"},
            {"user_id": SELLER, "org_id": ORG, "status": "active", "is_owner": False, "permissions": {"edit": True}, "email": "s@acme.test"},
            {"user_id": VIEWER, "org_id": ORG, "status": "active", "is_owner": False, "permissions": {}, "email": "v@acme.test"},
        ],
        "quotes": [{"id": QUOTE, "owner_id": ORG, "created_by": OWNER, "status": "sent", "contact_id": "c1", "token": "t" * 64, "number": "Q-1",
                    "buyer_name": "<b>Asha</b>", "total": 1234.5, "currency": "INR", "valid_until": "2026-12-31", "seller": {"name": 'Acme "<x@y>"'}}],
        "contacts": [{"id": "c1", "owner_id": ORG, "email": "buyer@x.test"}],
    })
    sent = []
    monkeypatch.setattr(q, "supabase", db)
    monkeypatch.setattr(q.mail, "_key", lambda: "key")
    monkeypatch.setattr(q.mail, "send_email", lambda *a: sent.append(a))
    q._quotes.clear()
    q._orgs.clear()
    return db, sent


def refused(call, status, text=""):
    with pytest.raises(HTTPException) as caught:
        call()
    assert caught.value.status_code == status and text in caught.value.detail


def test_sends_to_the_contact_with_safe_words_and_reply_to(world):
    _db, sent = world
    assert q.email_quote(QUOTE, OWNER) == {"sent": True, "to": "buyer@x.test"}
    to, subject, body, sender, reply = sent[0]
    assert to == "buyer@x.test" and reply == "boss@acme.test" and "INR 1,234.50" in body and "t" * 64 in body
    assert "<b>Asha</b>" not in body and "&lt;b&gt;Asha" in body
    assert not any(c in sender for c in '<>"@')
    refused(lambda: q.email_quote(QUOTE, OWNER), 429, "few minutes")


def test_permissions_and_what_may_be_sent(world):
    db, sent = world
    refused(lambda: q.email_quote(QUOTE, VIEWER), 403)
    refused(lambda: q.email_quote(QUOTE, "stranger"), 403)
    refused(lambda: q.email_quote(QUOTE, SELLER), 404)                  # may edit, but not see other people's quotes
    db.tables["org_members"][1]["permissions"]["view_all"] = True
    for change, status, text in (({"status": "draft"}, 409, "marked as sent"), ({"status": "accepted"}, 409, "marked as sent"),
                                 ({"status": "sent", "contact_id": None}, 409, "Choose a contact"), ({"owner_id": "other"}, 404, "")):
        db.tables["quotes"][0].update(change)
        refused(lambda: q.email_quote(QUOTE, SELLER), status, text)
    db.tables["quotes"][0].update(owner_id=ORG, contact_id="c1")
    for email in ("", "a@b.test, evil@x.test", "no-at-sign", None):
        db.tables["contacts"][0]["email"] = email
        refused(lambda: q.email_quote(QUOTE, SELLER), 409, "no email address")
    refused(lambda: q.email_quote("../etc", OWNER), 422)
    assert sent == []


def test_a_failed_send_can_be_tried_again_and_the_daily_limit(world, monkeypatch):
    db, _sent = world

    def fail(*_a):
        raise RuntimeError("domain not verified buyer@x.test")
    monkeypatch.setattr(q.mail, "send_email", fail)
    for _ in range(3):
        refused(lambda: q.email_quote(QUOTE, OWNER), 502)
    monkeypatch.setattr(q.mail, "send_email", lambda *a: None)
    for n in range(q.PER_DAY):
        other = str(uuid.uuid4())
        db.tables["quotes"].append({**db.tables["quotes"][0], "id": other})
        q.email_quote(other, OWNER)
    refused(lambda: q.email_quote(QUOTE, OWNER), 429, "in a day")


def test_without_a_sender_key_nothing_is_tried(world, monkeypatch):
    monkeypatch.setattr(q.mail, "_key", lambda: "")
    refused(lambda: q.email_quote(QUOTE, OWNER), 503)
