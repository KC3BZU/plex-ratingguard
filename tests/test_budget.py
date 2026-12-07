"""Offline tests for /budget: today's spend, and an admin's top-up for today only.

Plex and Telegram are fakes; the checker is the first-pass tests' fake on the real Ledger.
"""
import datetime
import json
import time

import pytest

from test_first_pass import DAY1, boot, movie  # noqa: F401  (boot is a fixture)

DAY2 = DAY1 + datetime.timedelta(days=1)
ADMIN, PARENT = 111, 222


class FakeTelegram:
    def __init__(self, guard):
        self.g, self.updates, self.sent, self.commands = guard, [], [], None
        self.edits, self.answers, self.buttons = [], [], []

    def call(self, method, **kw):
        if method == 'setMyCommands':
            self.commands = [c['command'] for c in kw['commands']]
        if method == 'getUpdates':
            self.g.stop.set()   # one batch, then the loop ends
            ups, self.updates = self.updates, []
            return ups
        if method == 'answerCallbackQuery':
            self.answers.append(kw['text'])
        return {}

    def send(self, chat_id, text, buttons=None):
        self.sent.append((chat_id, text))
        self.buttons.append(buttons)
        return {'message_id': 1}

    def edit(self, chat_id, message_id, text, buttons=None):
        self.edits.append((chat_id, text, buttons))


def say(g, uid, text, chat_type='private', chat_id=None):
    """Run one /budget message through telegram_loop; return the replies."""
    g.stop.clear()
    g.tg.sent = []
    g.tg.updates = [{'update_id': 1, 'message': {
        'from': {'id': uid}, 'text': text, 'chat': {'id': chat_id or uid, 'type': chat_type}}}]
    g.telegram_loop()
    return [t for _, t in g.tg.sent]


def tap(g, uid, data, chat_id=None, text='Budget'):
    """Tap an inline button; returns (callback answers, message edits)."""
    g.stop.clear()
    g.tg.answers, g.tg.edits = [], []
    g.tg.updates = [{'update_id': 2, 'callback_query': {
        'id': 'q', 'from': {'id': uid}, 'data': data,
        'message': {'message_id': 7, 'text': text,
                    'chat': {'id': chat_id or uid, 'type': 'private'}}}}]
    g.telegram_loop()
    return g.tg.answers, g.tg.edits


def data(n, which='checks', day=DAY1):
    return f'budget:{which}:+{n}:{day.isoformat()}'


@pytest.fixture
def bot(boot, monkeypatch):  # noqa: F811
    """bot(day=DAY1, admins=None) -> guard with Telegram users 111 (Sam) and 222 (Robin)."""
    monkeypatch.setenv('TELEGRAM_ALLOWED_USERS', f'{ADMIN}:Sam,{PARENT}:Robin')

    def make(day=DAY1, admins=None):
        if admins is not None:
            monkeypatch.setenv('TELEGRAM_ADMIN_USERS', admins)
        rg, g = boot([movie('1'), movie('2'), movie('3')], day=day)
        g.tg = FakeTelegram(g)
        return rg, g
    return make


def spend_past_cap(g):
    """$0.50 cap, $0.75 checks: the first runs, the other two are deferred for budget."""
    g.process(['1'])
    g.process(['2', '3'])
    assert g.checker.calls == 1
    rows = g.store.q('select rk, due, last_error from pending order by rk')
    assert [r['rk'] for r in rows] == ['2', '3']
    assert all('budget' in r['last_error'] and r['due'] > time.time() + 60 for r in rows)


def audits(tmp):
    p = tmp / 'audit.jsonl'
    return [json.loads(line) for line in p.read_text().splitlines()] if p.exists() else []


def topups(tmp):
    return [a for a in audits(tmp) if a['action'] == 'budget-topup']


def test_budget_shows_spend_and_waiting(bot):
    rg, g = bot()
    spend_past_cap(g)
    [reply] = say(g, PARENT, '/budget')
    assert 'budget' in g.tg.commands
    assert f'Budget for {DAY1.isoformat()}' in reply
    assert 'Checks: $0.750 spent of $0.50, $0.000 left' in reply
    assert 'Chat: $0.000 spent of $1.00, $1.000 left' in reply
    assert 'waiting because the budget is spent: 2' in reply


def test_admin_topup_raises_remaining_and_requeues(bot, tmp_path):
    rg, g = bot()
    spend_past_cap(g)
    assert rg.ADMINS == {ADMIN}            # default: the first allowlisted user
    [reply] = say(g, ADMIN, '/budget +2')
    assert "Added $2.00 to today's checks budget" in reply
    assert 'Remaining today: $1.750' in reply and '2 deferred check(s) requeued' in reply
    assert g.checker.ledger.remaining() == pytest.approx(1.75)
    # Due now, and already in the queue: they run on the next worker turn, not in 30 min.
    assert all(r['due'] <= time.time() for r in g.store.q('select due from pending'))
    assert set(g.take_due()) == {'2', '3'}
    g.process(['2', '3'])
    assert g.checker.calls == 3 and g.store.q('select * from pending') == []
    [a] = topups(tmp_path)
    assert (a['by'], a['user_id'], a['budget'], a['usd'], a['day'], a['requeued']) == \
        ('Sam', ADMIN, 'checks', 2.0, DAY1.isoformat(), 2)
    # Spend is never erased: the show still counts it, with the top-up beside it.
    [shown] = say(g, PARENT, '/budget')
    assert 'Checks: $2.250 spent of $0.50 + $2.00 top-up, $0.250 left' in shown


