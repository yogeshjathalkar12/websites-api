"""raptor/good_bad.py - what is good news and what is bad news for a company, from what Raptor already records.

Good: followers growing faster than usual, views or visits up, money in, a good review, kind comments, a customer who writes back after a long silence or asks
for a demo, a deal won. Bad: the same things going the other way, complaints, a run of unhappy people, failed payments, a deal lost.

Two halves:
  * the rules (pure, below): numbers are compared with that company's OWN usual week, and words are judged by fixed phrases. In doubt nothing is said: a wrong
    "bad news" costs more trust than a missing one. No AI, nothing leaves the server.
  * the reading (run()): called by the scheduled run (raptor/tick.py). business_news_add() in the database keeps each thing once and tells the right people
    (db/migrations/2027-01-09_a_good_bad_news.sql).
"""
import logging
import re
import threading
import time
from datetime import datetime, timedelta, timezone

log = logging.getLogger(__name__)
DAY = 86400.0
LOOK_BACK_HOURS = 26          # what just happened; the database knows what was told already
QUIET_DAYS = 30               # "after a long time"
TREND_EVERY = 6 * 3600        # how often one connection's numbers are compared
CONNECTIONS_PER_RUN = 40
UNHAPPY_RUN = 3               # this many unhappy people within a week is news of its own

# ───────────── words ─────────────

_NOT = re.compile(r"\b(not|no|never|nothing|without|isn'?t|wasn'?t|don'?t|didn'?t|doesn'?t|aren'?t|can'?t|won'?t|haven'?t|hardly|nahi|nahin|mat)\b", re.I)
_IF = re.compile(r"\b(would be|will be|could be|hope|hopefully|if)\b", re.I)
# said about us by somebody unhappy; (phrase needs no "not" in front of it)
_BAD = re.compile(r"\b(complain(?:t|ts|ing)?|broken|damaged|disappoint(?:ed|ing)|terrible|horrible|awful|pathetic|worst|useless|rubbish|garbage|scam(?:mers?)?|fraud|cheat(?:ed|ing|ers?)"
                  r"|unacceptable|frustrat(?:ed|ing)|poor (?:service|quality|support|experience)|bad (?:service|quality|support|experience)|waste of (?:time|money)|refund"
                  r"|cancel(?:ling|ing)? (?:my|our|the|this) (?:order|subscription|contract|plan|account|booking|service)|unhappy|bekar|bekaar|ghatiya|bakwas|kharab|dhokha)\b", re.I)
# these hold the "not" themselves
_BAD_NOT = re.compile(r"\b(?:not (?:working|happy|satisfied|acceptable|good enough|as promised|what (?:we|i) ordered)|(?:doesn'?t|does not|don'?t|do not|didn'?t|did not) work|stopped working"
                      r"|still waiting for (?:you|your|a reply|a response|an answer|my|our|the refund|the delivery)|(?:no one|nobody) (?:is )?(?:answer|repl|respond|call)\w*"
                      r"|never (?:buy|use|order|come|work)\w* (?:\w+ )?again)\b", re.I)
_GOOD = re.compile(r"\b(love (?:it|this|these|your|the)|loved|amazing|awesome|excellent|fantastic|brilliant|superb|wonderful|outstanding|very helpful|so helpful|super helpful|really helpful"
                   r"|great (?:work|job|video|content|service|product|team|support|explanation|stuff|experience)|good (?:work|job|video|content|service|product|explanation)|nice (?:work|job|video|one)"
                   r"|well (?:done|made|explained)|best (?:\w+ )?(?:ever|i(?:'ve| have)|video|service|team|product|channel|explanation)|highly recommend(?:ed)?|very happy with|impressed|badhiya|badiya"
                   r"|zabardast|bahut (?:accha|acha|achha)|mast (?:video|hai))\b", re.I)
_DEMO = re.compile(r"\b(?:(?:book|schedule|arrange|set up|setup|fix|want|like|love|see|have|get|need|up for|interested in|open to|request|do|give (?:us|me)|show (?:us|me))\b[^.!?\n]{0,40}\b(?:demo|trial|walk ?through)"
                   r"|(?:demo|trial)\b[^.!?\n]{0,30}\b(?:please|possible|tomorrow|today|this week|next week|monday|tuesday|wednesday|thursday|friday)"
                   r"|(?:let'?s|can we|could we|shall we|happy to|available to|free to|want to|like to)\b[^.!?\n]{0,25}\b(?:meet|talk|speak|(?:have|set up|schedule|book|arrange|do|get on|jump on) a (?:\w+ )?(?:call|meeting)))\b", re.I)
