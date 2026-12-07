"""Offline tests for per-attempt metering (#15): each billed attempt is priced at the rate of
the model that ran it, fallback attempts included, and today's totals survive a restart."""
import json
import os
import sys
from types import SimpleNamespace as NS

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..', 'app'))

import pricing  # noqa: E402
import providers  # noqa: E402
from test_basic import env, load  # noqa: E402,F401  (env is a fixture)


def usage(model, provider='anthropic', **kw):
    return providers.Usage(provider, model, **kw)


def turn(*attempts):
    return providers.Turn(text='', tool_calls=[], finish='end', usage=attempts[-1],
                          attempts=list(attempts), model=attempts[-1].model)


# ---------------------------------------------------------------- rates

def test_rates_per_model():
    p = pricing.Prices(spec='')
    # Opus 5.5: $4 in, $20 out, cache reads $0.20 (0.05x), writes 1.25x
    u = usage('claude-opus-5-5', input_tokens=1_000_000, output_tokens=100_000,
              cache_read_input_tokens=1_000_000, cache_creation_input_tokens=1_000_000)
    assert p.cost(u) == (pytest.approx(4 + 2 + 0.20 + 5), 'rate')
    # Sonnet 4.6 has no explicit cache-read rate: 0.1x input
    u = usage('claude-sonnet-4-6', cache_read_input_tokens=1_000_000)
    assert p.cost(u)[0] == pytest.approx(0.30)
    # searches are priced per call
    assert p.cost(usage('claude-opus-5-5', searches=3))[0] == pytest.approx(0.03)


def test_haiku_long_prompts_cost_more():
    p = pricing.Prices(spec='')
    short = usage('claude-haiku-5-5', input_tokens=100_000, output_tokens=1_000_000)
    long = usage('claude-haiku-5-5', input_tokens=100_001, output_tokens=1_000_000)
    assert p.cost(short)[0] == pytest.approx(0.01 + 0.50)
    assert p.cost(long)[0] == pytest.approx(100_001 * 0.50 / 1e6 + 2.50)


def test_model_prices_setting():
    p = pricing.Prices(spec='my-model=1.25/10, other = 0.5/2/0.05/0.6')
    assert p.known('anthropic', 'my-model') and p.known('anthropic', 'claude-opus-5-5')
    assert p.rates['other'] == pricing.Rate(0.5, 2, 0.05, 0.6)
    u = usage('my-model', input_tokens=1_000_000, output_tokens=1_000_000)
    assert p.cost(u) == (pytest.approx(11.25), 'rate')
    # an override replaces a built-in rate
    assert pricing.Prices(spec='claude-opus-5-5=1/1').rates['claude-opus-5-5'].input == 1


@pytest.mark.parametrize('bad', ['nomodel', 'm=1', 'm=a/b', 'm=1/2/3/4/5', '=1/2', 'm=-1/2'])
def test_bad_model_prices_are_refused(bad):
    with pytest.raises(ValueError, match='MODEL_PRICES'):
        pricing.parse(bad)


def test_unknown_model_counts_at_the_ceiling(caplog):
    p = pricing.Prices(spec='')
    u = usage('claude-future-9', input_tokens=1_000_000)
    usd, how = p.cost(u)
    assert how == 'ceiling' and usd == pytest.approx(p.ceiling().input)
    assert usd >= max(r.input for r in p.rates.values())
    p.cost(u)
    assert caplog.text.count('no price for model claude-future-9') == 1


def test_free_provider():
    p = pricing.Prices(spec='', free={'ollama'})
    assert p.known('ollama', 'llama-whatever')
    assert p.cost(usage('llama-whatever', 'ollama', input_tokens=10**9)) == (0.0, 'free')


# ---------------------------------------------------------------- the ledger

@pytest.fixture
def llm(env):
    load('llm')
    return sys.modules['llm']


def records(env):
    return [json.loads(line) for line in (env / 'usage.jsonl').read_text().splitlines()]


