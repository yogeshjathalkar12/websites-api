"""tests/test_crm_booking_mail.py: booking emails from Raptor's address (raptor/crm/booking_mail_router.py). No network."""
import types

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from raptor.crm import booking_mail_router as bm

TOKEN = "ab" * 16
MAIL = {"id": "m1", "to": "a@x.test", "subject": "Confirmed", "html": "<div>hi</div>", "reply_to": "host@x.test"}


@pytest.fixture
def setup(monkeypatch):
    calls, sent, state = [], [], {"due": [dict(MAIL)], "fail": None, "claim_error": None}

    def rpc(name, args):
        calls.append((name, args))

        def execute():
            if name == "booking_mail_claim":
                if state["claim_error"]:
                    raise state["claim_error"]
                due, state["due"] = state["due"], []
                return types.SimpleNamespace(data=due)
            return types.SimpleNamespace(data=None)
        return types.SimpleNamespace(execute=execute)

    def send(message):
        if state["fail"]:
            raise state["fail"]
        sent.append(message)
    import resend
    monkeypatch.setattr(resend.Emails, "send", send)
    monkeypatch.setattr(bm, "supabase", types.SimpleNamespace(rpc=rpc))
    monkeypatch.setenv("RESEND_API_KEY", "test-key")
    monkeypatch.delenv("BOOKING_FROM_EMAIL", raising=False)
    bm._seen.clear()
    app = FastAPI()
    app.include_router(bm.router, prefix="/api/raptor/booking-mail")
    return TestClient(app), calls, sent, state


def test_the_page_triggers_that_meetings_email_once(setup):
    client, calls, sent, _ = setup
    assert client.post("/api/raptor/booking-mail/flush", json={"token": TOKEN}).json() == {"ok": True}
    assert calls[0] == ("booking_mail_claim", {"p_token": TOKEN, "p_limit": 5})
    assert sent == [{"from": "Bookings via Raptor <bookings@shoonyaorigins.com>", "to": ["a@x.test"], "subject": "Confirmed", "html": "<div>hi</div>", "reply_to": "host@x.test"}]
    assert calls[1] == ("booking_mail_done", {"p_id": "m1", "p_ok": True, "p_error": None})
    client.post("/api/raptor/booking-mail/flush", json={"token": TOKEN})
    assert len(sent) == 1


def test_a_refused_email_is_recorded_not_raised(setup):
    client, calls, sent, state = setup
    state["fail"] = RuntimeError("domain not verified")
    assert bm.flush_due() == 0 and calls[-1] == ("booking_mail_done", {"p_id": "m1", "p_ok": False, "p_error": "domain not verified"})


def test_nothing_is_claimed_without_a_key_or_with_a_bad_token(setup, monkeypatch):
    client, calls, _, _ = setup
    assert client.post("/api/raptor/booking-mail/flush", json={"token": "'; drop table x"}).json() == {"ok": True}
    assert calls == []
    monkeypatch.delenv("RESEND_API_KEY")
    monkeypatch.delenv("RAPTOR_SYSTEM_RESEND_API_KEY", raising=False)
    assert bm.flush_due() == 0 and calls == [] and client.get("/api/raptor/booking-mail/status").json() == {"configured": False}


def test_a_missing_database_part_is_quiet_and_too_many_requests_wait(setup):
    client, _, _, state = setup
    state["claim_error"] = RuntimeError("function does not exist")
    assert bm.flush_due() == 0
    codes = [client.post("/api/raptor/booking-mail/flush", json={"token": TOKEN}).status_code for _ in range(bm.PER_MINUTE + 1)]
    assert codes[-1] == 429 and codes.count(200) == bm.PER_MINUTE
