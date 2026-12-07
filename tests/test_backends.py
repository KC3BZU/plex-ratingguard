"""Offline tests for the OpenAI, OpenAI-compatible (Ollama) and Bedrock backends (#13, #14):
fake clients record each request and play back canned responses. No credentials, no network."""
import json
import os
import sys
from types import SimpleNamespace as NS

import httpx2 as httpx
import openai
import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..', 'app'))

import pricing  # noqa: E402
import providers  # noqa: E402
from test_basic import env, load  # noqa: E402,F401  (env is a fixture)
from test_providers import FakeClient, llm, resp, text, tool_use  # noqa: E402,F401

LIGHT_OK = {'plausible': True, 'expected_rating': 'PG', 'confidence': 0.8, 'reason': 'Mild peril.'}
VERDICT = {'verdict': 'hold', 'suitable_rating': 'PG-13', 'reason': 'Intense battle scenes.'}


def fake_openai(*responses):
    """Stands in for openai.OpenAI: records every create() call (Responses or Chat Completions)
    and answers from a list of responses (or raises them)."""
    queue, calls = list(responses), []

    def create(**kw):
        calls.append(kw)
        r = queue.pop(0)
        if isinstance(r, Exception):
            raise r
        return r
    return NS(responses=NS(create=create), chat=NS(completions=NS(create=create)),
              models=NS(retrieve=lambda model: NS(id=model)), calls=calls)


def oa_resp(output, model='gpt-x', status='completed', incomplete=None, cached=0, inp=100, out=20):
    return NS(output=output, model=model, status=status,
              incomplete_details=NS(reason=incomplete) if incomplete else None,
              usage=NS(input_tokens=inp, output_tokens=out,
                       input_tokens_details=NS(cached_tokens=cached)))


def oa_text(t):
    return {'type': 'message', 'role': 'assistant', 'content': [{'type': 'output_text', 'text': t}]}


def oa_call(id, name, args):
    return {'type': 'function_call', 'call_id': id, 'name': name, 'arguments': json.dumps(args)}


def cc_resp(content=None, calls=(), finish='stop', model='llama-x', inp=100, out=20):
    msg = NS(content=content, refusal=None, tool_calls=[
        NS(id=i, function=NS(name=n, arguments=json.dumps(a))) for i, n, a in calls] or None)
    return NS(choices=[NS(message=msg, finish_reason=finish)], model=model,
              usage=NS(prompt_tokens=inp, completion_tokens=out, prompt_tokens_details=None))


def openai_error(cls, status):
    req = httpx.Request('POST', 'https://api.openai.com/v1/responses')
    return cls('nope', response=httpx.Response(status, request=req), body=None)


def checker(llm, p):
    return llm.Checker(None, llm.data_dir, provider=p)


# ---------------------------------------------------------------- OpenAI (Responses)

def test_openai_light_request_and_usage(llm):
    c = fake_openai(oa_resp([{'type': 'reasoning', 'id': 'r1', 'summary': []},
                             oa_text(json.dumps(LIGHT_OK))], cached=40))
    ch = checker(llm, providers.OpenAIProvider(None, client=c))
    assert ch.light({'title': 'Film'})['expected_rating'] == 'PG'
    kw = c.calls[0]
    assert kw['store'] is False and kw['instructions'] == llm.LIGHT_SYSTEM
    assert kw['text']['format']['type'] == 'json_schema'
    assert kw['text']['format']['schema'] == llm.LIGHT_SCHEMA
    assert kw['reasoning'] == {'effort': 'low'}
    assert kw['include'] == ['reasoning.encrypted_content']
    assert 'tools' not in kw
    u = providers.OpenAIProvider(None, client=c).normalize(oa_resp([], cached=40), 'gpt-x').usage
    assert (u.input_tokens, u.cache_read_input_tokens, u.provider) == (60, 40, 'openai')


def test_openai_deep_search_and_replay(llm):
    first = oa_resp([{'type': 'reasoning', 'id': 'r1', 'summary': [], 'encrypted_content': 'x'},
                     {'type': 'reasoning', 'id': 'r2', 'summary': []},
                     {'type': 'web_search_call', 'id': 'ws1', 'status': 'completed'},
                     oa_text('Let me think.')])
    second = oa_resp([oa_call('c1', 'submit_verdict', VERDICT)])
    c = fake_openai(first, second)
    ch = checker(llm, providers.OpenAIProvider(None, client=c))
    assert ch.deep({'title': 'Film'}) == VERDICT
    kw = c.calls[0]
    assert kw['tools'][0] == {'type': 'web_search', 'filters': {
        'allowed_domains': ['commonsensemedia.org', 'imdb.com']}}
    assert kw['tools'][1]['name'] == 'submit_verdict' and kw['tools'][1]['strict'] is True
    assert kw['max_tool_calls'] == 3
    # the second request replays the first answer's items, minus reasoning it can't resend
    replayed = c.calls[1]['input']
    types = [i.get('type') or i.get('role') for i in replayed]
    assert types == ['user', 'reasoning', 'web_search_call', 'message', 'user']
    assert replayed[1]['encrypted_content'] == 'x'


