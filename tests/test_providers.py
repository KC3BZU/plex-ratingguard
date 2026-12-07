"""Offline contract tests for the provider layer (#13, #14): a fake Anthropic client records
each request and plays back canned responses. No credentials, no network."""
import importlib
import json
import os
import sys
from types import SimpleNamespace as NS

import anthropic
import httpx2 as httpx
import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..', 'app'))

import providers  # noqa: E402


def text(t):
    return NS(type='text', text=t)


def tool_use(id, name, args):
    return NS(type='tool_use', id=id, name=name, input=args)


def resp(content, stop='end_turn', model=None, **usage):
    u = {'input_tokens': 100, 'output_tokens': 20, **usage}
    return NS(content=content, stop_reason=stop, model=model, usage=NS(**u))


class FakeClient:
    """Records every create() call; answers from a list of responses (or raises them)."""
    def __init__(self, *responses):
        self.responses, self.calls = list(responses), []
        self.messages = NS(create=lambda **kw: self._create(False, kw))
        self.beta = NS(messages=NS(create=lambda **kw: self._create(True, kw)))
        self.models = NS(retrieve=self._retrieve)
        self.probe_error = None

    def _create(self, beta, kw):
        self.calls.append({'beta': beta, **kw})
        r = self.responses.pop(0)
        if isinstance(r, Exception):
            raise r
        return r

    def _retrieve(self, model):
        if self.probe_error:
            raise self.probe_error
        return NS(id=model)


def api_error(cls, status):
    req = httpx.Request('POST', 'https://api.anthropic.com/v1/messages')
    return cls('nope', response=httpx.Response(status, request=req), body=None)


@pytest.fixture
def llm(tmp_path, monkeypatch):
    monkeypatch.setenv('SEARCH_DOMAINS', 'commonsensemedia.org,imdb.com')
    for m in ('llm', 'chat'):
        sys.modules.pop(m, None)
    mod = importlib.import_module('llm')
    mod.data_dir = str(tmp_path)
    return mod


def checker(llm, client):
    return llm.Checker(None, llm.data_dir, provider=providers.AnthropicProvider(None, client=client))


# ---------------------------------------------------------------- gate 1

LIGHT_OK = {'plausible': False, 'expected_rating': 'PG-13', 'confidence': 0.9,
            'reason': 'Battle violence.'}


def test_light_request_and_answer(llm):
    c = FakeClient(resp([text(json.dumps(LIGHT_OK))]))
    v = checker(llm, c).light({'title': 'Film'})
    assert v == LIGHT_OK
    call = c.calls[0]
    assert not call['beta'] and 'betas' not in call and 'tools' not in call
    assert call['output_config'] == {'effort': 'low', 'format': {
        'type': 'json_schema', 'schema': llm.LIGHT_SCHEMA}}
    assert call['messages'] == [{'role': 'user', 'content': [
        {'type': 'text', 'text': '{"title": "Film"}'}]}]


@pytest.mark.parametrize('bad', [
    {**LIGHT_OK, 'plausible': 'no'},
    {**LIGHT_OK, 'confidence': 1.5},
    {**LIGHT_OK, 'confidence': True},
    {**LIGHT_OK, 'expected_rating': ''},
    {**LIGHT_OK, 'expected_rating': 7},
    {k: v for k, v in LIGHT_OK.items() if k != 'reason'},
    ['not', 'an', 'object'],
])
def test_light_malformed_is_unavailable(llm, bad):
    c = FakeClient(resp([text(json.dumps(bad))]))
    with pytest.raises(llm.Unavailable):
        checker(llm, c).light({'title': 'Film'})


def test_light_long_reason_is_bounded(llm):
    c = FakeClient(resp([text(json.dumps({**LIGHT_OK, 'reason': 'x ' * 2000}))]))
    v = checker(llm, c).light({'title': 'Film'})
    assert len(v['reason']) <= llm.MAX_REASON


@pytest.mark.parametrize('stop,why', [('refusal', 'refused'), ('max_tokens', 'out of tokens')])
def test_light_refusal_and_cutoff(llm, stop, why):
    c = FakeClient(resp([], stop=stop))
    with pytest.raises(llm.Unavailable, match=why):
        checker(llm, c).light({'title': 'Film'})


def test_light_no_json(llm):
    c = FakeClient(resp([text('I think it is fine.')]))
    with pytest.raises(llm.Unavailable, match='no JSON'):
        checker(llm, c).light({'title': 'Film'})


# ---------------------------------------------------------------- gate 2

VERDICT = {'verdict': 'hold', 'suitable_rating': 'PG-13', 'reason': 'Intense battle scenes.'}


def test_deep_request_search_fallback_and_verdict(llm):
    c = FakeClient(resp([text('Checking.'), tool_use('t1', 'submit_verdict', VERDICT)],
                        stop='tool_use'))
    v = checker(llm, c).deep({'title': 'Film'})
    assert v == VERDICT
    call = c.calls[0]
    assert call['beta'] and call['betas'] == [providers.FALLBACK_BETA]
    assert call['fallbacks'] == 'default'
    assert call['output_config'] == {'effort': llm.DEEP_EFFORT}
    search, verdict = call['tools']
    assert search == {'type': providers.WEB_SEARCH_TOOL, 'name': 'web_search', 'max_uses': 3,
                      'allowed_domains': ['commonsensemedia.org', 'imdb.com']}
    assert verdict['name'] == 'submit_verdict' and verdict['strict'] is True
    assert verdict['input_schema']['properties']['verdict']['enum'] == ['allow', 'hold']


