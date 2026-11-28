"""Slack / Teams posting: which addresses are called, what is sent, and who may send. No network."""
import os
import sys
import uuid
from datetime import datetime, timezone

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
os.environ.setdefault("SUPABASE_URL", "")

from fastapi import HTTPException  # noqa: E402

from raptor import chat_alerts as chat  # noqa: E402
from raptor import competitor_watch  # noqa: E402

SLACK = "https://hooks.slack.com/services/T0/B0/abc"
TEAMS = "https://acme.webhook.office.com/webhookb2/x/IncomingWebhook/y"
ORG, OWNER, MEMBER, RIVAL = "org-1", "u-owner", "u-member", str(uuid.uuid4())


class Query:
    def __init__(self, db, name):
        self.db, self.name, self.filters, self.change, self.cap, self.sort = db, name, [], None, None, None

    def select(self, *_a, **_k):
        return self

    def update(self, change):
        self.change = change
        return self

    def eq(self, k, v):
        self.filters.append(lambda r: r.get(k) == v)
        return self

    def neq(self, k, v):
        self.filters.append(lambda r: r.get(k) != v)
        return self

    def gt(self, k, v):
        self.filters.append(lambda r: str(r.get(k)) > str(v))
        return self

    def is_(self, k, _v):
        self.filters.append(lambda r: r.get(k) is None)
        return self

    def order(self, k, desc=False):
        self.sort = (k, desc)
        return self

    def limit(self, n):
        self.cap = n
        return self

    def execute(self):
        if self.name in self.db.broken:
            raise RuntimeError("relation does not exist")
        rows = [r for r in self.db.tables.get(self.name, []) if all(f(r) for f in self.filters)]
        if self.sort:
            rows.sort(key=lambda r: str(r.get(self.sort[0])), reverse=self.sort[1])
        if self.change is not None:
            for r in rows:
                r.update(self.change)
        return type("R", (), {"data": [dict(r) for r in rows[:self.cap]]})()


class DB:
    def __init__(self, tables):
        self.tables, self.broken = tables, set()

    def table(self, name):
        return Query(self, name)


@pytest.fixture
def world(monkeypatch):
    db = DB({
        "org_members": [{"user_id": OWNER, "org_id": ORG, "status": "active", "is_owner": True, "is_admin": False},
                        {"user_id": MEMBER, "org_id": ORG, "status": "active", "is_owner": False, "is_admin": False}],
        "org_chat_hooks": [{"owner_id": ORG, "url": SLACK, "kind": "slack", "send_updates": True, "last_sent_at": "2026-11-20T00:00:00+00:00"}],
        "competitors": [{"id": RIVAL, "owner_id": ORG, "name": "Rival <!channel>", "what_they_sell": "CRM", "strengths": ["cheap"],
                         "playbook": [{"when": "cheaper", "say": "compare totals"}]}],
        "competitor_updates": [],
    })
    sent = []
    monkeypatch.setattr(chat, "supabase", db)
    monkeypatch.setattr(chat, "post", lambda url, payload: sent.append((url, payload)))
    monkeypatch.setattr(competitor_watch, "_paid_organizations", lambda ids: set(ids))
    chat._sent.clear()
    return db, sent


@pytest.mark.parametrize("url,kind", [
    (SLACK, "slack"), (TEAMS, "teams"), ("https://p.westus.logic.azure.com:443/workflows/a?sig=b", "teams"),
    ("http://hooks.slack.com/services/T/B/x", None), ("https://hooks.slack.com.evil.test/services/T/B/x", None), ("https://127.0.0.1/", None),
    ("https://evil.test/.webhook.office.com", None), ("https://webhook.office.com.evil.test/", None), ("https://u@a.webhook.office.com/x", None),
    ("https://a.webhook.office.com:22/x", None), ("https://a.webhook.office.com:bad/x", None), ("", None), ("https://hooks.slack.com\\@evil.test/", None),
])
def test_only_slack_and_teams_addresses(url, kind):
    assert chat.kind_of(url) == kind


def test_post_refuses_other_addresses_and_never_names_the_address():
    with pytest.raises(RuntimeError) as caught:
        chat.post("https://evil.test/secret-token", {})
    assert "secret-token" not in str(caught.value)


