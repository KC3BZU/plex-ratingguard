"""Shadow mode (#33): a candidate model screens the same titles, only its decision is recorded,
and /shadow compares it with the trusted model."""
import json
import os
import sys
import time
from types import SimpleNamespace as NS

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..', 'app'))

import providers  # noqa: E402
from test_basic import FakeChecker, FakePlex, env, load  # noqa: E402,F401  (env is a fixture)


class FakeShadow:
    """A candidate checker: fixed answers, counts calls, optional failure."""
    def __init__(self, deep='allow', light=None, fail=None):
        self.ledger = NS(spent=0.0)
        self.deep_verdict, self.light_answer, self.fail = deep, light, fail
        self.calls = []

    def light(self, sub):
        self.calls.append('light')
        self.ledger.spent += 0.001
        return self.light_answer or {'plausible': True}

    def deep(self, sub):
        self.calls.append('deep')
        if self.fail:
            raise self.fail
        self.ledger.spent += 0.01
        return {'verdict': self.deep_verdict, 'suitable_rating': 'PG-13', 'reason': 'candidate'}


def movie(rk='m', title='Film', rating='G'):
    return {'ratingKey': rk, 'type': 'movie', 'title': title, 'contentRating': rating}


@pytest.fixture
def shadowed(env, monkeypatch):
    monkeypatch.setenv('SHADOW_DEEP_MODEL', 'claude-sonnet-5-5')
    monkeypatch.setenv('REPORT_ONLY', '0')

    def make(items, trusted='hold', candidate=None):
        rg = load('ratingguard')
        g = rg.Guard()
        g.plex, g.checker = FakePlex(items), FakeChecker(trusted)
        g.shadow = candidate or FakeShadow()
        return rg, g
    return make


# ---------------------------------------------------------------- startup

def test_off_by_default(env):
    rg = load('ratingguard')
    g = rg.Guard()
    assert g.shadow is None
    assert 'Shadow mode is off' in g.shadow_command()


def test_startup_builds_candidate_with_its_own_budget(env, monkeypatch):
    monkeypatch.setenv('SHADOW_DEEP_MODEL', 'claude-sonnet-5-5')
    rg = load('ratingguard')
    g = rg.Guard()
    sc = g.shadow
    assert sc.model('deep') == 'claude-sonnet-5-5' and sc.model('light') == 'claude-haiku-5-5'
    assert sc.roles['deep'] is g.checker.roles['deep']          # same provider, reused
    assert sc.ledger.budget == 0.25
    assert sc.ledger.path == os.path.join(str(env), 'shadow', 'usage.jsonl')
    assert sc.ledger is not g.checker.ledger


def test_another_provider_needs_opt_in(env, monkeypatch):
    monkeypatch.setenv('SHADOW_LIGHT_MODEL', 'qwen3:8b')
    monkeypatch.setenv('SHADOW_PROVIDER', 'ollama')
    rg = load('ratingguard')
    with pytest.raises(SystemExit, match='ALLOW_MIXED_PROVIDERS'):
        rg.Guard()
    monkeypatch.setenv('ALLOW_MIXED_PROVIDERS', '1')
    rg = load('ratingguard')
    g = rg.Guard()
    assert g.shadow.roles['light'].name == 'ollama'
    assert g.shadow.roles['deep'] is g.checker.roles['deep']    # deep stays trusted
    assert g.shadow.ledger.prices.free == {'ollama'}


def test_unpriced_candidate_refuses_to_start(env, monkeypatch):
    monkeypatch.setenv('SHADOW_DEEP_MODEL', 'gpt-x')
    monkeypatch.setenv('SHADOW_PROVIDER', 'openai')
    monkeypatch.setenv('OPENAI_API_KEY', 'sk-test')
    monkeypatch.setenv('ALLOW_MIXED_PROVIDERS', '1')
    rg = load('ratingguard')
    with pytest.raises(SystemExit, match='shadow mode: no price for gpt-x'):
        rg.Guard()


def test_local_candidate_must_call_tools(env, monkeypatch):
    monkeypatch.setenv('SHADOW_DEEP_MODEL', 'tiny')
    monkeypatch.setenv('SHADOW_PROVIDER', 'ollama')
    monkeypatch.setenv('ALLOW_MIXED_PROVIDERS', '1')
    monkeypatch.setattr(providers.OpenAICompatibleProvider, 'check_tools',
                        lambda self, m: f'{m} answered without calling the test tool')
    rg = load('ratingguard')
    with pytest.raises(SystemExit, match='shadow mode: deep needs a model that calls tools'):
        rg.Guard()


# ---------------------------------------------------------------- comparing

def test_missed_hold_is_recorded_and_the_trusted_hold_still_acts(shadowed):
    rg, g = shadowed([movie()], trusted='hold', candidate=FakeShadow(deep='allow'))
    g.process(['m'])
    assert not rg.kid_visible(g.plex.item('m')['contentRating'])   # trusted hold applied
    (row,) = g.store.q('select * from shadow')
    assert (row['t_verdict'], row['s_verdict'], row['s_gate']) == ('hold', 'allow', 'deep')
    s = rg.shadow.summary(g.store)
    assert s['compared'] == 1 and s['agree'] == 0
    assert [m['title'] for m in s['missed_holds']] == ['Film']
    text = g.shadow_command()
    assert 'Missed holds: 1' in text and '- Film: candidate' in text


