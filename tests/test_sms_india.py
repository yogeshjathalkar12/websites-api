"""
tests/test_sms_india.py — the India domestic route: the organization's registered sender name, only for texts that match a registered
template, only to +91, only when switched on. No network, no database.
"""
import pytest

from tests.test_sms_engine import ORG, engine, make_db, send, twilio  # noqa: F401  (twilio is a fixture)

TEMPLATE = {'name': 'Follow up', 'template_id': '1107160000000012345', 'text': 'Dear {#var#}, your meeting is on {#var#}. - Acme'}


def india(**over):
    return {'owner_id': ORG, 'enabled': True, 'sender_id': 'ACMECO', 'entity_id': '1101', 'templates': [TEMPLATE], **over}


GOOD = 'Dear Asha, your meeting is on Monday at 10. - Acme'


@pytest.mark.parametrize('body, matches', [
    (GOOD, True),
    ('  ' + GOOD + '\r\n', True),
    ('Dear Asha, your meeting is on Monday. - Acme. Buy now!', False),      # something added after the template
    ('Hi Asha, your meeting is on Monday. - Acme', False),                  # wording changed
    ('Dear , your meeting is on Monday. - Acme', False),                    # a variable left empty
    ('Dear ' + 'x' * 31 + ', your meeting is on Monday. - Acme', False),    # longer than a variable may be
])
def test_a_text_matches_only_the_registered_wording(body, matches):
    assert bool(engine.matching_template(body, [TEMPLATE])) is matches


def test_characters_that_mean_something_in_patterns_are_ordinary():
    template = {'text': 'Offer (50% off) *today* [Acme] {#var#}.'}
    assert engine.matching_template('Offer (50% off) *today* [Acme] now.', [template])
    assert not engine.matching_template('Offer 50% off today Acme now.', [template])


def test_switched_on_the_text_goes_from_the_sender_name(twilio):
    db = make_db(sms_india=[india()])
    send(db, body=GOOD)
    assert twilio.sent[0]['From'] == 'ACMECO' and twilio.sent[0]['Body'] == GOOD
    assert set(twilio.sent[0]) <= {'To', 'From', 'Body', 'StatusCallback'}


def test_a_text_that_matches_no_template_is_not_sent_or_stored(twilio):
    db = make_db(sms_india=[india()])
    with pytest.raises(engine.SendError) as err:
        send(db, body='Hello')
    assert err.value.code == 'dlt_template' and not err.value.temporary and 'registered India' in str(err.value)
    assert twilio.sent == [] and db.rows('sms_messages') == []


@pytest.mark.parametrize('rows', [[], [india(enabled=False)], [india(sender_id='')], [india(owner_id='someone-else')]])
def test_off_or_not_set_up_nothing_changes(twilio, rows):
    send(make_db(sms_india=rows), body='Hello')
    assert twilio.sent[0]['From'] == '+14155550100'


def test_other_countries_keep_the_twilio_number(twilio):
    send(make_db(sms_india=[india()]), phone='+14155550199', body='Hello')
    assert twilio.sent[0]['From'] == '+14155550100'


class Failing:
    def __init__(self, db, message):
        self.db, self.message = db, message

    def table(self, name):
        if name == 'sms_india':
            raise RuntimeError(self.message)
        return self.db.table(name)

    def __getattr__(self, name):
        return getattr(self.db, name)


def test_before_the_database_file_is_run_texts_go_as_before(twilio):
    send(Failing(make_db(), "{'code': 'PGRST205', 'message': \"Could not find the table 'public.sms_india'\"}"), body='Hello')
    assert twilio.sent[0]['From'] == '+14155550100'


def test_if_the_settings_cannot_be_read_the_text_waits(twilio):
    with pytest.raises(engine.Wait):
        send(Failing(make_db(), 'connection reset'), body=GOOD)
    assert twilio.sent == []