def test_fallback_attempts_each_priced_at_their_own_model(llm, env):
    led = llm.Ledger(str(env))
    t = turn(usage('claude-opus-5-5', input_tokens=535_000),
             usage('claude-sonnet-5-5', input_tokens=412_000, output_tokens=26_400, searches=2))
    usd = led.add('claude-opus-5-5', 'deep', 'Film (2020)', t)
    opus, sonnet = 535_000 * 4 / 1e6, 412_000 * 2 / 1e6 + 26_400 * 10 / 1e6 + 0.02
    assert usd == pytest.approx(opus + sonnet)
    r1, r2 = records(env)
    assert (r1['model'], r1['provider'], r1['subject']) == ('claude-opus-5-5', 'anthropic', 'Film (2020)')
    assert 'requested' not in r1 and r1['usd'] == pytest.approx(opus)
    assert (r2['model'], r2['requested'], r2['searches']) == ('claude-sonnet-5-5', 'claude-opus-5-5', 2)
    assert r2['usd'] == pytest.approx(sonnet) and 'priced' not in r2
    snap = led.snapshot()
    assert snap['checks_spent'] == pytest.approx(usd)
    assert snap['by_model'] == {'claude-opus-5-5': pytest.approx(opus),
                                'claude-sonnet-5-5': pytest.approx(sonnet)}


def test_restart_rebuilds_totals_without_chat_text(llm, env):
    led = llm.Ledger(str(env))
    led.add('claude-haiku-5-5', 'light', 'Film', turn(usage('claude-haiku-5-5', input_tokens=10_000)))
    led.add('claude-sonnet-5-5', 'chat', 'is Emma ready for Coraline?',
            turn(usage('claude-sonnet-5-5', output_tokens=1_000)), request='abcd')
    again = llm.Ledger(str(env))
    assert again.spent == pytest.approx(led.spent)
    assert again.chat_spent == pytest.approx(0.01)
    assert again.by_model == pytest.approx(led.by_model)
    assert 'Emma' not in (env / 'usage.jsonl').read_text()


def test_unpriced_fallback_target_is_marked(llm, env):
    led = llm.Ledger(str(env))
    led.add('claude-opus-5-5', 'deep', 'Film', turn(usage('claude-opus-5-5', input_tokens=100),
                                                    usage('claude-new-model', input_tokens=100)))
    assert [r.get('priced') for r in records(env)] == [None, 'ceiling']


def test_bare_usage_objects_still_work(llm, env):
    led = llm.Ledger(str(env))
    usd = led.add('claude-opus-5-5', 'light', 'Film',
                  NS(input_tokens=1_000_000, server_tool_use=NS(web_search_requests=1)))
    assert usd == pytest.approx(4.01)
    assert records(env)[0]['model'] == 'claude-opus-5-5'


def test_retries_are_all_metered(llm, env):
    """A deep check that pauses and is nudged makes three calls: all three are recorded."""
    from test_providers import FakeClient, resp, text, tool_use
    verdict = {'verdict': 'allow', 'suitable_rating': 'G', 'reason': 'Gentle.'}
    c = FakeClient(resp([text('a')], stop='pause_turn', model='claude-opus-5-5'),
                   resp([text('b')], model='claude-opus-5-5'),
                   resp([tool_use('t', 'submit_verdict', verdict)], stop='tool_use',
                        model='claude-opus-5-5'))
    ch = llm.Checker(None, str(env), provider=providers.AnthropicProvider(None, client=c))
    ch.deep({'title': 'Film'})
    recs = records(env)
    assert len(recs) == 3 and all(r['gate'] == 'deep' for r in recs)
    assert ch.ledger.spent == pytest.approx(3 * (100 * 4 + 20 * 20) / 1e6)


# ---------------------------------------------------------------- startup

def test_unpriced_configured_model_refuses_to_start(env, monkeypatch):
    monkeypatch.setenv('DEEP_MODEL', 'some-new-model')
    rg = load('ratingguard')
    with pytest.raises(SystemExit, match='no price for some-new-model'):
        rg.Guard()
    monkeypatch.setenv('MODEL_PRICES', 'some-new-model=3/15')
    rg = load('ratingguard')
    rg.Guard()


def test_malformed_model_prices_refuses_to_start(env, monkeypatch):
    monkeypatch.setenv('MODEL_PRICES', 'oops')
    rg = load('ratingguard')
    with pytest.raises(SystemExit, match='MODEL_PRICES entry'):
        rg.Guard()
