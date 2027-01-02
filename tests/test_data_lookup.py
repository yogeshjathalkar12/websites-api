"""raptor/data_lookup.py: only listed questions go to a provider, with Raptor's key added here; credits are taken first and given back when nothing came."""
import os
import sys

import pytest
from fastapi import HTTPException

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from raptor import data_lookup as dl  # noqa: E402


class Table:
    """Just enough of the database library for the two tables the keys need."""
    def __init__(self, db, name):
        self.db, self.name, self.where, self.change = db, name, {}, None

    def select(self, *_a):
        return self

    def limit(self, _n):
        return self

    def eq(self, k, v):
        self.where[k] = v
        return self

    def upsert(self, row):
        self.change = ("put", row)
        return self

    def delete(self):
        self.change = ("del", None)
        return self

    def execute(self):
        self.db.reads += self.change is None
        if self.db.broken:
            raise RuntimeError(self.db.broken)
        rows = self.db.tables[self.name]
        hit = [r for r in rows if all(r.get(k) == v for k, v in self.where.items())]
        if self.change and self.change[0] == "put":
            new = self.change[1]
            rows[:] = [r for r in rows if (r["org_id"], r["provider"]) != (new["org_id"], new["provider"])] + [new]
        elif self.change:
            rows[:] = [r for r in rows if r not in hit]
        return type("D", (), {"data": [dict(r) for r in hit]})()


class DB:
    def __init__(self, left=5, on=True):
        self.left, self.on, self.calls, self.reads, self.broken = left, on, [], 0, ""
        self.tables = {"data_provider_keys": [], "org_members": [{"user_id": "boss", "org_id": "org", "is_owner": True, "is_admin": False, "status": "active"},
                                                                 {"user_id": "u", "org_id": "org", "is_owner": False, "is_admin": False, "status": "active"}]}

    def table(self, name):
        return Table(self, name)

    def rpc(self, name, args):
        self.calls.append((name, args))
        if name == "data_lookup_take":
            data = {"ok": False, "why": "off"} if not self.on else {"ok": False, "why": "credits"} if self.left < 1 else {"ok": True, "id": "x", "credits": 1, "left": self.left - 1}
            self.left -= bool(data["ok"])
        elif name == "data_lookup_settle":
            self.left += not args["p_found"]
            data = self.left
        elif name == "data_lookup_by_ref":
            data = "x" if (args["p_org"], args["p_ref"]) == ("org", "-9045") else None
        elif name == "data_lookup_ref":
            data = None
        else:
            data = {"left": self.left, "monthly": 5, "prices": {"apollo": {"person": 1}, "hunter": {"person": 1}}}
        return type("R", (), {"execute": lambda _s: type("D", (), {"data": data})()})()


@pytest.fixture
def world(monkeypatch):
    db, sent = DB(), []
    answer = {"status": 200, "body": {"person": {"name": "Asha Rao"}}}

    def ask(method, url, **kw):
        sent.append((method, url, kw))
        if answer["status"] is None:
            raise dl.requests.ConnectionError("down")
        return type("A", (), {"status_code": answer["status"], "json": lambda _s: answer["body"]})()
    monkeypatch.setattr(dl.requests, "request", ask)
    monkeypatch.setattr(dl, "require_feature", lambda *a: None)
    monkeypatch.setattr(dl.raptor_auth, "get_service_client", lambda: db)
    monkeypatch.setattr(dl.raptor_auth, "_billing_user_id", lambda u: "org")
    monkeypatch.setattr(dl.raptor_auth, "billing_row", lambda o: {"plan": "Core"})
    monkeypatch.setenv("APOLLO_API_KEY", "secret-key")
    monkeypatch.delenv("HUNTER_API_KEY", raising=False)
    dl._calls.clear()
    dl._keys.clear()
    monkeypatch.setenv("EMAIL_KEY_ENCRYPTION_SECRET", "only-for-tests")
    return db, sent, answer


def match(**params):
    return dl.Call(provider="apollo", method="POST", path="/api/v1/people/match", params=params)


def test_a_lookup_costs_one_and_cannot_ask_for_more_than_listed(world):
    db, sent, _ = world
    got = dl.call(match(first_name="Asha", reveal_personal_emails="true", webhook_url="https://evil.test"), "me")
    assert got["body"]["person"]["name"] == "Asha Rao" and got["left"] == 4 and "secret-key" not in str(got)
    _, url, kw = sent[0]
    assert url == "https://api.apollo.io/api/v1/people/match" and kw["headers"]["x-api-key"] == "secret-key" and kw["allow_redirects"] is False
    assert kw["params"] == {"first_name": "Asha", "reveal_personal_emails": "false", "reveal_phone_number": "false"}