@pytest.mark.parametrize('r,why', [
    (oa_resp([{'type': 'message', 'content': [{'type': 'refusal', 'refusal': 'no'}]}]), 'refused'),
    (oa_resp([], status='incomplete', incomplete='max_output_tokens'), 'out of tokens'),
    (oa_resp([], status='incomplete', incomplete='content_filter'), 'refused'),
])
def test_openai_refusal_and_cutoff(llm, r, why):
    ch = checker(llm, providers.OpenAIProvider(None, client=fake_openai(r)))
    with pytest.raises(llm.Unavailable, match=why):
        ch.light({'title': 'Film'})


@pytest.mark.parametrize('cls,status,kind', [
    (openai.AuthenticationError, 401, 'auth'), (openai.RateLimitError, 429, 'rate'),
    (openai.InternalServerError, 500, 'unavailable'), (openai.BadRequestError, 400, 'bad_request'),
])
def test_openai_errors_are_normalized(cls, status, kind):
    p = providers.OpenAIProvider(None, client=fake_openai(openai_error(cls, status)))
    with pytest.raises(providers.ProviderError) as e:
        p.turn(model='m', system='s', messages=[{'role': 'user', 'text': 'hi'}], max_tokens=10)
    assert e.value.kind == kind and e.value.status_code == status


def test_openai_rejected_key_names_the_setting(llm):
    p = providers.OpenAIProvider(None, client=fake_openai(
        openai_error(openai.AuthenticationError, 401)))
    ch = checker(llm, p)
    with pytest.raises(llm.Unavailable):
        ch.light({'title': 'Film'})
    assert 'OPENAI_API_KEY' in ch.auth_error


def test_openai_tool_results_round_trip():
    msgs = [{'role': 'user', 'text': 'q'},
            {'role': 'assistant', 'text': '', 'replay': None,
             'tool_calls': [providers.ToolCall('c1', 'lookup', {'q': 1})]},
            {'role': 'tool_results', 'results': [providers.ToolResult('c1', 'gone', is_error=True)]}]
    out = providers.OpenAIProvider._input(msgs)
    assert out[1] == {'type': 'function_call', 'call_id': 'c1', 'name': 'lookup',
                      'arguments': '{"q": 1}'}
    assert out[2] == {'type': 'function_call_output', 'call_id': 'c1', 'output': 'Error: gone'}


# ---------------------------------------------------------------- OpenAI-compatible / Ollama

def ollama(*responses):
    c = fake_openai(*responses)
    return providers.OpenAICompatibleProvider(None, providers.OLLAMA_URL, name='ollama',
                                              client=c), c


def test_compatible_light_request(llm):
    p, c = ollama(cc_resp(json.dumps(LIGHT_OK)))
    ch = checker(llm, p)
    assert ch.light({'title': 'Film'})['plausible'] is True
    kw = c.calls[0]
    assert kw['messages'][0] == {'role': 'system', 'content': llm.LIGHT_SYSTEM}
    assert kw['response_format']['json_schema']['schema'] == llm.LIGHT_SCHEMA
    assert 'reasoning' not in kw and 'tools' not in kw
    assert ch.ledger.spent == 0   # a model on the home network costs nothing


def test_compatible_deep_without_search(llm, monkeypatch):
    monkeypatch.setattr(llm, 'DEEP_SEARCH', False)
    # some servers say "stop" alongside tool calls
    p, c = ollama(cc_resp('thinking', finish='stop'),
                  cc_resp(calls=[('call_1', 'submit_verdict', VERDICT)], finish='stop'))
    assert checker(llm, p).deep({'title': 'Film'}) == VERDICT
    kw = c.calls[0]
    assert kw['tools'][0]['function']['name'] == 'submit_verdict'
    assert kw['tools'][0]['function']['strict'] is True
    assert [m['role'] for m in c.calls[1]['messages']] == ['system', 'user', 'assistant', 'user']


def test_compatible_tool_messages():
    msgs = [{'role': 'user', 'text': 'q'},
            {'role': 'assistant', 'text': 'checking',
             'tool_calls': [providers.ToolCall('c1', 'lookup', {'q': 1})]},
            {'role': 'tool_results', 'results': [providers.ToolResult('c1', 'ok')]}]
    out = providers.OpenAICompatibleProvider._messages('sys', msgs)
    assert out[2]['tool_calls'][0] == {'id': 'c1', 'type': 'function', 'function': {
        'name': 'lookup', 'arguments': '{"q": 1}'}}
    assert out[3] == {'role': 'tool', 'tool_call_id': 'c1', 'content': 'ok'}


