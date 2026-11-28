"""The Monday results email: handed out by the database, sent once, put back when sending fails. No network."""
import os
import sys
from types import SimpleNamespace

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
os.environ.setdefault("SUPABASE_URL", "")

from raptor.crm import weekly_email  # noqa: E402


def setup(monkeypatch, due, fail=(), claim_error=None, key="key"):
    calls, sent = [], []

    def rpc(name, args):
        calls.append((name, args))

        def execute():
            if claim_error and name == "weekly_report_claim":
                raise claim_error
            return SimpleNamespace(data=due if name == "weekly_report_claim" else None)
        return SimpleNamespace(execute=execute)

    def send(to, subject, html, sender):
        if to in fail:
            raise RuntimeError("refused")
        sent.append((to, subject, sender))
    monkeypatch.setattr(weekly_email.mail, "supabase", SimpleNamespace(rpc=rpc))
    monkeypatch.setattr(weekly_email.mail, "_key", lambda: key)
    monkeypatch.setattr(weekly_email.mail, "send_email", send)
    return calls, sent


DUE = [{"user_id": "u1", "to": "a@x.test", "subject": "S", "html": "<p>1</p>"}, {"user_id": "u2", "to": "b@x.test", "subject": "S", "html": "<p>2</p>"}]


def test_sends_each_and_puts_back_a_failure(monkeypatch):
    calls, sent = setup(monkeypatch, DUE, fail=("a@x.test",))
    assert weekly_email.run() == 1
    assert sent == [("b@x.test", "S", "Raptor")]
    assert ("weekly_report_failed", {"p_user": "u1"}) in calls


def test_without_a_key_nothing_is_claimed_and_a_missing_database_part_is_quiet(monkeypatch):
    calls, _ = setup(monkeypatch, DUE, key="")
    assert weekly_email.run() == 0 and calls == []
    setup(monkeypatch, DUE, claim_error=RuntimeError("function not found"))
    assert weekly_email.run() == 0