_QUOTED = re.compile(r"^(?:>.*|On .{5,200} wrote:|-{2,} ?Original Message.*|From: .+@.+)$", re.I)


def own_words(text: str) -> str:
    """What they wrote themselves: everything from the quoted older email on is left out."""
    kept = []
    for line in str(text or '').replace('\r', '').split('\n'):
        if _QUOTED.match(line.strip()):
            break
        kept.append(line)
    return '\n'.join(kept).replace('\u2019', "'").strip()[:3000]


def _sentences(text: str):
    return [s for s in re.findall(r"[^.!?\n;]+[.!?;]?", text) if s.strip()]


def _plain(pattern, sentence: str) -> bool:
    """The phrase is there and nothing just before it turns it round ("not broken", "no complaints")."""
    return any(not _NOT.search(' '.join(sentence[:m.start()].split()[-4:])) for m in pattern.finditer(sentence))


def mood(text: str) -> str:
    """'good', 'bad' or '' (neither, both, or not sure)."""
    good = bad = False
    for s in _sentences(own_words(text)):
        asking = s.rstrip().endswith('?')
        if _BAD_NOT.search(s) and not _IF.search(s.split(',')[0]):
            bad = True
        elif not asking and _plain(_BAD, s) and not _IF.search(s):           # "Do you give a refund?" is a question, not a complaint
            bad = True
        if not asking and _plain(_GOOD, s) and not _IF.search(s):          # "It would be great if ..." is a wish
            good = True
    return '' if good == bad else 'good' if good else 'bad'


def unhappy(text: str) -> bool:
    """For a customer's own message: a complaint stays one when it also holds a kind word."""
    words = own_words(text)
    return mood(words) == 'bad' or any(mood(s) == 'bad' for s in _sentences(words))


def wants_demo(text: str) -> bool:
    return any(_plain(_DEMO, s) and not re.search(r"\b(not interested|no thanks?|don'?t (?:want|need))\b", s, re.I) for s in _sentences(own_words(text)))


def short(text: str, n: int = 160) -> str:
    words = ' '.join(own_words(text).split())
    return words if len(words) <= n else words[:n - 1].rsplit(' ', 1)[0] + '…'


# ───────────── numbers ─────────────

def num(v) -> str:
    return f'{int(round(v)):,}'


def stamp(v) -> float:
    return datetime.fromisoformat(str(v).replace('Z', '+00:00')).timestamp()


def value_at(points, when, slack=3 * DAY):
    """The newest value at or before `when`, if it is not older than `slack`: a gap in the record is no comparison."""
    best = None
    for t, v in points:
        if t <= when + 1 and (best is None or t > best[0]):        # a stored time is rounded and may be a hair later
            best = (t, v)
    return best[1] if best and when - best[0] <= slack else None


def weeks(points, now, n=4):
    """How much a running total grew in each of the last n weeks, newest first; None where it is not known."""
    edges = [value_at(points, now - 7 * DAY * i) for i in range(n + 1)]
    return [None if a is None or b is None else a - b for a, b in zip(edges, edges[1:])], edges


STEPS = [100, 250, 500, 1000, 2500, 5000, 10000, 25000, 50000, 100000, 250000, 500000, 1000000]


def followers(points, now, what: str, where: str, ref: str) -> list:
    grown, edges = weeks(points, now)
    this, total, before = grown[0], edges[0], edges[1]
    if this is None:
        return []
    out = []
    passed = [s for s in STEPS if before < s <= total]
    if passed:
        out.append(item('good', 'milestone', f'milestone:{ref}:{passed[-1]}', f'{where} passed {num(passed[-1])} {what}', f'It has {num(total)} now.', days=3650))
    usual = [g for g in grown[1:] if g is not None]
    usual = sum(usual) / len(usual) if usual else None
    if this <= -max(5, before * 0.01):
        out.append(item('bad', 'followers_down', f'followers_down:{ref}', f'{where} lost {num(-this)} {what} in a week', f'From {num(before)} to {num(total)}.', days=7))
    elif (this >= max(5, before * 0.02) and this >= 2 * max(usual, 0)) if usual is not None else this >= max(10, before * 0.05):
        tail = f' A usual week brings {num(max(usual, 0))}.' if usual is not None else ''
        out.append(item('good', 'followers_up', f'followers_up:{ref}', f'{where} gained {num(this)} {what} in a week', f'From {num(before)} to {num(total)}.{tail}', days=7))
    return out


