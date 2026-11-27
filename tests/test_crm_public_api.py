"""tests/test_crm_public_api.py: the CRM API with keys (raptor/crm/public_api_router.py). No network: the database is a stand-in."""
import hashlib
import types

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from raptor.crm import public_api_router as api

KEY = "rpt_" + "a1" * 32
HASH = hashlib.sha256(KEY.encode()).hexdigest()
AUTH = {"Authorization": f"Bearer {KEY}"}
RID = "11111111-2222-3333-4444-555555555555"


class Refused(Exception):
    def __init__(self, code, message):
        self.code, self.message = code, message


@pytest.fixture
def setup(monkeypatch):
    calls, answers = [], {}

    def rpc(name, args):
        calls.append((name, args))

        def execute():
            answer = answers.get(name, {"data": [], "next_offset": None})
            if isinstance(answer, Exception):
                raise answer
            return types.SimpleNamespace(data=answer)
        return types.SimpleNamespace(execute=execute)
    monkeypatch.setattr(api, "supabase", types.SimpleNamespace(rpc=rpc))
    api._seen.clear()
    app = FastAPI()
    app.include_router(api.router, prefix="/api/raptor/v1")
    return TestClient(app), calls, answers


def test_the_key_goes_to_the_database_only_as_a_fingerprint(setup):
    client, calls, answers = setup
    answers["api_me"] = {"organization": "Org"}
    assert client.get("/api/raptor/v1/me", headers=AUTH).json() == {"organization": "Org"}
    assert client.get("/api/raptor/v1/me", headers={"X-API-Key": KEY}).status_code == 200
    assert all(args == {"p_hash": HASH} for _, args in calls) and KEY not in str(calls)


def test_no_key_or_a_wrong_shape_never_reaches_the_database(setup):
    client, calls, _ = setup
    for headers in ({}, {"Authorization": "Bearer eyJhbGciOi"}, {"X-API-Key": KEY[:-1]}, {"Authorization": KEY}):
        assert client.get("/api/raptor/v1/contacts", headers=headers).status_code == 401
    assert calls == []


def test_listing_reading_creating_and_changing(setup):
    client, calls, answers = setup
    client.get("/api/raptor/v1/contacts?email=a%40x.in&limit=9999&offset=-3", headers=AUTH)
    assert calls[-1] == ("api_list", {"p_hash": HASH, "p_entity": "contacts", "p_filters": {"email": "a@x.in"}, "p_limit": 500, "p_offset": 0})
    assert client.get(f"/api/raptor/v1/deals/{RID}", headers=AUTH).status_code == 404
    answers["api_list"] = {"data": [{"id": RID}], "next_offset": None}
    assert client.get(f"/api/raptor/v1/deals/{RID}", headers=AUTH).json() == {"id": RID}
    answers["api_save"] = {"id": RID, "title": "D"}
    made = client.post("/api/raptor/v1/deals", headers=AUTH, json={"title": "D"})
    assert made.status_code == 201 and calls[-1][1]["p_id"] is None and calls[-1][1]["p_data"] == {"title": "D"}
    assert client.patch(f"/api/raptor/v1/deals/{RID}", headers=AUTH, json={"value": 5}).status_code == 200
    assert calls[-1][1]["p_id"] == RID
    assert client.delete(f"/api/raptor/v1/deals/{RID}", headers=AUTH).status_code == 405


def test_wrong_requests(setup):
    client, calls, _ = setup
    assert client.get("/api/raptor/v1/users", headers=AUTH).status_code == 404
    assert client.get("/api/raptor/v1/deals/not-an-id", headers=AUTH).status_code == 404
    assert client.get("/api/raptor/v1/deals?limit=many", headers=AUTH).status_code == 400
    for body in (b"", b"[1]", b"{", b'"x"'):
        assert client.post("/api/raptor/v1/contacts", headers=AUTH, content=body).status_code == 400
    assert client.post("/api/raptor/v1/contacts", headers=AUTH, content=b'{"name":"' + b"x" * 200_000 + b'"}').status_code == 413
    assert calls == []


@pytest.mark.parametrize("code,status", [("28000", 401), ("42501", 403), ("P0002", 404), ("22023", 400), ("PGRST202", 503), ("XX000", 500)])
def test_database_refusals_become_answers(setup, code, status):
    client, _, answers = setup
    answers["api_list"] = Refused(code, "why")
    r = client.get("/api/raptor/v1/contacts", headers=AUTH)
    assert r.status_code == status
    if status == 500:
        assert "why" not in r.text


def test_a_key_asking_too_often_waits(setup):
    client, calls, _ = setup
    codes = [client.get("/api/raptor/v1/contacts", headers=AUTH).status_code for _ in range(api.PER_MINUTE + 3)]
    assert codes.count(200) == api.PER_MINUTE and codes[-1] == 429


def test_guessing_keys_is_slowed_down(setup):
    client, calls, _ = setup
    codes = [client.get("/api/raptor/v1/contacts", headers={"X-API-Key": "nope"}).status_code for _ in range(api.BAD_PER_MINUTE + 2)]
    assert codes[0] == 401 and codes[-1] == 429
    assert client.get("/api/raptor/v1/contacts", headers=AUTH).status_code == 429     # same address, for a minute
    other = {**AUTH, "X-Forwarded-For": "203.0.113.5"}
    assert client.get("/api/raptor/v1/contacts", headers=other).status_code == 200
