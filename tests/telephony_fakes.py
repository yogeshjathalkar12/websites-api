"""A small in-memory stand-in for the Supabase service client (what raptor/telephony needs: select/eq/ilike/in_/contains/order/limit, insert, update, delete)."""
import re
import uuid

DEFAULTS = {
    'phone_calls': {'alt_ids': [], 'status': 'ringing', 'duration_seconds': 0, 'talk_seconds': 0, 'recording_state': 'none', 'transcript_state': 'none', 'raw': {}},
    'phone_connections': {'settings': {}, 'active': True, 'default_country': 'IN', 'timezone': 'Asia/Kolkata'},
}


class Result:
    def __init__(self, data):
        self.data = data


class Query:
    def __init__(self, db, table):
        self.db, self.table = db, table
        self.filters, self.mode, self.payload, self.size, self.order_by = [], 'select', None, None, None

    def select(self, *_a, **_k): return self
    def eq(self, col, val): self.filters.append(lambda r: r.get(col) == val); return self
    def in_(self, col, vals): self.filters.append(lambda r: r.get(col) in vals); return self
    def contains(self, col, vals): self.filters.append(lambda r: all(v in (r.get(col) or []) for v in vals)); return self

    def ilike(self, col, pattern):
        rx = re.compile('^' + re.escape(pattern).replace('%', '.*') + '$', re.I)
        self.filters.append(lambda r: bool(rx.match(str(r.get(col) or ''))))
        return self

    def order(self, col, desc=False): self.order_by = (col, desc); return self
    def limit(self, n): self.size = n; return self
    def insert(self, payload): self.mode, self.payload = 'insert', payload; return self
    def update(self, payload): self.mode, self.payload = 'update', payload; return self
    def delete(self): self.mode = 'delete'; return self

    def execute(self):
        rows = self.db.tables.setdefault(self.table, [])
        if self.mode == 'insert':
            items = self.payload if isinstance(self.payload, list) else [self.payload]
            made = []
            for item in items:
                row = {'id': str(uuid.uuid4()), **{k: (v.copy() if isinstance(v, (list, dict)) else v) for k, v in DEFAULTS.get(self.table, {}).items()}, **item}
                if self.table == 'phone_calls':
                    for r in rows:
                        if r['connection_id'] == row['connection_id'] and r['provider_call_id'] == row['provider_call_id']:
                            raise Exception('duplicate key value violates unique constraint "phone_calls_unique"')
                rows.append(row)
                made.append(dict(row))
            return Result(made)
        matched = [r for r in rows if all(f(r) for f in self.filters)]
        if self.mode == 'update':
            for r in matched:
                r.update(self.payload)
            return Result([dict(r) for r in matched])
        if self.mode == 'delete':
            self.db.tables[self.table] = [r for r in rows if r not in matched]
            if self.table == 'phone_connections':
                gone = {r['id'] for r in matched}
                for child in ('phone_connection_secrets', 'phone_calls'):
                    self.db.tables[child] = [r for r in self.db.tables.get(child, []) if r.get('connection_id') not in gone]
            return Result([dict(r) for r in matched])
        if self.order_by:
            col, desc = self.order_by
            matched.sort(key=lambda r: str(r.get(col) or ''), reverse=desc)
        if self.size is not None:
            matched = matched[:self.size]
        return Result([dict(r) for r in matched])


class FakeDB:
    def __init__(self, **tables):
        self.tables = {k: [dict(r) for r in v] for k, v in tables.items()}

    def table(self, name):
        return Query(self, name)