@pytest.mark.parametrize("status, body, fails", [(404, {}, False), (200, {"person": None}, False), (500, None, False), (401, {"error": "bad key"}, True), (None, None, True)])
def test_nothing_found_or_trouble_gives_the_credit_back(world, status, body, fails):
    db, _, answer = world
    answer.update(status=status, body=body)
    if fails:
        with pytest.raises(HTTPException) as e:
            dl.call(match(id="1"), "me")
        assert e.value.status_code == 502 and "No credit" in e.value.detail
    else:
        assert dl.call(match(id="1"), "me")["status"] == status
    assert db.left == 5


def test_no_credits_switched_off_unknown_question_and_no_key_never_reach_the_provider(world):
    db, sent, _ = world
    db.left = 0
    for change, code in ((lambda: None, 402), (lambda: setattr(db, "on", False), 503)):
        change()
        with pytest.raises(HTTPException) as e:
            dl.call(match(id="1"), "me")
        assert e.value.status_code == code
    for bad, code in ((dl.Call(provider="apollo", method="GET", path="/api/v1/users"), 400), (dl.Call(provider="hunter", method="GET", path="/v2/email-finder"), 503)):
        with pytest.raises(HTTPException) as e:
            dl.call(bad, "me")
        assert e.value.status_code == code
    assert sent == []


def test_a_phone_number_is_paid_once_collected_later_and_only_by_who_asked(world):
    db, sent, answer = world
    answer["body"] = {"person": {"name": "Asha Rao"}, "phone_enrichment": {"status": "pending"}, "request_id_str": "-9045"}
    got = dl.call(match(id="1", reveal_phone_number="true", webhook_url="https://evil.test"), "me")
    assert sent[0][2]["params"] == {"id": "1", "reveal_personal_emails": "false", "reveal_phone_number": "true", "poll_only": "true"} and got["left"] == 4
    assert db.calls[0][1]["p_action"] == "phone" and ("data_lookup_ref", {"p_id": "x", "p_ref": "-9045"}) in db.calls and db.calls[-1][0] != "data_lookup_settle"

    def collect(ref="-9045"):
        return dl.call(dl.Call(provider="apollo", method="GET", path=f"/api/v1/webhook_result/{ref}"), "me")
    answer.update(status=404, body={"error_details": {"code": "WEBHOOK_RESULT.NOT_FOUND.RESULT_PENDING"}})
    assert collect()["status"] == 404 and db.left == 4                                    # still looking: nothing settled
    n = len(sent)
    assert collect("77")["status"] == 404 and len(sent) == n                              # somebody else's request never reaches Apollo
    answer.update(status=200, body={"webhook_status": "success", "webhook_result": {"people": [{"phone_numbers": [{"sanitized_number": "+12025550116"}]}]}})
    assert collect()["body"]["webhook_result"] and db.left == 4 and db.calls[-1] == ("data_lookup_settle", {"p_id": "x", "p_found": True})
    answer["body"] = {"webhook_status": "success", "webhook_result": {"people": []}}
    collect()
    assert db.calls[-1][1]["p_found"] is False
    with pytest.raises(HTTPException):
        dl.call(dl.Call(provider="apollo", method="GET", path="/api/v1/webhook_result/../users"), "me")


def test_the_status_offers_only_what_has_a_key_and_a_plan(world, monkeypatch):
    assert dl.status("me") == {"left": 5, "monthly": 5, "company": {}, "prices": {"apollo": {"person": 1}}}
    monkeypatch.setattr(dl.raptor_auth, "billing_row", lambda o: {"plan": "Free"})
    assert dl.status("me")["prices"] == {}


def test_too_many_at_once_are_refused(world):
    for _ in range(dl.PER_MINUTE):
        dl._not_too_fast("me", 100.0)
    with pytest.raises(HTTPException):
        dl._not_too_fast("me", 101.0)
    dl._not_too_fast("me", 200.0)


def test_new_companies_for_a_hunt_with_our_page_size_and_only_the_listed_fields(world):
    db, sent, answer = world
    answer["body"] = {"organizations": [{"name": "Smile", "primary_domain": "smile.test"}], "accounts": []}
    ask = dl.Call(provider="apollo", method="POST", path="/api/v1/mixed_companies/search",
                  params={"q_organization_keyword_tags[]": ["dental clinic"], "organization_locations[]": ["Pune, India"], "page": 2, "per_page": 100, "q_organization_name": "x"})
    assert dl.call(ask, "u")["body"]["organizations"] and db.left == 4
    assert sent[0][2]["params"] == {"q_organization_keyword_tags[]": ["dental clinic"], "organization_locations[]": ["Pune, India"], "page": 2, "per_page": 50}
    assert db.calls[0][1]["p_action"] == "companies"
    answer["body"] = {"organizations": [], "accounts": []}
    dl.call(ask, "u")
    assert db.left == 4                                              # an empty page costs the customer nothing