def test_deep_pause_replays_content_then_nudges(llm):
    paused = [text('Searching.'), NS(type='server_tool_use', id='s1', name='web_search', input={})]
    c = FakeClient(resp(paused, stop='pause_turn'),
                   resp([text('Hmm.')]),
                   resp([tool_use('t1', 'submit_verdict', {**VERDICT, 'verdict': 'allow'})],
                        stop='tool_use'))
    v = checker(llm, c).deep({'title': 'Film'})
    assert v['verdict'] == 'allow'
    second, third = c.calls[1]['messages'], c.calls[2]['messages']
    assert second[1] == {'role': 'assistant', 'content': paused}   # sent back unchanged
    assert len(second) == 2                                        # no nudge after a pause
    assert third[-1] == {'role': 'user', 'content': [
        {'type': 'text', 'text': 'Please finish by calling submit_verdict now.'}]}


@pytest.mark.parametrize('bad', [
    {**VERDICT, 'verdict': 'maybe'},
    {**VERDICT, 'suitable_rating': None},
    {**VERDICT, 'reason': ''},
    'hold',
])
def test_deep_malformed_verdict_is_unavailable(llm, bad):
    c = FakeClient(resp([tool_use('t1', 'submit_verdict', bad)], stop='tool_use'))
    with pytest.raises(llm.Unavailable):
        checker(llm, c).deep({'title': 'Film'})


def test_deep_without_search_domains(llm, monkeypatch):
    monkeypatch.setattr(llm, 'SEARCH_DOMAINS', [])
    c = FakeClient(resp([tool_use('t1', 'submit_verdict', VERDICT)], stop='tool_use'))
    checker(llm, c).deep({'title': 'Film'})
    assert [t['name'] for t in c.calls[0]['tools']] == ['submit_verdict']


def test_deep_refusal_and_no_verdict(llm):
    with pytest.raises(llm.Unavailable, match='refused'):
        checker(llm, FakeClient(resp([], stop='refusal'))).deep({'title': 'Film'})
    c = FakeClient(*[resp([text('Not sure.')]) for _ in range(6)])
    with pytest.raises(llm.Unavailable, match='no verdict'):
        checker(llm, c).deep({'title': 'Film'})


def test_haiku_deep_model_gets_no_fallback(llm, monkeypatch):
    monkeypatch.setattr(llm, 'DEEP_MODEL', 'claude-haiku-5-5')
    c = FakeClient(resp([tool_use('t1', 'submit_verdict', VERDICT)], stop='tool_use'))
    checker(llm, c).deep({'title': 'Film'})
    assert not c.calls[0]['beta'] and 'fallbacks' not in c.calls[0]


# ---------------------------------------------------------------- errors

@pytest.mark.parametrize('cls,status,kind', [
    (anthropic.AuthenticationError, 401, 'auth'),
    (anthropic.PermissionDeniedError, 403, 'auth'),
    (anthropic.RateLimitError, 429, 'rate'),
    (anthropic.BadRequestError, 400, 'bad_request'),
    (anthropic.InternalServerError, 500, 'unavailable'),
])
def test_errors_are_normalized(cls, status, kind):
    p = providers.AnthropicProvider(None, client=FakeClient(api_error(cls, status)))
    with pytest.raises(providers.ProviderError) as e:
        p.turn(model='m', system='s', messages=[{'role': 'user', 'text': 'hi'}], max_tokens=10)
    assert e.value.kind == kind and e.value.type_name == cls.__name__
    assert e.value.status_code == status


def test_connection_error_is_unavailable():
    err = anthropic.APIConnectionError(request=httpx.Request('POST', 'https://x'))
    p = providers.AnthropicProvider(None, client=FakeClient(err))
    with pytest.raises(providers.ProviderError) as e:
        p.turn(model='m', system='s', messages=[{'role': 'user', 'text': 'hi'}], max_tokens=10)
    assert e.value.kind == 'unavailable'


def test_rejected_key_reported_and_cleared(llm):
    c = FakeClient(api_error(anthropic.AuthenticationError, 401), resp([text(json.dumps(LIGHT_OK))]))
    ch = checker(llm, c)
    with pytest.raises(llm.Unavailable, match='AuthenticationError'):
        ch.light({'title': 'Film'})
    assert '401' in ch.auth_error
    ch.light({'title': 'Film'})
    assert ch.auth_error is None


def test_probe(llm):
    c = FakeClient()
    ch = checker(llm, c)
    c.probe_error = api_error(anthropic.InternalServerError, 500)
    ch.probe()
    assert ch.auth_error is None            # an outage is not the key's fault
    c.probe_error = api_error(anthropic.AuthenticationError, 401)
    ch.probe()
    assert ch.auth_error
    c.probe_error = None
    ch.probe()
    assert ch.auth_error is None


