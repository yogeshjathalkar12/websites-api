"""tests/test_review_fixes.py: the security review's findings on the server: two-step sign-in on server routes, the relay never pairing
two people, a Smartflo sign-in never shared, and an invitation changing nothing until it is accepted. No network."""
import base64
import json
from types import SimpleNamespace

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from raptor import relay_router as rr
from raptor import team_router as team
from raptor.telephony.adapters import tata_smartflo
from raptor.utility import raptor_auth as auth


class Query:
    def __init__(self, db, name):
        self.db, self.name, self.filters, self.op, self.values = db, name, [], 'select', None

    def select(self, *a, **k):
        return self

    def eq(self, col, val):
        self.filters.append(lambda r: r.get(col) == val)
        return self

    def neq(self, col, val):
        self.filters.append(lambda r: r.get(col) != val)
        return self

    def in_(self, col, vals):
        self.filters.append(lambda r: r.get(col) in vals)
        return self

    def gte(self, col, val):
        self.filters.append(lambda r: str(r.get(col) or '9') >= val)
        return self

    def ilike(self, col, val):
        return self.eq(col, val)

    def limit(self, n):
        return self

    def delete(self):
        self.op = 'delete'
        return self

    def insert(self, values):
        self.op, self.values = 'insert', values
        return self

    def execute(self):
        if self.name in self.db.missing:
            raise RuntimeError(f'PGRST205 could not find the table public.{self.name}')
        rows = self.db.data.setdefault(self.name, [])
        if self.op == 'insert':
            rows.append({'id': f'{self.name}-{len(rows) + 1}', **self.values})
            return SimpleNamespace(data=[rows[-1]], count=1)
        found = [r for r in rows if all(f(r) for f in self.filters)]
        if self.op == 'delete':
            self.db.data[self.name] = [r for r in rows if r not in found]
        return SimpleNamespace(data=found, count=len(found))


class DB:
    def __init__(self, **data):
        self.data, self.missing = data, set()
        self.auth = SimpleNamespace(admin=SimpleNamespace(
            list_users=lambda page=1, per_page=1000: [SimpleNamespace(id='bob', email='bob@x.test')],
            generate_link=lambda body: SimpleNamespace(properties=SimpleNamespace(action_link='https://link'))))

    def table(self, name):
        return Query(self, name)


# ---------------------------------------------------------------- two-step sign-in

def token(level):
    return 'h.' + base64.urlsafe_b64encode(json.dumps({'aal': level}).encode()).decode().rstrip('=') + '.s'


@pytest.mark.parametrize('level,required,status,refused', [
    ('aal1', True, 'active', True), ('aal2', True, 'active', False), ('aal1', False, 'active', False), ('aal1', True, 'invited', False)])
def test_server_routes_hold_the_two_step_rule(monkeypatch, level, required, status, refused):
    db = DB(org_members=[{'user_id': 'u', 'org_id': 'o', 'status': status}], organizations=[{'id': 'o', 'require_mfa': required}])
    monkeypatch.setattr(auth, 'get_service_client', lambda: db)
    monkeypatch.setattr(auth, 'supabase', SimpleNamespace(auth=SimpleNamespace(get_user=lambda t: SimpleNamespace(user=SimpleNamespace(id='u')))))
    auth._second_step_cache.clear()
    creds = SimpleNamespace(credentials=token(level))
    if refused:
        with pytest.raises(HTTPException) as err:
            auth.get_current_user(creds)
        assert err.value.status_code == 403
    else:
        assert auth.get_current_user(creds) == 'u'


# ---------------------------------------------------------------- the relay

def test_a_teammate_never_takes_the_place_of_another_persons_computer(monkeypatch):
    monkeypatch.setattr(rr, '_verify_token', lambda t, c: {'sub': t, 'relay_scope': 'org1'})
    rr._pairs.clear()
    app = FastAPI()
    app.include_router(rr.router)
    with TestClient(app) as api:
        with api.websocket_connect('/relay/acme?role=desktop&token=owner') as owner_pc:
            with api.websocket_connect('/relay/acme?role=desktop&token=teammate'):
                with api.websocket_connect('/relay/acme?role=mobile&token=owner') as owner_phone:
                    owner_phone.send_text('{"type":"engine_request","token":"secret"}')
                    assert 'secret' in owner_pc.receive_text()
                assert rr._only_desktop('acme') is None          # two people's computers: a provider's request goes to neither


