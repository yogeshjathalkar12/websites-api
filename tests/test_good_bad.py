"""raptor/good_bad.py: the words, the numbers, and one whole run on made-up data."""
import os
import sys
import time

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from raptor import good_bad as gb  # noqa: E402

NOW = 1_800_000_000.0
DAY = gb.DAY

BAD = ["The pump is still not working and nobody answers the phone.", "I am very disappointed with this.", "Worst service ever", "Please cancel our subscription today.", "This is a scam",
       "We are still waiting for your reply, this is unacceptable.", "I want a refund.", "The parts arrived broken.", "It doesn't work at all.", "bilkul bakwas service", "We will never use you again",
       "We are not happy with the quality."]
GOOD = ["Great video!", "I love this", "Very helpful, thank you", "Excellent explanation", "best channel ever", "Zabardast!", "Well explained, keep going", "We are very happy with the result."]
NEITHER = ["No complaints so far.", "Do you give a refund?", "Can I cancel my subscription at any time?", "It is not a scam, right?", "Not great, not terrible", "Would be great if you add Hindi", "Ok thanks",
           "What is the price?", "Nothing broken here", "Great video but the audio is terrible", "We are still waiting for the budget.", "I am not disappointed", "Please send the invoice", "",
           "If it does not work we will tell you", "Thanks\n\nOn Mon, 3 Jan 2027, Raptor <a@b.c> wrote:\n> this is the worst problem", "We never received many leads before, tell me more"]


@pytest.mark.parametrize("texts, want", [(BAD, 'bad'), (GOOD, 'good'), (NEITHER, '')])
def test_words(texts, want):
    assert [(t, gb.mood(t)) for t in texts if gb.mood(t) != want] == []


def test_a_customer_who_wants_to_talk():
    yes = ["Yes, please book a demo for us", "Can we have a demo next week?", "Could we set up a call on Tuesday?", "Would love to see a demo.", "Let's meet tomorrow", "A demo would be possible on Friday"]
    no = ["We don't want a demo.", "Not interested in a demo", "No need to book a demo", "Thanks for the demo", "Please call the office", "I have seen it"]
    assert [t for t in yes if not gb.wants_demo(t)] == [] and [t for t in no if gb.wants_demo(t)] == []


def line(*weekly, start=1000):
    """A running total with one reading a day; weekly growth, oldest week first."""
    points, total = [(NOW - len(weekly) * 7 * DAY, start)], start
    for w, grow in enumerate(weekly):
        for d in range(1, 8):
            points.append((NOW - (len(weekly) - w) * 7 * DAY + d * DAY, total + grow * d / 7))
        total += grow
    return points


def kinds(items):
    return [i['kind'] for i in items]


def test_followers_are_compared_with_the_usual_week():
    look = lambda *w, **k: gb.followers(line(*w, **k), NOW, 'subscribers', 'YouTube', 'x')
    assert kinds(look(8, 9, 8, 60)) == ['followers_up'] and '60 subscribers' in look(8, 9, 8, 60)[0]['title']
    assert look(40, 40, 40, 45) == []                               # growing as always
    assert kinds(look(8, 9, 8, -30)) == ['followers_down']
    assert look(8, 9, 8, -3) == [] and look(0, 0, 0, 3) == []       # one or two people are not news
    assert kinds(look(8, 9, 8, 9, start=970)) == ['milestone']
    assert gb.followers([(NOW, 500)], NOW, 'subscribers', 'YouTube', 'x') == []       # connected today: nothing to compare with
    gap = [p for p in line(8, 9, 8, 60) if p[0] < NOW - 20 * DAY or p[0] > NOW - DAY]
    assert gb.followers(gap, NOW, 'subscribers', 'YouTube', 'x') == []                # a hole in the record is not a jump