def test_messages_cannot_ping_or_disguise_links():
    slack = chat.message("slack", "<!channel> hi", [("A", ["<http://evil.test|click> @here"], "javascript:alert(1)")])["text"]
    assert "<!channel>" not in slack and "<http://evil.test" not in slack and "@here" not in slack and "javascript" not in slack
    teams = chat.message("teams", "t", [("A", ["[click](http://evil.test)"], "https://ok.test/a")])
    content = teams["attachments"][0]["content"]
    assert "[click]" not in str(content["body"]) and content["actions"][0]["url"] == "https://ok.test/a"


def test_a_member_can_share_a_card_and_only_managers_can_test(world):
    db, sent = world
    assert chat.send_card(chat.CardRequest(competitor_id=RIVAL), MEMBER) == {"sent": True, "to": "slack"}
    text = sent[0][1]["text"]
    assert "compare totals" in text and "cheap" in text and "<!channel>" not in text
    with pytest.raises(HTTPException) as refused:
        chat.send_test(MEMBER)
    assert refused.value.status_code == 403
    assert chat.send_test(OWNER)["sent"]


def test_strangers_other_teams_competitors_and_missing_setup_are_refused(world):
    db, sent = world
    for call, status in ((lambda: chat.send_card(chat.CardRequest(competitor_id=RIVAL), "nobody"), 403),
                         (lambda: chat.send_card(chat.CardRequest(competitor_id=str(uuid.uuid4())), MEMBER), 404),
                         (lambda: chat.send_card(chat.CardRequest(competitor_id="x"), MEMBER), 422)):
        with pytest.raises(HTTPException) as refused:
            call()
        assert refused.value.status_code == status
    db.tables["org_chat_hooks"].clear()
    with pytest.raises(HTTPException) as refused:
        chat.send_test(OWNER)
    assert refused.value.status_code == 409
    db.broken.add("org_chat_hooks")
    with pytest.raises(HTTPException) as refused:
        chat.send_test(OWNER)
    assert "2026-12-01_a" in refused.value.detail
    assert sent == []


def test_a_limit_per_hour(world):
    for _ in range(chat.PER_HOUR):
        chat.send_test(OWNER)
    with pytest.raises(HTTPException) as refused:
        chat.send_test(OWNER)
    assert refused.value.status_code == 429


def add(db, n, day, status="new"):
    db.tables["competitor_updates"].append({"competitor_id": RIVAL, "owner_id": ORG, "title": f"update {n}", "summary": "", "url": "https://r.test/p",
                                            "significance": "low", "status": status, "created_at": f"2026-11-{day:02d}T00:00:{n:02d}+00:00"})


def test_new_updates_are_posted_once_and_old_or_hidden_ones_never(world):
    db, sent = world
    add(db, 1, 10)
    add(db, 2, 25)
    add(db, 3, 25, status="hidden")
    now = datetime(2026, 11, 28, tzinfo=timezone.utc)
    assert chat.send_updates(now) == 1
    text = sent[0][1]["text"]
    assert "update 2" in text and "update 1" not in text and "update 3" not in text
    assert chat.send_updates(now) == 0


def test_many_updates_come_in_parts_without_losing_any(world):
    db, sent = world
    for n in range(chat.PER_MESSAGE + 4):
        add(db, n, 25)
    assert chat.send_updates() == 1 and "follow in the next message" in sent[0][1]["text"]
    assert chat.send_updates() == 1
    everything = sent[0][1]["text"] + sent[1][1]["text"]
    assert all(f"update {n}\n" in everything + "\n" for n in range(chat.PER_MESSAGE + 4))


def test_a_failed_post_is_tried_again(world, monkeypatch):
    db, _sent = world
    add(db, 1, 25)
    def fail(url, payload):
        raise RuntimeError("refused")
    monkeypatch.setattr(chat, "post", fail)
    assert chat.send_updates() == 0
    assert db.tables["org_chat_hooks"][0]["last_sent_at"] == "2026-11-20T00:00:00+00:00"


def test_unpaid_organizations_and_missing_tables_send_nothing(world, monkeypatch):
    db, sent = world
    add(db, 1, 25)
    monkeypatch.setattr(competitor_watch, "_paid_organizations", lambda ids: set())
    assert chat.send_updates() == 0 and sent == []
    db.broken.add("org_chat_hooks")
    assert chat.send_updates() == 0