def test_chat_topup(bot):
    rg, g = bot()
    [reply] = say(g, ADMIN, '/budget chat +1.50')
    assert "chat budget" in reply and 'Remaining today: $2.500' in reply
    assert g.checker.ledger.chat_remaining() == pytest.approx(2.5)
    assert g.checker.ledger.chat_budget == pytest.approx(2.5)
    assert g.checker.ledger.remaining() == pytest.approx(0.5)     # checks untouched


def test_non_admin_refused(bot, tmp_path):
    rg, g = bot()
    spend_past_cap(g)
    [reply] = say(g, PARENT, '/budget +1')
    assert reply.startswith('Sorry, only an admin')
    assert g.checker.ledger.remaining() == pytest.approx(-0.25)
    assert all(r['due'] > time.time() + 60 for r in g.store.q('select due from pending'))
    assert not topups(tmp_path)


def test_admin_list_overrides_default(bot):
    rg, g = bot(admins=f'{PARENT}:Robin')
    assert rg.ADMINS == {PARENT}
    assert say(g, ADMIN, '/budget +1')[0].startswith('Sorry')
    assert 'Added $1.00' in say(g, PARENT, '/budget +1')[0]


def test_group_chat_and_strangers_ignored(bot):
    rg, g = bot()
    assert say(g, ADMIN, '/budget +1', chat_type='group', chat_id=-500) == []
    assert say(g, ADMIN, '/budget', chat_type='supergroup', chat_id=-600) == []
    assert say(g, 999, '/budget +1') == []
    assert g.checker.ledger.topups == {'checks': 0.0, 'chat': 0.0}


def test_bounds(bot):
    rg, g = bot()
    for bad in ('/budget 2', '/budget -1', '/budget +abc', '/budget +1e3', '/budget +nan',
                '/budget +1.234', '/budget +1 +1', '/budget reset'):
        assert say(g, ADMIN, bad) == [rg.BUDGET_USAGE], bad
    assert 'more than $0' in say(g, ADMIN, '/budget +0')[0]
    assert 'limited to $5.00' in say(g, ADMIN, '/budget +6')[0]
    assert 'Added $3.00' in say(g, ADMIN, '/budget +3')[0]
    refused = say(g, ADMIN, '/budget +2.01')[0]
    assert 'limited to $5.00' in refused and '$2.00 more is possible' in refused
    assert 'Added $2.00' in say(g, ADMIN, '/budget +$2')[0]
    assert 'limited' in say(g, ADMIN, '/budget +0.01')[0]
    assert 'Added $1.00' in say(g, ADMIN, '/budget chat +1')[0]   # each budget has its own max
    assert g.checker.ledger.topups == {'checks': 5.0, 'chat': 1.0}


def test_topup_survives_restart_and_expires_next_day(bot, tmp_path):
    rg, g = bot()
    say(g, ADMIN, '/budget +2')
    say(g, ADMIN, '/budget chat +1')
    rg, g = bot()                                   # restart, same day
    assert g.checker.ledger.topups == {'checks': 2.0, 'chat': 1.0}
    assert g.checker.ledger.remaining() == pytest.approx(2.5)
    assert g.checker.ledger.spent == 0              # a top-up is not spend
    assert 'limited' in say(g, ADMIN, '/budget +3.01')[0]   # the day's max counts the earlier one
    rg, g = bot(day=DAY2)                           # restart the next day
    assert g.checker.ledger.topups == {'checks': 0.0, 'chat': 0.0}
    assert g.checker.ledger.remaining() == pytest.approx(0.5)
    assert g.checker.ledger.chat_remaining() == pytest.approx(1.0)
    usage = [json.loads(line) for line in (tmp_path / 'usage.jsonl').read_text().splitlines()]
    assert [(r['gate'], r['budget'], r['day']) for r in usage] == \
        [('topup', 'checks', DAY1.isoformat()), ('topup', 'chat', DAY1.isoformat())]


def test_topup_expires_at_rollover_without_restart(bot, monkeypatch):
    rg, g = bot()
    say(g, ADMIN, '/budget +2')
    llm = __import__('sys').modules['llm']
    monkeypatch.setattr(llm.Ledger, '_day', staticmethod(lambda: DAY2.isoformat()))
    assert g.checker.ledger.remaining() == pytest.approx(0.5)
    assert f'Budget for {DAY2.isoformat()}' in say(g, PARENT, '/budget')[0]


# ---- buttons

def test_budget_buttons_for_admins_only(bot):
    rg, g = bot()
    say(g, ADMIN, '/budget')
    assert [b['callback_data'] for b in g.tg.buttons[-1][0]] == [data(1), data(2)]
    say(g, PARENT, '/budget')
    assert g.tg.buttons[-1] is None