def traffic(this, usual_weeks, what: str, where: str, ref: str, least: float) -> list:
    """This week's views or visits against the average of the weeks before (two at least)."""
    usual_weeks = [u for u in usual_weeks if u is not None]
    if this is None or this < 0 or len(usual_weeks) < 2:
        return []
    usual = sum(usual_weeks) / len(usual_weeks)
    if max(this, usual) < least or usual <= 0:
        return []
    change = round(100 * (this / usual - 1))
    body = f'{num(this)} in the last 7 days. A usual week has {num(usual)}.'
    if change >= 50:
        return [item('good', 'traffic_up', f'traffic_up:{ref}', f'{where}: {what} up {change}%', body, days=7)]
    if change <= -40:
        return [item('bad', 'traffic_down', f'traffic_down:{ref}', f'{where}: {what} down {-change}%', body, days=7)]
    return []


def rating(points, now, where: str, ref: str) -> list:
    new, old = value_at(points, now), value_at(points, now - 30 * DAY, 5 * DAY)
    if new is None or old is None or abs(new - old) < 0.15:
        return []
    up = new > old
    return [item('good' if up else 'bad', 'rating_up' if up else 'rating_down', f'rating:{ref}', f'{where}: rating {"rose" if up else "fell"} to {new:.1f}', f'It was {old:.1f} a month ago.', days=30)]


def item(tone, kind, topic, title, body='', days=3650, url='/connections', **more) -> dict:
    return {'tone': tone, 'kind': kind, 'topic': topic[:200], 'title': title[:190], 'body': body[:500], 'days': days, 'url': url, **more}


FOLLOWERS = {'subscribers': 'subscribers', 'ig_followers': 'followers', 'page_followers': 'followers'}
NETWORK = {'youtube_public': 'YouTube', 'youtube_account': 'YouTube', 'meta_instagram': 'Instagram', 'instagram_public': 'Instagram', 'meta_page': 'Facebook', 'ga4': 'Website',
           'google_reviews': 'Google reviews', 'telegram': 'Telegram'}
TREND_NAMES = [*FOLLOWERS, 'views', 'ga_sessions_day', 'rating']


