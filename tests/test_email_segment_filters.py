"""raptor/email/segments.py: the city and reply filters are answered by the database, and a filter that cannot be read never widens the audience."""
import pytest

import tests.test_whatsapp_crm_dispatch  # noqa: F401  (sets the keys the modules need before they are imported)
from raptor.email import segments


class Db:
    def __init__(self, answers=None, fail=False):
        self.answers, self.fail, self.asked = answers or {}, fail, []

    def rpc(self, name, args):
        self.asked.append((name, args))
        db = self

        class Q:
            def execute(self):
                if db.fail:
                    raise RuntimeError('Could not find the function')
                return type('R', (), {'data': db.answers.get(args['p_kind'])})()
        return Q()


def test_city_and_replies_come_from_the_database(monkeypatch):
    db = Db({'city': ['a', 'b'], 'replied': ['a'], 'not_replied': None})
    monkeypatch.setattr(segments, 'supabase', db)
    assert segments._condition_contact_ids('acc', {'type': 'city', 'city': ' Pune '}) == {'a', 'b'}
    assert db.asked == [('email_segment_match', {'p_account': 'acc', 'p_kind': 'city', 'p_value': 'Pune'})]
    assert segments._condition_contact_ids('acc', {'type': 'replied'}) == {'a'} and segments._condition_contact_ids('acc', {'type': 'not_replied'}) == set()


def test_a_city_filter_without_a_city_is_nobody(monkeypatch):
    db = Db()
    monkeypatch.setattr(segments, 'supabase', db)
    assert segments._condition_contact_ids('acc', {'type': 'city', 'city': ' '}) == set() and db.asked == []


@pytest.mark.parametrize('match', ['all', 'any'])
def test_a_filter_that_cannot_be_read_stops_the_campaign(monkeypatch, match):
    monkeypatch.setattr(segments, 'supabase', Db(fail=True))
    with pytest.raises(RuntimeError):
        segments.resolve_segment_rules('acc', {'match': match, 'conditions': [{'type': 'replied'}]})