# ---------------------------------------------------------------- Smartflo

def test_knowing_the_email_does_not_hand_out_somebody_elses_sign_in(monkeypatch):
    def fake(method, url, json=None, headers=None, **kw):
        ok = json['password'] == 'right'
        return SimpleNamespace(status_code=200, json=lambda: {'access_token': 'A-TOKEN', 'expires_in': 3600} if ok else {'message': 'no'})
    monkeypatch.setattr(tata_smartflo, 'http', fake)
    tata_smartflo._tokens.clear()
    adapter = next(c for c in vars(tata_smartflo).values() if isinstance(c, type) and '_token' in vars(c))()
    assert adapter._token({'email': 'a@x.test', 'password': 'right'}, {}) == 'A-TOKEN'
    with pytest.raises(Exception):
        adapter._token({'email': 'a@x.test', 'password': 'guess'}, {})


# ---------------------------------------------------------------- invitations

def invite_db(monkeypatch, **extra):
    db = DB(org_members=[{'id': '1', 'user_id': 'boss', 'org_id': 'boss', 'is_owner': True, 'status': 'active', 'email': 'boss@x.test'},
                         {'id': '2', 'user_id': 'bob', 'org_id': 'bob', 'is_owner': True, 'status': 'active', 'email': 'bob@x.test'}],
            organizations=[{'id': 'boss'}, {'id': 'bob'}], raptor_users=[], org_invites=[], audit_log=[], **extra)
    monkeypatch.setattr(team, '_client', lambda: db)
    monkeypatch.setattr(team, '_send_email', lambda *a, **k: None)
    return db


def test_an_invitation_changes_nothing_until_the_person_accepts(monkeypatch):
    db = invite_db(monkeypatch)
    before = [dict(r) for r in db.data['org_members']]
    assert team._adopt_existing_account(db, 'boss', 'boss', 'bob@x.test', {'view_all': True}, None)['waiting_for_them']
    assert db.data['org_members'] == before and {'id': 'bob'} in db.data['organizations']
    mine = team.my_invites('bob')
    assert mine[0]['from'] == 'boss@x.test'
    with pytest.raises(HTTPException):
        team.accept_team_invite(team.InviteRef(id=mine[0]['id']), 'somebody-else')
    team.accept_team_invite(team.InviteRef(id=mine[0]['id']), 'bob')
    bob = [r for r in db.data['org_members'] if r['user_id'] == 'bob' and r['org_id'] == 'boss']
    assert bob and bob[0]['status'] == 'active' and bob[0]['permissions'] == {'view_all': True} and db.data['org_invites'] == []


def test_declining_and_having_data(monkeypatch):
    db = invite_db(monkeypatch)
    team._adopt_existing_account(db, 'boss', 'boss', 'bob@x.test', {}, None)
    team.decline_team_invite(team.InviteRef(id=team.my_invites('bob')[0]['id']), 'bob')
    assert team.my_invites('bob') == [] and {'id': 'bob'} in db.data['organizations']
    db.data['tasks'] = [{'owner_id': 'bob'}]
    with pytest.raises(HTTPException) as err:
        team._adopt_existing_account(db, 'boss', 'boss', 'bob@x.test', {}, None)
    assert err.value.status_code == 409


def test_before_the_sql_is_run_an_existing_account_is_left_alone(monkeypatch):
    db = invite_db(monkeypatch)
    db.missing.add('org_invites')
    with pytest.raises(HTTPException) as err:
        team._adopt_existing_account(db, 'boss', 'boss', 'bob@x.test', {}, None)
    assert err.value.status_code == 409 and {'id': 'bob'} in db.data['organizations']
    assert team.my_invites('bob') == []
