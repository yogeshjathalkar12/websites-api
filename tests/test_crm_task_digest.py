"""tests/test_crm_task_digest.py: the daily task email (raptor/crm/task_digest.py). No network."""
import types

import pytest

from raptor.crm import booking_mail_router as mail
from raptor.crm import task_digest

ITEMS = [{"user_id": "u1", "to": "a@x.test", "subject": "2 tasks for today", "html": "<ul></ul>"},
         {"user_id": "u2", "to": "b@x.test", "subject": "1 task for today", "html": "<ul></ul>"}]


@pytest.fixture
def setup(monkeypatch):
    calls, sent = [], []

    def rpc(name, args):
        calls.append((name, args))
        return types.SimpleNamespace(execute=lambda: types.SimpleNamespace(data=ITEMS if name == "task_digest_claim" else None))

    def send(message):
        if message["to"] == ["b@x.test"]:
            raise RuntimeError("refused")
        sent.append(message)
    import resend
    monkeypatch.setattr(resend.Emails, "send", send)
    monkeypatch.setattr(mail, "supabase", types.SimpleNamespace(rpc=rpc))
    monkeypatch.setenv("RESEND_API_KEY", "k")
    return calls, sent


def test_each_is_sent_and_a_refused_one_is_put_back(setup):
    calls, sent = setup
    assert task_digest.run() == 1
    assert sent[0]["from"].startswith("Raptor <") and "reply_to" not in sent[0]
    assert calls[-1] == ("task_digest_failed", {"p_user": "u2"})


def test_without_a_key_nothing_is_claimed(setup, monkeypatch):
    calls, _ = setup
    monkeypatch.delenv("RESEND_API_KEY")
    monkeypatch.delenv("RAPTOR_SYSTEM_RESEND_API_KEY", raising=False)
    assert task_digest.run() == 0 and calls == []