def test_compatible_finish_mapping():
    p, _ = ollama()
    assert p.normalize(cc_resp('x', finish='length'), 'm').finish == 'max_tokens'
    assert p.normalize(cc_resp('x', finish='content_filter'), 'm').finish == 'refusal'
    assert p.normalize(cc_resp('x', finish='tool_calls'), 'm').finish == 'end'
    with pytest.raises(providers.ProviderError):
        p.normalize(NS(choices=[], model='m', usage=None), 'm')


def test_compatible_refuses_search():
    p, _ = ollama()
    with pytest.raises(ValueError):
        p.turn(model='m', system='s', messages=[], max_tokens=1,
               search=providers.Search(['imdb.com']))


def test_check_tools():
    p, _ = ollama(cc_resp(calls=[('c', 'ping', {})]))
    assert p.check_tools('qwen') is None
    p, _ = ollama(cc_resp('I cannot call tools.'))
    assert 'without calling' in p.check_tools('tiny')
    p, _ = ollama(openai_error(openai.BadRequestError, 400))
    assert 'refused a request with tools' in p.check_tools('tiny')
    p, _ = ollama(openai_error(openai.InternalServerError, 500))
    with pytest.raises(providers.ProviderError):
        p.check_tools('tiny')


@pytest.mark.parametrize('url,local', [
    ('http://ollama:11434/v1', True), ('http://localhost:8000/v1', True),
    ('http://192.168.1.10:11434/v1', True), ('http://gpu.lan:8000/v1', True),
    ('https://openrouter.ai/api/v1', False), ('https://8.8.8.8/v1', False), ('', False),
])
def test_is_local(url, local):
    assert providers.is_local(url) is local


def test_free_providers():
    assert providers.free(ollama()[0])
    assert providers.free(providers.OpenAICompatibleProvider(None, 'http://vllm:8000/v1',
                                                             client=fake_openai()))
    assert not providers.free(providers.OpenAICompatibleProvider(
        None, 'https://openrouter.ai/api/v1', client=fake_openai()))
    assert not providers.free(providers.OpenAIProvider(None, client=fake_openai()))


# ---------------------------------------------------------------- Bedrock

def test_bedrock_request(llm, monkeypatch):
    monkeypatch.setattr(llm, 'DEEP_SEARCH', False)
    c = FakeClient(resp([tool_use('t1', 'submit_verdict', VERDICT)], stop='tool_use',
                        model='anthropic.claude-opus-5-5'))
    p = providers.BedrockProvider('us-east-1', client=c)
    ch = checker(llm, p)
    assert ch.deep({'title': 'Film'}) == VERDICT
    kw = c.calls[0]
    assert kw['model'] == 'anthropic.claude-opus-5-5'
    assert 'fallbacks' not in kw and not any(t.get('type', '').startswith('web_search')
                                             for t in kw['tools'])
    # priced at the Claude API rate for the same model
    assert ch.ledger.spent == pytest.approx((100 * 4 + 20 * 20) / 1e6)
    with pytest.raises(ValueError):
        p.turn(model='claude-opus-5-5', system='s', messages=[], max_tokens=1,
               search=providers.Search(['imdb.com']))


def test_bedrock_model_ids():
    assert providers.BedrockProvider.model_id('claude-haiku-5-5') == 'anthropic.claude-haiku-5-5'
    assert providers.BedrockProvider.model_id('anthropic.claude-x') == 'anthropic.claude-x'
    prices = pricing.Prices(spec='')
    assert prices.rate('anthropic.claude-opus-5-5') == prices.rate('claude-opus-5-5')
    assert prices.rate('global.anthropic.claude-opus-5-5') == prices.rate('claude-opus-5-5')


# ---------------------------------------------------------------- choosing providers

def secrets(**kv):
    return lambda n: kv.get(n)


def test_make(monkeypatch):
    for k in ('AWS_REGION', 'AWS_DEFAULT_REGION', 'LLM_BASE_URL', 'OPENAI_BASE_URL'):
        monkeypatch.delenv(k, raising=False)
    assert providers.make('anthropic', secrets(ANTHROPIC_API_KEY='k')).name == 'anthropic'
    with pytest.raises(ValueError, match='ANTHROPIC_API_KEY'):
        providers.make('anthropic', secrets())
    with pytest.raises(ValueError, match='OPENAI_API_KEY'):
        providers.make('openai', secrets())
    assert providers.make('openai', secrets(LLM_API_KEY='k')).name == 'openai'
    with pytest.raises(ValueError, match='AWS_REGION'):
        providers.make('bedrock', secrets())
    with pytest.raises(ValueError, match='LLM_BASE_URL'):
        providers.make('openai-compatible', secrets())
    o = providers.make('ollama', secrets())
    assert (o.name, o.base_url) == ('ollama', providers.OLLAMA_URL)
    monkeypatch.setenv('AWS_REGION', 'us-west-2')
    assert providers.make('bedrock', secrets(AWS_BEARER_TOKEN_BEDROCK='t')).name == 'bedrock'
    with pytest.raises(ValueError, match='unknown'):
        providers.make('gemini', secrets())


