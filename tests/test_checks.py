"""The checks record: what the screening models were shown and answered for each title, and how
long each gate and model call took, so a model can later be tested on a household's own
history. Recording must never change or break screening."""
import json
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..', 'app'))

import providers  # noqa: E402
from test_basic import FakeChecker, FakePlex, env, load  # noqa: E402,F401  (env is a fixture)


def movie(rk='m', title='Film', rating='G'):
    return {'ratingKey': rk, 'type': 'movie', 'title': title, 'contentRating': rating}


def guard(items, verdict='allow', report_only='1', monkeypatch=None):
    if monkeypatch:
        monkeypatch.setenv('REPORT_ONLY', report_only)
    rg = load('ratingguard')
    g = rg.Guard()
    g.plex, g.checker = FakePlex(items), FakeChecker(verdict)
    return rg, g


def test_screened_title_is_recorded_with_its_input_and_answers(env):
    rg, g = guard([movie()], verdict='allow')
    g.process(['m'])
    (row,) = g.store.checks()
    sub = json.loads(row['subject'])
    assert sub['title'] == 'Film' and sub['plex_rating'] == 'G'     # what the models saw
    assert json.loads(row['rks']) == ['m'] and row['rk'] == 'm'
    assert json.loads(row['light']) == {'plausible': True}
    assert json.loads(row['deep'])['verdict'] == 'allow'
    assert (row['verdict'], row['gate'], row['policy']) == ('allow', 'deep', rg.POLICY)
    assert row['light_ms'] >= 0 and row['deep_ms'] >= 0


def test_hold_is_recorded_and_joins_the_hold(env, monkeypatch):
    rg, g = guard([movie()], verdict='hold', report_only='0', monkeypatch=monkeypatch)
    g.process(['m'])
    (row,) = g.store.checks()
    assert (row['verdict'], row['gate']) == ('hold', 'deep') and row['target']
    held = g.store.q('select h.state from hold_items i join holds h on h.id=i.hold_id '
                     'where i.rk=?', row['rk'])
    assert held   # a parent's later Allow or Keep on this hold labels the recorded check


def test_light_only_title_has_no_deep_columns(env):
    rg, g = guard([movie(rating='PG-13')])          # not kid-visible: no deep check
    g.process(['m'])
    (row,) = g.store.checks()
    assert row['gate'] == 'light' and row['deep'] is None and row['deep_ms'] is None


def test_a_recording_failure_never_touches_screening(env):
    rg, g = guard([movie()], verdict='allow')

    def broken(**cols):
        raise RuntimeError('disk full')
    g.store.add_check = broken
    g.process(['m'])
    assert g.store.item('m')['coverage'] == 'full'   # screened and marked done all the same


def test_ledger_records_ms_on_the_attempt_that_answered(env):
    llm = load('llm')
    led = llm.Ledger(str(env))
    first = providers.Usage('anthropic', 'claude-opus-5-5', input_tokens=10)
    second = providers.Usage('anthropic', 'claude-sonnet-5-5', input_tokens=10)
    turn = providers.Turn(text='', tool_calls=[], finish='end', usage=second,
                          attempts=[first, second], model='claude-sonnet-5-5')
    led.add('claude-opus-5-5', 'deep', 'Film', turn, ms=1234)
    led.add('claude-haiku-5-5', 'light', 'Film',
            providers.Usage('anthropic', 'claude-haiku-5-5', input_tokens=5))
    recs = [json.loads(line) for line in open(led.path)]
    assert 'ms' not in recs[0] and recs[1]['ms'] == 1234
    assert 'ms' not in recs[2]                        # no timing given, none recorded


def test_recording_keeps_answers_and_times_even_when_a_gate_fails(env):
    llm = load('llm')

    class Failing(FakeChecker):
        def deep(self, sub):
            raise llm.Unavailable('gate 2 refused')
    rec = llm.Recording(Failing())
    assert rec.light({'title': 'x'}) == {'plausible': True}
    try:
        rec.deep({'title': 'x'})
    except llm.Unavailable:
        pass
    assert rec.answers == {'light': {'plausible': True}}
    assert set(rec.ms) == {'light', 'deep'}