def trends(conn: dict, rows: list, now: float) -> list:
    """Everything one connection's numbers say. rows: signals with name, value, occurred_at."""
    by = {}
    for r in rows:
        if r.get('value') is not None:
            by.setdefault(r['name'], []).append((stamp(r['occurred_at']), float(r['value'])))
    ref = conn.get('external_id') or conn['id']
    where = f"{NETWORK.get(conn['provider'], conn['provider'])}{' (' + conn['label'] + ')' if conn.get('label') else ''}"[:90]
    out = []
    for name, what in FOLLOWERS.items():
        if name in by:
            out += followers(by[name], now, what, where, f'{name}:{ref}')
    if 'views' in by:
        grown, _ = weeks(by['views'], now)
        out += traffic(grown[0], grown[1:], 'views', where, f'views:{ref}', 100)
    if 'ga_sessions_day' in by:
        midnight = now - now % DAY                                          # whole days only: today is not over
        days = {int(t // DAY): v for t, v in by['ga_sessions_day']}
        known = [sum(days[d] for d in span) if sum(d in days for d in span) == 7 else None
                 for span in (range(int(midnight // DAY) - 7 * (w + 1), int(midnight // DAY) - 7 * w) for w in range(4))]
        out += traffic(known[0], known[1:], 'visits', where, f'visits:{ref}', 50)
    if 'rating' in by:
        out += rating(by['rating'], now, where, ref)
    return out


# ───────────── things that happened on the channels ─────────────

def channel_events(conn: dict, rows: list) -> list:
    """Payments, reviews and comments of one connection from the last day."""
    out, ref = [], conn['id']
    where = NETWORK.get(conn['provider'], conn.get('label') or 'a channel')
    money, kind_words, unkind = {}, [], []
    for r in rows:
        name, text, about = r['name'], r.get('text_value') or '', r.get('entity') or {}
        if name == 'payment_received' and r.get('value'):
            money.setdefault(str(about.get('currency') or '').upper(), []).append(float(r['value']))
        elif name == 'refund':
            out.append(item('bad', 'refund', f"refund:{r['id']}", ' '.join(f"A refund of {str(about.get('currency') or '').upper()} {num(r.get('value') or 0)}".split()), '', at=r['occurred_at']))
        elif name == 'review' and r.get('value') is not None and (r['value'] >= 4 or r['value'] <= 2):
            good = r['value'] >= 4
            out.append(item('good' if good else 'bad', 'review_good' if good else 'review_bad', f"review:{r['id']}", f"A {int(r['value'])}-star Google review", short(text), at=r['occurred_at']))
        elif name in ('comment', 'facebook_comment', 'instagram_comment') and not about.get('mine'):
            {'good': kind_words, 'bad': unkind}.get(mood(text), []).append(r)
        elif name in ('facebook_message', 'instagram_message') and mood(text) == 'bad':
            unkind.append(r)
    for currency, amounts in money.items():
        n = len(amounts)
        out.append(item('good', 'payment', f'payment:{ref}:{currency}', ' '.join(f"{n} payment{'s' if n > 1 else ''} came in: {currency} {num(sum(amounts))}".split()), 'In the last day.', days=1))
    for found, tone, one, many in ((kind_words, 'good', 'Someone said something nice', 'people said something nice'), (unkind, 'bad', 'Someone is unhappy', 'people are unhappy')):
        if found:
            title = f'{one} on {where}' if len(found) == 1 else f'{len(found)} {many} on {where}'
            out.append(item(tone, 'comments_good' if tone == 'good' else 'comments_bad', f'comments_{tone}:{ref}', title, f'"{short(found[0]["text_value"])}"', days=1, at=found[0]['occurred_at']))
    return out


# ───────────── customers ─────────────

def message(m: dict, contact: dict, earlier: list) -> dict:
    """One message a customer sent. earlier: what went between us before it [{direction, type, created_at}]. None = neither good nor bad news."""
    who = contact.get('name') or contact.get('email') or 'A contact'
    base = {'person': contact.get('assignee_id'), 'url': f"/crm/contacts?open={contact['id']}", 'at': m['created_at']}
    if unhappy(m['content']):
        return item('bad', 'complaint', f"complaint:{contact['id']}", f'{who} sounds unhappy', f'"{short(m["content"])}"', days=7, bosses=True, **base)
    at = stamp(m['created_at'])
    theirs = [stamp(e['created_at']) for e in earlier if e.get('direction') == 'inbound']
    ours = [stamp(e['created_at']) for e in earlier if e.get('direction') == 'outbound']
    quiet = 0
    if theirs:
        quiet = int((at - max(theirs)) // DAY)
    elif ours:
        quiet = int((at - min(ours)) // DAY)
    back = quiet >= QUIET_DAYS and bool(ours or theirs)
    demo = wants_demo(m['content'])
    if not back and not demo:
        return None
    say = (f'{who} wrote back after {quiet} days' if theirs else f'{who} answered for the first time, {quiet} days after you wrote') if back else who
    if demo:
        say += ' and wants to talk or see a demo' if back else ' wants to talk or see a demo'
    return item('good', 'wants_demo' if demo else 'came_back', f"good_reply:{contact['id']}", say, f'"{short(m["content"])}"', days=7, **base)


def deal_closed(d: dict, kind: str) -> dict:
    value = f" ({num(d['value'])})" if d.get('value') else ''
    won = kind == 'won'
    return item('good' if won else 'bad', 'deal_won' if won else 'deal_lost', f"deal_{kind}:{d['id']}", f"{'Won' if won else 'Lost'}: {d.get('title') or 'a deal'}{value}",
                '' if won or not d.get('outcome_reason') else f"Reason: {d['outcome_reason']}", url=f"/crm/pipeline?open={d['id']}", person=d.get('assignee_id'), bosses=True, at=d['closed_at'])


def tickets(rows: list, now: float) -> list:
    """rows: the tickets of the last four weeks of one organization."""
    ages = [(now - stamp(t['created_at'])) / DAY for t in rows]
    week, before = sum(a < 7 for a in ages), sum(7 <= a < 28 for a in ages) / 3
    out = [item('bad', 'ticket_urgent', f"ticket:{t['id']}", f"Urgent ticket: {t.get('title') or ''}", '', url=f"/crm/tickets?open={t['id']}", person=t.get('assignee_id'), at=t['created_at'])
           for t, a in zip(rows, ages) if a * 24 < LOOK_BACK_HOURS and t.get('priority') == 'urgent']
    if week >= 4 and week >= 2 * before:
        out.append(item('bad', 'tickets_up', 'tickets_up', f'{week} tickets this week', f'A usual week has {before:.0f}.', url='/crm/tickets', days=7))
    return out


UNHAPPY = ('complaint', 'review_bad', 'comments_bad', 'ticket_urgent')


def unhappy_run(n: int) -> dict:
    return item('bad', 'unhappy_run', 'unhappy_run', f'{n} unhappy people in one week', 'Complaints, bad reviews and comments are coming one after the other. Look for what they have in common.', url='/crm/news', days=7, loud=True)


# ───────────── reading ─────────────

_lock = threading.Lock()
_judged = {}                 # message id -> when: looked at already, so its history is not read again every ten minutes
_compared = {}               # connection id -> when its numbers were last compared


def _db():
    from raptor.utility.raptor_auth import supabase
    return supabase


def _iso(t: float) -> str:
    return datetime.fromtimestamp(t, timezone.utc).isoformat()


def _rows(query) -> list:
    return query.execute().data or []


def _all(make, pages=5) -> list:
    """Supabase answers 1,000 rows at most."""
    out = []
    for i in range(pages):
        got = _rows(make().range(i * 1000, i * 1000 + 999))
        out += got
        if len(got) < 1000:
            break
    return out


def _messages(db, now) -> list:
    fresh = [m for m in _all(lambda: db.table('interactions').select('id, owner_id, contact_id, type, content, created_at').eq('direction', 'inbound')
                             .in_('type', ['email', 'whatsapp', 'sms']).gte('created_at', _iso(now - LOOK_BACK_HOURS * 3600)).order('created_at'))
             if m.get('contact_id') and m['id'] not in _judged][:200]
    if not fresh:
        return []
    people = {}
    ids = sorted({m['contact_id'] for m in fresh})
    for i in range(0, len(ids), 100):
        for c in _rows(db.table('contacts').select('id, owner_id, name, email, assignee_id').in_('id', ids[i:i + 100]).is_('deleted_at', 'null')):
            people[c['id']] = c
    out = []
    for m in fresh:
        contact = people.get(m['contact_id'])
        if contact and contact['owner_id'] == m['owner_id']:
            past = lambda way: _rows(db.table('interactions').select('direction, type, created_at').eq('contact_id', m['contact_id']).eq('direction', way)
                                     .lt('created_at', m['created_at']).order('created_at', desc=way == 'inbound').limit(1))      # their last word, our first one
            found = message(m, contact, past('inbound') + past('outbound'))
            if found:
                out.append({**found, 'org': m['owner_id']})
        _judged[m['id']] = now
    return out


def _deals(db, now) -> list:
    closed = _all(lambda: db.table('deals').select('id, owner_id, title, value, stage, closed_at, assignee_id, outcome_reason').gte('closed_at', _iso(now - LOOK_BACK_HOURS * 3600))
                  .is_('deleted_at', 'null').is_('import_batch_id', 'null').order('closed_at'), 1)
    if not closed:
        return []
    kinds = {(s['owner_id'], s['key']): s['type'] for s in _rows(db.table('pipeline_stages').select('owner_id, key, type').in_('owner_id', sorted({d['owner_id'] for d in closed})).in_('type', ['won', 'lost']))}
    return [{**deal_closed(d, kind), 'org': d['owner_id']} for d in closed if (kind := kinds.get((d['owner_id'], d['stage'])))]


def _tickets(db, now) -> list:
    by = {}
    for t in _all(lambda: db.table('tickets').select('id, owner_id, title, priority, created_at, assignee_id').gte('created_at', _iso(now - 28 * DAY)).is_('deleted_at', 'null').order('created_at', desc=True)):
        by.setdefault(t['owner_id'], []).append(t)
    return [{**n, 'org': org} for org, rows in by.items() for n in tickets(rows, now)]


def _already_told(db, now) -> list:
    """Booked and cancelled meetings and answered quotes: the person had a notice at once, here they only join the list."""
    since, out = _iso(now - LOOK_BACK_HOURS * 3600), []
    for b in _all(lambda: db.table('bookings').select('id, owner_id, host_id, name, title, status, cancelled_by, created_at').gte('created_at', since).order('created_at'), 1):
        out.append({**item('good', 'booked', f"booked:{b['id']}", f"{b['name']} booked a meeting", b.get('title') or '', url='/crm/booking'), 'org': b['owner_id'], 'person': b['host_id'], 'quiet': True, 'at': b['created_at']})
        if b['status'] == 'cancelled' and b.get('cancelled_by') == 'visitor':
            out.append({**item('bad', 'booking_cancelled', f"booking_cancelled:{b['id']}", f"{b['name']} cancelled the meeting", b.get('title') or '', url='/crm/booking'), 'org': b['owner_id'], 'person': b['host_id'], 'quiet': True})
    for q in _all(lambda: db.table('quotes').select('id, owner_id, created_by, number, buyer_name, status, answered_at').gte('answered_at', since).in_('status', ['accepted', 'declined']).order('answered_at'), 1):
        yes = q['status'] == 'accepted'
        out.append({**item('good' if yes else 'bad', 'quote_yes' if yes else 'quote_no', f"quote_{q['status']}:{q['id']}", f"Quote {q['number']} was {q['status']}", q.get('buyer_name') or '',
                           url=f"/crm/quotes?open={q['id']}"), 'org': q['owner_id'], 'person': q.get('created_by'), 'quiet': True, 'at': q['answered_at']})
    return out


def _channels(db, now) -> list:
    conns = {c['id']: c for c in _all(lambda: db.table('connections').select('id, owner_id, provider, label, external_id').eq('status', 'connected').order('id'))}
    out, by = [], {}
    names = ['payment_received', 'refund', 'review', 'comment', 'facebook_comment', 'instagram_comment', 'facebook_message', 'instagram_message']
    for s in _all(lambda: db.table('signals').select('id, connection_id, name, value, text_value, entity, occurred_at').in_('name', names)
                  .gte('occurred_at', _iso(now - LOOK_BACK_HOURS * 3600)).order('occurred_at', desc=True)):
        by.setdefault(s['connection_id'], []).append(s)
    for cid, rows in by.items():
        if cid in conns:
            out += [{**n, 'org': conns[cid]['owner_id'], 'for_all': True} for n in channel_events(conns[cid], rows)]
    due = sorted((c for c in conns.values() if c['provider'] in NETWORK and now - _compared.get(c['id'], 0) >= TREND_EVERY), key=lambda c: _compared.get(c['id'], 0))
    for c in due[:CONNECTIONS_PER_RUN]:
        rows = _all(lambda: db.table('signals').select('name, value, occurred_at').eq('connection_id', c['id']).in_('name', TREND_NAMES).gte('occurred_at', _iso(now - 36 * DAY)).order('occurred_at', desc=True), 2)
        out += [{**n, 'org': c['owner_id'], 'for_all': True} for n in trends(c, rows, now)]
        _compared[c['id']] = now
    return out


def _run_of_unhappy(db, now) -> list:
    counts = {}
    for r in _all(lambda: db.table('business_news').select('org_id').in_('kind', list(UNHAPPY)).gte('created_at', _iso(now - 7 * DAY)).order('created_at')):
        counts[r['org_id']] = counts.get(r['org_id'], 0) + 1
    return [{**unhappy_run(n), 'org': org} for org, n in counts.items() if n >= UNHAPPY_RUN]


def _not_installed(err) -> bool:
    return any(w in str(err) for w in ('PGRST205', 'PGRST202', '42P01', '42883'))


def run(db=None, now: float = None) -> dict:
    db, now = db or _db(), now or time.time()
    try:
        _rows(db.table('business_news').select('id').limit(1))
    except Exception as err:
        if _not_installed(err):
            return {}                                                       # the SQL is not run yet
        raise
    if not _lock.acquire(blocking=False):
        return {}
    try:
        told = 0
        for part in (_messages, _deals, _tickets, _already_told, _channels, _run_of_unhappy):       # each on its own; the run of unhappy people counts what the others just added
            try:
                found = part(db, now)
                for i in range(0, len(found), 200):
                    told += db.rpc('business_news_add', {'p_items': found[i:i + 200]}).execute().data or 0
            except Exception:
                log.exception('good and bad news: %s failed', part.__name__)
                if part is _messages:
                    _judged.clear()                                          # nothing was kept: look at them again next time
                elif part is _channels:
                    _compared.clear()
        for known in (_judged, _compared):
            for key in [k for k, t in known.items() if now - t > 3 * DAY]:
                del known[key]
        return {'new': told}
    finally:
        _lock.release()