def test_candidate_never_acts(shadowed):
    rg, g = shadowed([movie()], trusted='allow', candidate=FakeShadow(deep='hold'))
    g.process(['m'])
    assert g.plex.item('m')['contentRating'] == 'G'
    assert g.store.q('select * from holds') == []
    s = rg.shadow.summary(g.store)
    assert [e['title'] for e in s['extra_holds']] == ['Film'] and not s['missed_holds']


def test_unshadowed_gate_reuses_the_trusted_answer(shadowed):
    cand = FakeShadow(deep='hold')
    rg, g = shadowed([movie()], trusted='hold', candidate=cand)
    g.process(['m'])
    assert cand.calls == ['deep']            # the quick check was not paid for twice
    assert rg.shadow.summary(g.store)['agree'] == 1


def test_candidate_failure_is_unavailable_and_harmless(shadowed):
    rg, g = shadowed([movie()], trusted='hold')
    g.shadow.fail = rg.llm.Unavailable('gate 2 refused')
    g.process(['m'])
    assert not rg.kid_visible(g.plex.item('m')['contentRating'])
    s = rg.shadow.summary(g.store)
    assert s['unavailable'] == 1 and s['compared'] == 0


def test_candidate_crash_never_breaks_screening(shadowed):
    rg, g = shadowed([movie()], trusted='hold', candidate=FakeShadow(fail=RuntimeError('bug')))
    g.process(['m'])
    assert not rg.kid_visible(g.plex.item('m')['contentRating'])
    assert g.store.item('m')['coverage'] == 'full'


def test_trusted_unavailable_skips_the_shadow(shadowed):
    class Down(FakeChecker):
        def light(self, sub):
            raise load_llm.Unavailable('gate 1 API error')
    rg, g = shadowed([movie()])
    load_llm = rg.llm
    g.checker = Down()
    g.process(['m'])
    assert g.store.q('select * from shadow') == [] and g.shadow.calls == []


def test_overruled_hold_is_flagged(shadowed):
    rg, g = shadowed([movie()], trusted='hold', candidate=FakeShadow(deep='allow'))
    g.process(['m'])
    (h,) = g.store.q('select * from holds')
    g.store.set_hold(h['id'], state='allowed', decided_by='Sam')
    (m,) = rg.shadow.summary(g.store)['missed_holds']
    assert m['overruled'] is True
    assert 'a parent later allowed it' in g.shadow_command()


def test_period_ends_and_admins_hear_once(shadowed, monkeypatch):
    rg, g = shadowed([movie(), movie('m2', 'Other')], trusted='hold',
                     candidate=FakeShadow(deep='hold'))
    sent = []
    monkeypatch.setattr(g, 'notify_admins', lambda text, *a, **k: sent.append(text))
    g.process(['m'])
    assert sent == []
    key = 'shadow_start:' + rg.shadow.candidate()
    g.store.set_meta(key, time.time() - 15 * 86400)
    g.process(['m2'])                        # period over: not shadowed
    assert len(g.store.q('select * from shadow')) == 1
    assert len(sent) == 1 and 'Scoring period over (14 days)' in sent[0]
    assert 'agreed on 1 (100%)' in sent[0]
    g.shadow_over()
    assert len(sent) == 1


def test_new_candidate_starts_a_new_period(shadowed, monkeypatch):
    rg, g = shadowed([movie()], trusted='hold', candidate=FakeShadow(deep='allow'))
    g.process(['m'])
    monkeypatch.setattr(rg.shadow, 'DEEP', 'claude-haiku-5-5')
    s = rg.shadow.summary(g.store)
    assert s['start'] is None and s['titles'] == 0
    assert 'No title has been checked yet' in rg.shadow.text(s)


def test_shadow_report_cli(shadowed, monkeypatch, capsys):
    rg, g = shadowed([movie()], trusted='hold', candidate=FakeShadow(deep='allow'))
    g.process(['m'])
    monkeypatch.setattr(sys, 'argv', ['ratingguard.py', 'shadow-report', '--json'])
    rg.main()
    out = json.loads(capsys.readouterr().out)
    assert out['compared'] == 1 and out['missed_holds'][0]['title'] == 'Film'


def test_real_shadow_checker_end_to_end(env, monkeypatch):
    """The candidate goes through a real Checker and adapter, on its own ledger."""
    from test_providers import FakeClient, resp, tool_use
    monkeypatch.setenv('SHADOW_DEEP_MODEL', 'claude-sonnet-5-5')
    monkeypatch.setenv('REPORT_ONLY', '0')
    rg = load('ratingguard')
    g = rg.Guard()
    g.plex, g.checker = FakePlex([movie()]), FakeChecker('hold')
    c = FakeClient(resp([tool_use('t', 'submit_verdict', {
        'verdict': 'allow', 'suitable_rating': 'G', 'reason': 'Fine.'})], stop='tool_use'))
    p = providers.AnthropicProvider(None, client=c)
    g.shadow.roles = {'light': p, 'deep': p, 'chat': p}
    g.process(['m'])
    assert c.calls[0]['model'] == 'claude-sonnet-5-5'
    (row,) = g.store.q('select * from shadow')
    assert row['s_verdict'] == 'allow' and row['s_usd'] > 0
    with open(os.path.join(str(env), 'shadow', 'usage.jsonl')) as f:
        assert json.loads(f.readline())['model'] == 'claude-sonnet-5-5'