def test_button_tops_up_and_requeues(bot, tmp_path):
    rg, g = bot()
    spend_past_cap(g)
    answers, edits = tap(g, ADMIN, data(1))
    assert "Added $1.00 to today's checks budget" in answers[0]
    [(chat, text, buttons)] = edits
    assert chat == ADMIN and text.startswith('Budget\n\n✅ Added $1.00')
    assert 'Remaining today: $0.750' in text and '2 deferred check(s) requeued' in text
    assert buttons == g.budget_buttons('checks', DAY1.isoformat())   # can tap again
    assert set(g.take_due()) == {'2', '3'}
    assert topups(tmp_path)[0]['usd'] == 1.0


def test_button_refused_for_non_admin_and_other_chats(bot, tmp_path):
    rg, g = bot()
    assert tap(g, PARENT, data(2)) == (['Only an admin can top up the budget.'], [])
    assert tap(g, ADMIN, data(2), chat_id=PARENT)[1] == []     # not the tapper's own chat
    assert tap(g, 999, data(2)) == (['Not allowed.'], [])
    assert not topups(tmp_path) and g.checker.ledger.topups['checks'] == 0


def test_button_from_previous_day_refused(bot, tmp_path):
    rg, g = bot(day=DAY2)
    answers, edits = tap(g, ADMIN, data(2, day=DAY1))
    assert 'That button was for 2026-12-06' in answers[0] and edits == []
    assert not topups(tmp_path)
    assert tap(g, ADMIN, 'budget:checks:+500:' + DAY2.isoformat())[0] == ['Unknown button.']


def test_button_bounds(bot):
    rg, g = bot()
    tap(g, ADMIN, data(2))
    tap(g, ADMIN, data(2))
    answers, [(_, text, buttons)] = tap(g, ADMIN, data(2))
    assert 'limited to $5.00' in answers[0] and '⚠️ No top-up' in text and buttons is None
    assert g.checker.ledger.topups['checks'] == 4.0
    assert 'Added $1.00' in tap(g, ADMIN, data(1))[0][0]
    assert 'Added $2.00' in tap(g, ADMIN, data(2, 'chat'))[0][0]
    assert g.checker.ledger.topups == {'checks': 5.0, 'chat': 2.0}


# ---- notices

def notices(g, uid=ADMIN):
    return [(t, b) for (c, t), b in zip(g.tg.sent, g.tg.buttons) if c == uid]


def test_used_up_notice_once_a_day_survives_restart(bot):
    rg, g = bot()
    spend_past_cap(g)
    [(text, buttons)] = notices(g)
    assert text == ("Today's check budget ($0.50) is used up; 2 kid-visible title(s) are waiting "
                    '(they stay visible until checked). Add more for today?')
    assert buttons == g.budget_buttons('checks', DAY1.isoformat())
    assert notices(g, PARENT) == []                 # admins only
    g.store.q('update pending set due=0')
    g.process(['2'])                                # deferred again: no second message
    assert len(notices(g)) == 1
    rg, g = bot()                                   # restart, same day
    g.process(['2'])
    assert notices(g) == []
    rg, g = bot(day=DAY2)                           # next day: $0.50 again, one runs, one waits
    g.process(['2', '3'])
    assert g.checker.calls == 1
    [(text, _)] = notices(g)
    assert 'is used up; 1 kid-visible title(s)' in text


def test_warning_once_a_day(bot):
    rg, g = bot()
    g.checker.cost = 0.45                           # 90% of $0.50
    g.process(['1'])
    g.budget_watch()
    g.budget_watch()
    [(text, buttons)] = notices(g)
    assert text.startswith("Heads-up: today's check budget is 90% used ($0.45 of $0.50)")
    assert buttons is None
    rg, g = bot()
    g.budget_watch()
    assert notices(g) == []


def test_no_warning_after_used_up_notice(bot):
    rg, g = bot()
    spend_past_cap(g)
    say(g, ADMIN, '/budget +0.30')                  # $0.75 of $0.80: 94%, but already told
    g.tg.sent, g.tg.buttons = [], []
    g.budget_watch()
    assert notices(g) == []


def test_chat_budget_used_up(bot):
    rg, g = bot()
    g.chat_budget_spent(PARENT)
    [(text, buttons)] = notices(g, PARENT)
    assert "chat budget ($1.00) is used up" in text and '/budget chat +N' in text and buttons is None
    [(text, buttons)] = notices(g, ADMIN)
    assert text == "Today's chat budget ($1.00) is used up. Add more for today?"
    assert buttons == g.budget_buttons('chat', DAY1.isoformat())
    g.tg.sent, g.tg.buttons = [], []
    g.chat_budget_spent(PARENT)                     # the parent hears it again; admins don't
    assert len(notices(g, PARENT)) == 1 and notices(g, ADMIN) == []
    g.chat_budget_spent(ADMIN)                      # an admin's own reply carries the buttons
    [(text, buttons)] = notices(g, ADMIN)
    assert text.endswith('Add more for today?') and buttons[0][0]['callback_data'] == data(1, 'chat')
