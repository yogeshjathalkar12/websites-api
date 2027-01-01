"""raptor/email/health_alert.py: what counts as red, and that it is asked once an hour and fails soft."""
from raptor.email import health_alert
from raptor.email.health_alert import red_reasons

GOOD = {'id': 'x', 'name': 'X', 'sent_7': 40, 'bounced_7': 0, 'sent_30': 160, 'bounced_30': 0, 'complaints_30': 0, 'paused': [], 'mx': 'pass', 'spf': 'pass', 'dmarc': 'warn', 'listed': False}
red = lambda **more: bool(red_reasons({**GOOD, **more}))


def test_red_is_exactly_what_the_page_calls_red():
    assert not red() and not red(listed=None, mx=None, spf=None)
    assert red(listed=True) and red(paused=['blocked']) and red(paused=['bounces']) and not red(paused=['sign_in', 'other'])
    assert red(sent_7=100, bounced_7=5) and not red(sent_7=100, bounced_7=4) and not red(sent_7=20, bounced_7=2)
    assert red(sent_7=5, bounced_7=0, sent_30=50, bounced_30=4) and not red(sent_7=4, bounced_7=3, sent_30=10, bounced_30=5)
    assert red(complaints_30=2) and not red(complaints_30=1) and not red(complaints_30=2, sent_30=1000)
    assert red(spf='fail') and red(mx='fail') and not red(spf='warn') and not red(spf='fail', sent_30=0)


class DB:
    def __init__(self, error=None):
        self.calls, self.error = [], error

    def rpc(self, name, args):
        self.calls.append((name, args))

        class R:
            @staticmethod
            def execute():
                if self.error:
                    raise RuntimeError(self.error)

                class D:
                    data = {'companies': [GOOD, {**GOOD, 'id': 'y', 'name': 'Y', 'listed': True}]} if name == 'mail_health_figures' else 1
                return D
        return R


def test_only_the_red_ones_are_passed_on_and_once_an_hour(monkeypatch):
    monkeypatch.setattr(health_alert, '_last', 0.0)
    db = DB()
    assert health_alert.check_due(db, 10_000) == {'told': 1}
    assert [r['id'] for r in db.calls[1][1]['p_reds']] == ['y'] and 'blocklist' in db.calls[1][1]['p_reds'][0]['why']
    assert health_alert.check_due(db, 10_100) == {} and len(db.calls) == 2
    health_alert.check_due(db, 14_000)
    assert len(db.calls) == 4


def test_nothing_before_the_sql(monkeypatch):
    monkeypatch.setattr(health_alert, '_last', 0.0)
    assert health_alert.check_due(DB('PGRST202 Could not find the function'), 10_000) == {}
