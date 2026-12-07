"""The evaluation catalog (#16): every backend runs the same cases offline from recorded answers,
injected faults end as unavailable, and the report counts missed and unnecessary holds."""
import copy
import json
import os
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..', 'app'))

import providers  # noqa: E402
from test_basic import env, load  # noqa: E402,F401  (env is a fixture)


@pytest.fixture
def ev(env):
    rg = load('ratingguard')
    sys.modules.pop('evaluate', None)
    import evaluate
    return evaluate, rg


def test_catalog_is_well_formed(ev):
    evaluate, _ = ev
    cases = evaluate.load(evaluate.CATALOG)['cases']
    answers = evaluate.load(evaluate.FIXTURES)['answers']
    ids = [c['id'] for c in cases]
    assert len(ids) == len(set(ids)) >= 20
    assert {c['category'] for c in cases} == {'misrated', 'correct', 'ambiguous', 'mixed-episodes'}
    assert {c['expect'] for c in cases} == {'hold', 'allow', 'either'}
    assert set(ids) == set(answers)
    for c in cases:
        assert c['type'] in ('movie', 'show', 'episode')
        assert c['subject']['plex_rating'] in ('G', 'TV-G', 'TV-Y')   # all kid-visible
        assert (c['subject']['kind'] == 'episodes') == (c['type'] == 'episode')
    assert {a.get('fault') for a in answers.values()} - {None} == set(evaluate.FAULT_GATE)


def test_offline_every_backend(ev):
    evaluate, rg = ev
    cases = evaluate.load(evaluate.CATALOG)['cases']
    answers = evaluate.load(evaluate.FIXTURES)['answers']
    faults = sorted(k for k, a in answers.items() if a.get('fault'))
    reports = evaluate.offline(rg, cases, answers, providers.NAMES, str(os.environ['DATA_DIR']))
    assert [r['backend'] for r in reports] == list(providers.NAMES)
    for r in reports:
        assert r['missed_holds'] == [] and r['unnecessary_holds'] == []
        assert sorted(r['unavailable']) == faults            # faults are never a verdict
        assert r['correct'] == r['scored'] == 13
        searchable = r['backend'] in ('anthropic', 'openai')
        assert (r['search_requests'] > 0) is searchable
        assert (r['note'] is None) is searchable
        if not searchable:
            assert 'DEEP_SEARCH=off' in r['note']


def test_same_decision_as_the_guard(ev):
    evaluate, rg = ev
    cases = {c['id']: c for c in evaluate.load(evaluate.CATALOG)['cases']}
    answers = evaluate.load(evaluate.FIXTURES)['answers']
    r = {x['id']: x for x in evaluate.offline(rg, list(cases.values()), answers, ['anthropic'],
                                              os.environ['DATA_DIR'])[0]['results']}
    # caught by the quick check at the model's rating
    assert (r['dark-knight-g']['gate'], r['dark-knight-g']['target']) == ('light', 'PG-13')
    # caught by the deep check; its rating is the target
    assert (r['family-guy-s3-tvg']['gate'], r['family-guy-s3-tvg']['target']) == ('deep', 'TV-14')
    assert r['toy-story-g']['outcome'] == 'allow'


def test_missed_and_unnecessary_holds_are_reported(ev, capsys, tmp_path):
    evaluate, rg = ev
    answers = copy.deepcopy(evaluate.load(evaluate.FIXTURES))
    a = answers['answers']
    a['family-guy-s3-tvg']['deep'] = {'verdict': 'allow', 'suitable_rating': 'TV-G',
                                      'reason': 'Looks fine.'}
    a['bluey-s2-tvy']['deep'] = {'verdict': 'hold', 'suitable_rating': 'TV-PG',
                                 'reason': 'Too much.'}
    f = tmp_path / 'fx.json'
    f.write_text(json.dumps(answers))
    code = evaluate.main(['--backends', 'ollama', '--fixtures', str(f)], rg)
    out = capsys.readouterr().out
    assert code == 1
    assert 'missed holds: family-guy-s3-tvg' in out
    assert 'unnecessary holds: bluey-s2-tvy' in out
    assert 'Report-only: nothing is written to Plex.' in out


def test_json_report(ev, capsys):
    evaluate, rg = ev
    assert evaluate.main(['--backends', 'openai', '--json'], rg) == 0
    (r,) = json.loads(capsys.readouterr().out)
    assert r['backend'] == 'openai' and r['mode'] == 'offline'
    assert r['search'].startswith('on: commonsensemedia.org, imdb.com')
    injected = {x['id']: x.get('injected') for x in r['results'] if x['outcome'] == 'unavailable'}
    assert injected == {'alien-g': 'error', 'rick-morty-tvg': 'malformed',
                        'totoro-g': 'cutoff', 'simpsons-s5-tvg': 'refusal'}


def test_unknown_backend_is_refused(ev):
    evaluate, rg = ev
    with pytest.raises(SystemExit):
        evaluate.main(['--backends', 'gemini'], rg)


def test_live_uses_the_configured_backend_and_meters(ev, monkeypatch, capsys):
    evaluate, rg = ev
    cases = evaluate.load(evaluate.CATALOG)['cases']
    answers = evaluate.load(evaluate.FIXTURES)['answers']
    client = evaluate.FixtureClient('anthropic', cases, answers)
    p = providers.AnthropicProvider(None, client=client)
    monkeypatch.setattr(rg, 'startup_roles', lambda: {'light': p, 'deep': p, 'chat': p})
    assert evaluate.main(['--live'], rg) == 0
    out = capsys.readouterr().out
    assert 'anthropic (live)' in out and 'models: light claude-haiku-5-5, deep claude-opus-5-5' in out
    assert 'spend: about $' in out and 'injected' not in out
    # the scratch ledger was used, not the bot's
    assert not os.path.exists(os.path.join(os.environ['DATA_DIR'], 'usage.jsonl'))


def test_live_budget_stops_the_run(ev, monkeypatch, capsys):
    evaluate, rg = ev
    cases = evaluate.load(evaluate.CATALOG)['cases']
    client = evaluate.FixtureClient('anthropic', cases, evaluate.load(evaluate.FIXTURES)['answers'])
    p = providers.AnthropicProvider(None, client=client)
    monkeypatch.setattr(rg, 'startup_roles', lambda: {'light': p, 'deep': p, 'chat': p})
    monkeypatch.setattr(rg.llm, 'DAILY_BUDGET', 0.0)
    evaluate.main(['--live', '--budget', '0', '--json'], rg)
    (r,) = json.loads(capsys.readouterr().out)
    assert len(r['unavailable']) == len(cases) and r['usd'] == 0
