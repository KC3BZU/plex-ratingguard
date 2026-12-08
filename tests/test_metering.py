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


@pytest.mark.parametrize('bad', ['nomodel', 'm=1', 'm=a/b', 'm=1/2/3/4/5', '=1/2', 'm=-1/2',
                                 '=ceiling', 'm=cheap'])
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


def test_models_marked_ceiling_or_free():
    """MODEL_PRICES can mark a model as knowingly unpriced (counted at the highest known rate,
    with no warning) or free (a server of your own the bot can't tell is local)."""
    p = pricing.Prices(spec='odd-model=ceiling, lan-model=FREE, my-model=1/2')
    assert p.known('openai', 'odd-model') and p.known('openai-compatible', 'lan-model')
    assert p.rate('odd-model') is None and p.rate('my-model') == pricing.Rate(1, 2)
    assert p.ceiling().input == 10.0     # the keywords never become the ceiling
    u = usage('odd-model', 'openai', input_tokens=1_000_000)
    assert p.cost(u) == (pytest.approx(p.ceiling().input), 'ceiling')
    assert p.cost(usage('lan-model', 'openai-compatible', input_tokens=10**9)) == (0.0, 'free')
    # a model marked free on a hosted provider still pays for that provider's searches
    assert p.cost(usage('lan-model', 'openai', searches=2)) == (pytest.approx(0.02), 'free')
    # marking a built-in model overrides its rate
    assert pricing.Prices(spec='claude-opus-5-5=ceiling').rate('claude-opus-5-5') is None


def test_marked_ceiling_logs_no_warning(caplog):
    p = pricing.Prices(spec='odd-model=ceiling')
    p.cost(usage('odd-model', input_tokens=10))
    assert 'no price' not in caplog.text


def test_search_prices_per_provider():
    p = pricing.Prices(spec='gpt-x=1/8')
    assert p.cost(usage('gpt-x', 'openai', searches=3))[0] == pytest.approx(0.03)
    assert p.cost(usage('claude-opus-5-5', 'bedrock', searches=3))[0] == 0.0  # no search there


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


def test_free_and_ceiling_use_is_tallied_per_model(llm, env):
    """/budget shows every model that ran today: free models with their token counts, and
    ceiling-priced ones flagged; the figures survive a restart."""
    prices = pricing.Prices(spec='odd-model=ceiling', free={'ollama'})
    led = llm.Ledger(str(env), prices)
    led.add('qwen3:8b', 'light', 'Film', turn(usage('qwen3:8b', 'ollama', input_tokens=40_000,
                                                    output_tokens=2_000)))
    led.add('qwen3:8b', 'light', 'Show', turn(usage('qwen3:8b', 'ollama', input_tokens=1_000)))
    led.add('odd-model', 'deep', 'Film', turn(usage('odd-model', 'openai', input_tokens=1_000)))
    snap = led.snapshot()
    assert snap['checks_spent'] == pytest.approx(0.01)       # 1,000 tokens at $10/M
    assert snap['by_model'] == {'odd-model': pytest.approx(0.01)}
    m = snap['models']
    assert m['qwen3:8b'] == {'provider': 'ollama', 'attempts': 2, 'tokens': 43_000, 'usd': 0.0,
                             'priced': 'free'}
    assert m['odd-model']['priced'] == 'ceiling'
    again = llm.Ledger(str(env), prices).snapshot()['models']
    assert again.keys() == m.keys()
    for k in m:
        assert {**again[k], 'usd': pytest.approx(m[k]['usd'])} == m[k]


def test_budget_shows_free_and_ceiling_models(env, monkeypatch):
    monkeypatch.setenv('MODEL_PRICES', 'odd-model=ceiling')
    rg = load('ratingguard')
    g = rg.Guard()
    led = g.checker.ledger
    led.prices.free.add('ollama')
    led.add('qwen3:8b', 'light', 'Film', turn(usage('qwen3:8b', 'ollama', input_tokens=41_500)))
    led.add('odd-model', 'deep', 'Film', turn(usage('odd-model', 'openai', input_tokens=1_000)))
    led.add('claude-haiku-4-5', 'light', 'Film',
            turn(usage('claude-haiku-4-5', input_tokens=200_000)))
    text, _ = g.budget_text()
    assert ('By model: claude-haiku-4-5 $0.200 (1 call, 200k tokens), '
            'odd-model $0.010 (1 call, 1k tokens, at the highest known rate), '
            'qwen3:8b free (1 call, 42k tokens)') in text


# ---------------------------------------------------------------- startup

def test_unpriced_configured_model_refuses_to_start(env, monkeypatch):
    monkeypatch.setenv('DEEP_MODEL', 'some-new-model')
    rg = load('ratingguard')
    with pytest.raises(SystemExit, match='no price for some-new-model'):
        rg.Guard()
    monkeypatch.setenv('MODEL_PRICES', 'some-new-model=3/15')
    rg = load('ratingguard')
    rg.Guard()


def test_model_marked_ceiling_may_start(env, monkeypatch):
    monkeypatch.setenv('DEEP_MODEL', 'some-new-model')
    monkeypatch.setenv('MODEL_PRICES', 'some-new-model=ceiling')
    rg = load('ratingguard')
    rg.Guard()


def test_malformed_model_prices_refuses_to_start(env, monkeypatch):
    monkeypatch.setenv('MODEL_PRICES', 'oops')
    rg = load('ratingguard')
    with pytest.raises(SystemExit, match='MODEL_PRICES entry'):
        rg.Guard()