def test_the_companys_key_is_used_by_the_whole_team_first_and_costs_no_credits(world):
    db, sent, answer = world
    dl.save_key(dl.NewKey(provider="apollo", key="company-key-9876"), "boss")
    assert "company-key" not in str(db.tables["data_provider_keys"])                    # encrypted
    assert dl.status("u")["company"] == {"apollo": "9876"} and "company-key" not in str(dl.status("u"))
    dl.call(match(id="a"), "u")
    assert sent[-1][2]["headers"]["x-api-key"] == "company-key-9876" and db.left == 5 and not [c for c in db.calls if c[0] == "data_lookup_take"]
    answer.update(status=403, body={"error": "x"})
    assert dl.call(match(id="a"), "u") == {"status": 403, "body": None, "left": None}   # their account's trouble is theirs to hear about
    answer.update(status=200, body={"person": {"name": "Asha"}})
    dl.remove_key("apollo", "boss")
    dl.call(match(id="a"), "u")
    assert sent[-1][2]["headers"]["x-api-key"] == "secret-key" and db.left == 4          # back to ours, for a credit


def test_the_keys_are_read_once_a_minute_not_for_every_lookup(world):
    db, _sent, _answer = world
    for _ in range(5):
        dl.call(match(id="a"), "u")
    assert db.reads == 1


def test_only_an_owner_or_admin_may_change_a_company_key(world):
    db, _s, _a = world
    for act in (lambda: dl.save_key(dl.NewKey(provider="apollo", key="company-key-9876"), "u"), lambda: dl.remove_key("apollo", "u")):
        with pytest.raises(HTTPException) as e:
            act()
        assert e.value.status_code == 403
    for provider, key in (("nope", "company-key-9876"), ("apollo", "short"), ("apollo", "with a space in it")):
        with pytest.raises(HTTPException) as e:
            dl.save_key(dl.NewKey(provider=provider, key=key), "boss")
        assert e.value.status_code == 400
    assert not db.tables["data_provider_keys"]


def test_when_the_keys_cannot_be_read_nothing_is_spent(world):
    db, sent, _a = world
    db.broken = "connection lost"
    with pytest.raises(HTTPException) as e:
        dl.call(match(id="a"), "u")
    assert e.value.status_code == 503 and not sent and db.left == 5
    db.broken = "PGRST205 Could not find the table"                                     # the SQL is not run yet: as before
    dl.call(match(id="a"), "u")
    assert db.left == 4


def test_address_checkers_and_key_tests_need_the_companys_own_key(world):
    db, sent, answer = world
    health = dl.Call(provider="apollo", method="GET", path="/api/v1/auth/health")
    check = dl.Call(provider="zerobounce", method="GET", path="/v2/validate", params={"email": "a@b.test", "api_key": "raptor-server"})
    for ask in (health, check):
        with pytest.raises(HTTPException) as e:
            dl.call(ask, "u")
        assert e.value.status_code == 503
    assert not sent
    dl.save_key(dl.NewKey(provider="zerobounce", key="zb-key-123456"), "boss")
    answer["body"] = {"status": "valid"}
    assert dl.call(check, "u")["body"] == {"status": "valid"}
    assert sent[0][2]["params"] == {"email": "a@b.test", "ip_address": "", "api_key": "zb-key-123456"} and len(sent[0][2]["headers"]) == 1


def test_a_number_asked_for_with_our_account_is_still_collected_after_a_company_key_came(world):
    db, sent, answer = world
    dl.save_key(dl.NewKey(provider="apollo", key="company-key-9876"), "boss")
    answer["body"] = {"webhook_result": {"people": [{"phone_numbers": [{"raw_number": "+911"}]}]}}
    dl.call(dl.Call(provider="apollo", method="GET", path="/api/v1/webhook_result/-9045"), "u")
    assert sent[-1][2]["headers"]["x-api-key"] == "secret-key"
    dl.call(dl.Call(provider="apollo", method="GET", path="/api/v1/webhook_result/77"), "u")
    assert sent[-1][2]["headers"]["x-api-key"] == "company-key-9876"