# ---------------------------------------------------------------- turns and usage

def test_usage_attempts_after_fallback():
    r = resp([text('ok')], model='claude-sonnet-5-5', input_tokens=412, output_tokens=264,
             iterations=[NS(type='message', model='claude-opus-5-5', input_tokens=535,
                            output_tokens=0),
                         NS(type='fallback_message', model='claude-sonnet-5-5',
                            input_tokens=412, output_tokens=264)],
             server_tool_use=NS(web_search_requests=2))
    t = providers.AnthropicProvider(None, client=FakeClient()).normalize(r, 'claude-opus-5-5')
    assert t.model == 'claude-sonnet-5-5' and t.usage.model == 'claude-sonnet-5-5'
    assert t.usage.searches == 2 and t.usage.input_tokens == 412
    assert [(a.model, a.input_tokens) for a in t.attempts] == [
        ('claude-opus-5-5', 535), ('claude-sonnet-5-5', 412)]


def test_single_attempt_without_iterations():
    t = providers.AnthropicProvider(None, client=FakeClient()).normalize(
        resp([text('ok')]), 'claude-haiku-5-5')
    assert t.model == 'claude-haiku-5-5' and t.attempts == [t.usage] and t.finish == 'end'


def test_neutral_messages_to_anthropic():
    calls = [providers.ToolCall('a', 'get_title', {'id': '1'}),
             providers.ToolCall('b', 'search_library', {})]
    msgs = [{'role': 'user', 'text': 'hi'},
            {'role': 'assistant', 'text': 'Looking.', 'tool_calls': calls, 'replay': None},
            {'role': 'tool_results', 'results': [providers.ToolResult('a', '{}'),
                                                 providers.ToolResult('b', 'bad', True)]}]
    out = providers.AnthropicProvider._messages(msgs)
    assert out[1] == {'role': 'assistant', 'content': [
        {'type': 'text', 'text': 'Looking.'},
        {'type': 'tool_use', 'id': 'a', 'name': 'get_title', 'input': {'id': '1'}},
        {'type': 'tool_use', 'id': 'b', 'name': 'search_library', 'input': {}}]}
    assert out[2]['content'] == [
        {'type': 'tool_result', 'tool_use_id': 'a', 'content': '{}'},
        {'type': 'tool_result', 'tool_use_id': 'b', 'content': 'bad', 'is_error': True}]


def test_tool_use_stop_without_calls_ends():
    t = providers.AnthropicProvider(None, client=FakeClient()).normalize(
        resp([text('done')], stop='tool_use'), 'm')
    assert t.finish == 'end'


# ---------------------------------------------------------------- chat

class FakeGuard:
    def __init__(self, llm, client):
        self.checker = checker(llm, client)
        self.kid_ratings = {'G', 'TV-Y'}
        self.sent = []
        self.tg = NS(send=lambda chat_id, t, b=None: self.sent.append(t) or {'message_id': 1},
                     call=lambda *a, **k: {})
        self.plex = NS(sections=lambda: [('1', 'movie')],
                       all_items=lambda sec, n: [{'ratingKey': '7', 'type': 'movie',
                                                  'title': 'Bluey', 'contentRating': 'G'}])


def test_chat_multi_tool_turn_matches_results_by_id(llm):
    sys.modules.pop('chat', None)
    chat = importlib.import_module('chat')
    c = FakeClient(
        resp([text('Let me look.'),
              tool_use('a', 'search_library', {'ratings': ['G']}),
              tool_use('b', 'search_library', 'not an object'),
              tool_use('c', 'delete_everything', {})], stop='tool_use'),
        resp([text('Bluey is rated G.')]))
    g = FakeGuard(llm, c)
    chat.Chat(g).handle(1, 'Sam', 'what is rated G?')
    assert g.sent == ['Bluey is rated G.']
    results = c.calls[1]['messages'][-1]['content']
    assert [r['tool_use_id'] for r in results] == ['a', 'b', 'c']
    assert json.loads(results[0]['content'])['results'][0]['title'] == 'Bluey'
    assert 'is_error' not in results[0]
    assert results[1]['is_error'] and 'JSON object' in results[1]['content']
    assert results[2]['is_error'] and 'unknown tool' in results[2]['content']
    # the assistant turn went back exactly as received
    assert c.calls[1]['messages'][1]['content'][0].text == 'Let me look.'


def test_chat_provider_error_ends_turn(llm):
    sys.modules.pop('chat', None)
    chat = importlib.import_module('chat')
    g = FakeGuard(llm, FakeClient(api_error(anthropic.InternalServerError, 529)))
    chat.Chat(g).handle(1, 'Sam', 'hello')
    assert len(g.sent) == 1 and 'InternalServerError' in g.sent[0]


def test_non_sdk_errors_are_not_disguised():
    p = providers.AnthropicProvider(None, client=FakeClient(RuntimeError('a bug')))
    with pytest.raises(RuntimeError):
        p.turn(model='m', system='s', messages=[{'role': 'user', 'text': 'hi'}], max_tokens=10)