def test_mixed_providers_need_opt_in(llm, monkeypatch):
    roles = {'light': 'ollama', 'deep': 'anthropic', 'chat': 'anthropic'}
    with pytest.raises(ValueError, match='ALLOW_MIXED_PROVIDERS'):
        llm.build_providers(secrets(ANTHROPIC_API_KEY='k'), roles)
    monkeypatch.setattr(llm, 'ALLOW_MIXED', True)
    out = llm.build_providers(secrets(ANTHROPIC_API_KEY='k'), roles)
    assert out['light'].name == 'ollama' and out['deep'] is out['chat']


def test_deep_search_needs_a_provider_that_limits_domains(llm, monkeypatch):
    roles = dict.fromkeys(('light', 'deep', 'chat'), 'ollama')
    with pytest.raises(ValueError, match='DEEP_SEARCH=off'):
        llm.build_providers(secrets(), roles)
    monkeypatch.setattr(llm, 'DEEP_SEARCH', False)
    assert llm.build_providers(secrets(), roles)['deep'].name == 'ollama'


def test_claude_defaults_on_another_provider(llm):
    roles = {'light': ollama()[0], 'deep': providers.BedrockProvider('us-east-1',
                                                                     client=FakeClient())}
    problems = llm.check_models(roles, {'light': ('LIGHT_MODEL', 'claude-haiku-5-5'),
                                        'deep': ('DEEP_MODEL', 'claude-opus-5-5')})
    assert problems == ['LIGHT_MODEL is claude-haiku-5-5, a Claude model, but the light '
                        'provider is ollama: set LIGHT_MODEL to one of its models']


# ---------------------------------------------------------------- startup

def test_ollama_startup(env, monkeypatch):
    monkeypatch.delenv('ANTHROPIC_API_KEY')
    monkeypatch.setenv('LLM_PROVIDER', 'ollama')
    rg = load('ratingguard')
    with pytest.raises(SystemExit, match='DEEP_SEARCH=off'):
        rg.Guard()
    monkeypatch.setenv('DEEP_SEARCH', 'off')
    rg = load('ratingguard')
    with pytest.raises(SystemExit, match='LIGHT_MODEL is claude-haiku-5-5'):
        rg.Guard()
    for k in ('LIGHT_MODEL', 'DEEP_MODEL', 'CHAT_MODEL'):
        monkeypatch.setenv(k, 'qwen3:14b')
    monkeypatch.setattr(providers.OpenAICompatibleProvider, 'check_tools',
                        lambda self, model: 'qwen3:14b answered without calling the test tool')
    rg = load('ratingguard')
    with pytest.raises(SystemExit, match='needs a model that calls tools'):
        rg.Guard()
    # a local model needs no price; a server that can't be reached doesn't stop startup
    def down(self, model):
        raise providers.ProviderError('unavailable', 'connection refused')
    monkeypatch.setattr(providers.OpenAICompatibleProvider, 'check_tools', down)
    rg = load('ratingguard')
    g = rg.Guard()
    assert g.checker.roles['deep'].name == 'ollama'
    assert g.checker.ledger.prices.free == {'ollama'}


def test_openai_startup_needs_prices(env, monkeypatch):
    monkeypatch.setenv('LLM_PROVIDER', 'openai')
    monkeypatch.setenv('OPENAI_API_KEY', 'sk-test')
    for k in ('LIGHT_MODEL', 'DEEP_MODEL', 'CHAT_MODEL'):
        monkeypatch.setenv(k, 'gpt-x')
    rg = load('ratingguard')
    with pytest.raises(SystemExit, match='no price for gpt-x'):
        rg.Guard()
    monkeypatch.setenv('MODEL_PRICES', 'gpt-x=1.25/10')
    rg = load('ratingguard')
    assert rg.Guard().checker.roles['light'].name == 'openai'


def test_policy_unchanged_for_anthropic(env, monkeypatch):
    before = load('ratingguard').POLICY
    monkeypatch.setenv('LLM_PROVIDER', 'anthropic')
    assert load('ratingguard').POLICY == before
    monkeypatch.setenv('DEEP_SEARCH', 'off')
    assert load('ratingguard').POLICY != before
