"""raptor/push.py: new notifications go to each registered phone once, titles only, and a phone Expo forgot is switched off."""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from raptor import push  # noqa: E402


class Q:
    def __init__(self, db, table):
        self.db, self.table, self.filters, self.patch, self.lim = db, table, [], None, None

    def select(self, *_a):
        return self

    def is_(self, col, _v):
        self.filters.append(lambda r: r.get(col) is None)
        return self

    def eq(self, col, v):
        self.filters.append(lambda r: r.get(col, False) == v)
        return self

    def gt(self, col, v):
        self.filters.append(lambda r: r.get(col) > v)
        return self

    def in_(self, col, v):
        self.filters.append(lambda r: r.get(col) in v)
        return self

    def order(self, col, desc=False):
        self.desc = desc
        self.sort = col
        return self

    def limit(self, n):
        self.lim = n
        return self

    def update(self, patch):
        self.patch = patch
        return self

    def execute(self):
        rows = [r for r in self.db.tables[self.table] if all(f(r) for f in self.filters)]
        if self.patch is not None:
            for r in rows:
                r.update(self.patch)

        class R:
            data = sorted([dict(r) for r in rows], key=lambda r: r.get('created_at', ''), reverse=getattr(self, 'desc', False))[: self.lim or None]
        return R()


class DB:
    def __init__(self, tables):
        self.tables = tables

    def table(self, name):
        return Q(self, name)


def world():
    return DB({
        'mobile_devices': [
            {'id': 'p1', 'user_id': 'u1', 'token': 'ExponentPushToken[a]', 'pushed_until': '2026-12-11T09:00:00Z', 'disabled_at': None},
            {'id': 'p2', 'user_id': 'u2', 'token': 'ExponentPushToken[b]', 'pushed_until': '2026-12-11T09:00:00Z', 'disabled_at': None},
            {'id': 'p3', 'user_id': 'u3', 'token': 'ExponentPushToken[c]', 'pushed_until': '2026-12-11T09:00:00Z', 'disabled_at': '2026-12-01'}],
        'notifications': [
            {'id': 'n0', 'owner_id': 'u1', 'title': 'Old one', 'created_at': '2026-12-11T08:00:00Z', 'action_url': '/crm'},
            {'id': 'n1', 'owner_id': 'u1', 'title': 'Reply from Asha', 'body': 'We can do Tuesday', 'created_at': '2026-12-11T09:05:00Z', 'action_url': '/crm/contacts'},
            *[{'id': f'm{i}', 'owner_id': 'u2', 'title': f't{i}', 'created_at': f'2026-12-11T09:1{i}:00Z'} for i in range(5)],
            {'id': 'x', 'owner_id': 'u3', 'title': 'to a switched-off phone', 'created_at': '2026-12-11T09:30:00Z'}],
    })


def test_new_ones_once_titles_only_and_a_summary_when_many():
    db, sent = world(), []

    def post(batch):
        sent.extend(batch)
        return [{'status': 'ok'} for _ in batch]
    assert push.run(db, post) == {'phones': 2, 'sent': 2, 'switched_off': 0}
    assert sent[0]['title'] == 'Reply from Asha' and sent[0]['body'] == push.FIXED_BODY and 'Tuesday' not in str(sent)
    assert sent[1]['title'] == '5 new updates in Raptor'
    assert db.tables['mobile_devices'][0]['pushed_until'] == '2026-12-11T09:05:00Z'
    sent.clear()
    assert push.run(db, post)['sent'] == 0 and sent == []                 # nothing twice


def test_a_forgotten_phone_is_switched_off_and_an_unreachable_expo_retries_later():
    db = world()
    assert push.run(db, lambda batch: [{'status': 'error', 'details': {'error': 'DeviceNotRegistered'}} for _ in batch])['switched_off'] == 2
    assert db.tables['mobile_devices'][0]['disabled_at']
    db = world()

    def down(batch):
        raise ConnectionError('expo down')
    assert push.run(db, down)['sent'] == 0
    assert db.tables['mobile_devices'][0]['pushed_until'] == '2026-12-11T09:00:00Z'      # not marked: tried again next run


def test_what_was_read_on_the_computer_does_not_ring_and_two_runs_send_once():
    db, sent = world(), []
    db.tables['notifications'][1]['is_read'] = True

    def post(batch):
        sent.extend(batch)
        push.run(db, lambda b: sent.extend(b) or [{'status': 'ok'} for _ in b])        # a second run while the first is still sending
        return [{'status': 'ok'} for _ in batch]
    assert push.run(db, post) == {'phones': 2, 'sent': 1, 'switched_off': 0}
    assert [m['title'] for m in sent] == ['5 new updates in Raptor']


def test_only_the_people_named_and_quiet_without_the_table():
    db, sent = world(), []
    push.run(db, lambda b: sent.extend(b) or [{'status': 'ok'} for _ in b], people=['u1'])
    assert [m['title'] for m in sent] == ['Reply from Asha']

    class Missing:
        def table(self, name):
            q = Q(DB({name: []}), name)
            q.execute = lambda: (_ for _ in ()).throw(RuntimeError("{'code': 'PGRST205'}"))
            return q
    assert push.run(Missing()) == {'phones': 0, 'sent': 0, 'switched_off': 0}


def test_the_door_needs_the_secret_and_only_takes_ids(monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    monkeypatch.setenv('AUTOMATION_CRON_SECRET', 'right')
    asked = []
    monkeypatch.setattr(push, '_run_for', asked.append)
    app = FastAPI()
    app.include_router(push.router)
    c, one = TestClient(app), 'a' * 8 + '-1111-1111-1111-' + 'b' * 12
    assert c.post('/push/now', json={'people': [one]}).status_code == 401 and not asked
    head = {'X-Automation-Secret': 'right'}
    assert c.post('/push/now', json={'people': [one, 'x', 5]}, headers=head).json() == {'ok': True} and asked == [[one]]
    c.post('/push/now', json={'people': 'x'}, headers=head)
    assert len(asked) == 1