def test_views_and_visits():
    rows = lambda name, points: [{'name': name, 'value': v, 'occurred_at': gb._iso(t)} for t, v in points]
    yt = {'id': 'c', 'provider': 'youtube_public', 'label': 'Falcon'}
    assert kinds(gb.trends(yt, rows('views', line(1000, 1000, 1000, 400)), NOW)) == ['traffic_down']
    assert kinds(gb.trends(yt, rows('views', line(1000, 1000, 1000, 2000)), NOW)) == ['traffic_up']
    assert gb.trends(yt, rows('views', line(1000, 1000, 1000, 1200)), NOW) == [] == gb.trends(yt, rows('views', line(10, 10, 10, 40)), NOW)
    ga = {'id': 'g', 'provider': 'ga4'}
    visits = lambda *w: rows('ga_sessions_day', [(NOW - NOW % DAY - (len(w) * 7 - i) * DAY, w[i // 7] / 7) for i in range(len(w) * 7)])
    assert kinds(gb.trends(ga, visits(700, 700, 700, 210), NOW)) == ['traffic_down'] and gb.trends(ga, visits(700, 700, 700, 600), NOW) == []
    assert gb.trends(ga, visits(700, 210), NOW) == []                # one week is not a habit
    assert kinds(gb.trends({'id': 'r', 'provider': 'google_reviews'}, rows('rating', [(NOW - 31 * DAY, 4.6), (NOW, 4.3)]), NOW)) == ['rating_down']


def msg(text, *earlier, who=None):
    return gb.message({'content': text, 'created_at': gb._iso(NOW)}, who or {'id': 'c1', 'name': 'Asha', 'assignee_id': 'p1'}, [{'direction': d, 'created_at': gb._iso(NOW - days * DAY)} for d, days in earlier])


def test_customers():
    back = msg('Hello, sorry for the silence. Can we have a demo this week?', ('inbound', 47), ('outbound', 60))
    assert (back['tone'], back['person'], back['title']) == ('good', 'p1', 'Asha wrote back after 47 days and wants to talk or see a demo')
    assert msg('Hi', ('outbound', 40))['title'] == 'Asha answered for the first time, 40 days after you wrote'
    assert msg('Hi', ('inbound', 3), ('outbound', 90)) is None and msg('Hi') is None
    bad = msg('The machine is not working', ('inbound', 47))
    assert (bad['tone'], bad['bosses']) == ('bad', True)                     # a complaint after a long silence is not good news


def test_money_reviews_and_comments():
    at = gb._iso(NOW)
    sig = lambda name, value=None, text='', **about: {'id': name + str(value) + text, 'name': name, 'value': value, 'text_value': text, 'entity': about, 'occurred_at': at}
    out = gb.channel_events({'id': 'c', 'provider': 'youtube_public'}, [
        sig('payment_received', 1000, currency='INR'), sig('payment_received', 500, currency='INR'), sig('review', 5, 'Great work'), sig('review', 1, 'Never came'), sig('review', 3, 'ok'),
        sig('comment', text='Great video!'), sig('comment', text='I love this'), sig('comment', text='Worst advice'), sig('comment', text='I love this', mine=True), sig('refund', 90, currency='usd')])
    assert sorted((i['tone'], i['title']) for i in out) == [
        ('bad', 'A 1-star Google review'), ('bad', 'A refund of USD 90'), ('bad', 'Someone is unhappy on YouTube'),
        ('good', '2 payments came in: INR 1,500'), ('good', '2 people said something nice on YouTube'), ('good', 'A 5-star Google review')]


def test_tickets():
    t = lambda days, p='medium': {'id': f'{days}{p}', 'created_at': gb._iso(NOW - days * DAY), 'priority': p, 'title': 'x'}
    assert kinds(gb.tickets([t(1), t(2), t(3), t(4), t(10)], NOW)) == ['tickets_up'] and gb.tickets([t(d) for d in range(1, 27)], NOW) == []
    assert kinds(gb.tickets([t(.5, 'urgent'), t(5, 'urgent')], NOW)) == ['ticket_urgent']


class Q:
    def __init__(self, db, table):
        self.db, self.rows, self.keep, self.cut = db, db.tables.get(table, []), [], None

    def __getattr__(self, name):
        tests = {'eq': lambda a, b: a == b, 'gte': lambda a, b: a is not None and a >= b, 'lt': lambda a, b: a < b, 'in_': lambda a, b: a in b, 'is_': lambda a, b: a is None}
        if name in tests:
            return lambda col, v: (self.keep.append(lambda r: tests[name](r.get(col), v)), self)[1]
        if name == 'order':
            def order(col, desc=False):
                self.sort = (col, desc)
                return self
            return order
        if name == 'limit':
            return lambda n: (setattr(self, 'cut', (0, n)), self)[1]
        if name == 'range':
            return lambda a, b: (setattr(self, 'cut', (a, b + 1)), self)[1]
        if name == 'select':
            return lambda *_a: self
        raise AttributeError(name)

    def execute(self):
        rows = [r for r in self.rows if all(k(r) for k in self.keep)]
        if 'sort' in self.__dict__:
            rows.sort(key=lambda r: r.get(self.sort[0]) or '', reverse=self.sort[1])
        return type('R', (), {'data': rows[slice(*self.cut)] if self.cut else rows})


class DB:
    def __init__(self, **tables):
        self.tables, self.told = tables, []

    def table(self, name):
        if name == 'business_news' and name not in self.tables:
            raise RuntimeError("PGRST205 Could not find the table")
        return Q(self, name)

    def rpc(self, _name, args):
        self.told += args['p_items']
        return type('E', (), {'execute': lambda _s: type('R', (), {'data': len(args['p_items'])})})()


def test_a_whole_run():
    now = time.time()
    at = lambda days: gb._iso(now - days * DAY)
    gb._judged.clear(); gb._compared.clear()
    db = DB(business_news=[{'id': i, 'org_id': 'o1', 'kind': 'complaint', 'created_at': at(1)} for i in range(3)],
            interactions=[{'id': 'm1', 'owner_id': 'o1', 'contact_id': 'c1', 'type': 'email', 'direction': 'inbound', 'content': 'Back now, sorry', 'created_at': at(.1)},
                          {'id': 'm0', 'owner_id': 'o1', 'contact_id': 'c1', 'type': 'email', 'direction': 'outbound', 'content': 'Hello', 'created_at': at(50)},
                          {'id': 'm2', 'owner_id': 'o2', 'contact_id': 'c1', 'type': 'email', 'direction': 'inbound', 'content': 'This is a scam', 'created_at': at(.1)}],
            contacts=[{'id': 'c1', 'owner_id': 'o1', 'name': 'Asha', 'assignee_id': 'p1'}],
            deals=[{'id': 'd1', 'owner_id': 'o1', 'title': 'Big one', 'value': 5000, 'stage': 'won', 'closed_at': at(.2)}, {'id': 'd2', 'owner_id': 'o1', 'title': 'Old', 'stage': 'won', 'closed_at': at(9)}],
            pipeline_stages=[{'owner_id': 'o1', 'key': 'won', 'type': 'won'}],
            connections=[{'id': 'y', 'owner_id': 'o1', 'provider': 'youtube_public', 'label': 'Falcon', 'external_id': 'UC', 'status': 'connected'}],
            signals=[{'id': f's{d}', 'connection_id': 'y', 'name': 'subscribers', 'value': 500 + (60 if d == 0 else 0), 'occurred_at': at(d)} for d in range(0, 30)])
    assert gb.run(db, now)['new'] == 4
    assert sorted((i['org'], i['kind']) for i in db.told) == [('o1', 'came_back'), ('o1', 'deal_won'), ('o1', 'followers_up'), ('o1', 'unhappy_run')]   # a contact of another company is never mixed in
    db.told.clear()
    gb.run(db, now)
    assert 'came_back' not in kinds(db.told) and 'followers_up' not in kinds(db.told)        # not worked out again every ten minutes


def test_nothing_before_the_sql_is_run():
    assert gb.run(DB(), NOW) == {}
