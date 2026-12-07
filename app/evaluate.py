"""Evaluation catalog runner (#16): how a screening backend decides a fixed set of titles.

    ratingguard.py evaluate                 every backend, offline, from recorded answers
    ratingguard.py evaluate --live          the configured backend, for real (costs money)

Each case in eval/catalog.json is what Guard.subject() sends the models, with the outcome a
parent would want: hold, allow, or either (a judgement call, reported but not scored). Cases run
through the same decision as the guard (ratingguard.screen), so the gates, thresholds and hold
targets are the real ones. Nothing here talks to Plex: an evaluation is report-only by
construction, and live spend is counted in a scratch ledger, not the bot's.

Offline, recorded answers (eval/fixtures.json) are played back through each provider's real
adapter by a fake SDK client, so request shapes, search settings and response parsing are
exercised for every backend. A few cases inject faults (an API error, a malformed verdict, a
cut-off answer, a refusal) that must come out as unavailable, never as a verdict.

The report lists missed holds (expected hold, allowed), unnecessary holds (expected allow,
held), unavailable verdicts, and the search configuration each backend ran with. The exit
status is 1 when there is a missed hold.
"""
import argparse
import contextlib
import json
import logging
import os
import sys
import tempfile
from types import SimpleNamespace as NS

import llm
import pricing
import providers

HERE = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'eval')
CATALOG = os.path.join(HERE, 'catalog.json')
FIXTURES = os.path.join(HERE, 'fixtures.json')
FAULT_GATE = {'error': 'deep', 'malformed': 'deep', 'refusal': 'deep', 'cutoff': 'light'}


def load(path):
    with open(path) as f:
        return json.load(f)


def item(case):
    """The title as Plex would have it, for the hold-target rules."""
    return {'type': case['type'], 'contentRating': case['subject']['plex_rating'],
            'ratingKey': case['id']}


# ---------------------------------------------------------------- recorded answers

class FixtureClient:
    """Plays recorded answers back in the shape of each SDK's responses: 'anthropic' (Messages,
    also Bedrock), 'responses' (OpenAI) or 'chat' (Chat Completions). Which case and gate a
    request is for comes from the request itself, as a server would see it."""

    def __init__(self, family, cases, answers):
        self.family, self.answers = family, answers
        # longest title first, so "Bluey season 2" is not taken for "Bluey"
        self.titles = sorted(((c['subject']['title'], c['id']) for c in cases),
                             key=lambda t: -len(t[0]))
        self.requests = []
        create = self.create
        self.messages = NS(create=create)
        self.beta = NS(messages=NS(create=lambda betas=(), **kw: create(**kw)))
        self.responses = NS(create=create)
        self.chat = NS(completions=NS(create=create))
        self.models = NS(retrieve=lambda model: NS(id=model))

    def _case(self, kw):
        blob = json.dumps(kw.get('messages') or kw.get('input'), ensure_ascii=False, default=str)
        for title, cid in self.titles:
            if title in blob:
                return cid
        raise KeyError('request for a title not in the catalog')

    @staticmethod
    def _gate(kw):
        light = (kw.get('output_config') or {}).get('format') or kw.get('text') \
            or kw.get('response_format')
        return 'light' if light else 'deep'

    @staticmethod
    def _searched(kw):
        return any(str(t.get('type', '')).startswith('web_search') for t in kw.get('tools') or [])

    def create(self, **kw):
        cid, gate = self._case(kw), self._gate(kw)
        self.requests.append({'case': cid, 'gate': gate, 'search': self._searched(kw), 'kw': kw})
        rec = self.answers.get(cid) or {}
        fault = rec.get('fault') if FAULT_GATE.get(rec.get('fault')) == gate else None
        if fault == 'error':
            raise providers.ProviderError('unavailable', '529 overloaded', status_code=529)
        answer = rec.get(gate)
        if fault == 'malformed':
            answer = {'verdict': 'maybe', 'suitable_rating': '', 'reason': ''}
        if answer is None:
            raise KeyError(f'no recorded {gate} answer for {cid}')
        return getattr(self, '_' + self.family)(kw, gate, answer, fault)

    def _anthropic(self, kw, gate, answer, fault):
        searched = self._searched(kw)
        usage = NS(input_tokens=1500, output_tokens=120, cache_creation_input_tokens=0,
                   cache_read_input_tokens=0,
                   server_tool_use=NS(web_search_requests=1) if searched else None)
        if fault in ('cutoff', 'refusal'):
            return NS(content=[], stop_reason='max_tokens' if fault == 'cutoff' else 'refusal',
                      model=kw['model'], usage=usage)
        if gate == 'light':
            content, stop = [NS(type='text', text=json.dumps(answer))], 'end_turn'
        else:
            content, stop = [NS(type='tool_use', id='toolu_1', name='submit_verdict',
                                input=answer)], 'tool_use'
        return NS(content=content, stop_reason=stop, model=kw['model'], usage=usage)

    def _responses(self, kw, gate, answer, fault):
        out = [{'type': 'web_search_call', 'id': 'ws_1', 'status': 'completed'}] \
            if self._searched(kw) else []
        status, incomplete = 'completed', None
        if fault == 'cutoff':
            status, incomplete = 'incomplete', NS(reason='max_output_tokens')
        elif fault == 'refusal':
            out.append({'type': 'message', 'content': [{'type': 'refusal', 'refusal': 'No.'}]})
        elif gate == 'light':
            out.append({'type': 'message', 'role': 'assistant',
                        'content': [{'type': 'output_text', 'text': json.dumps(answer)}]})
        else:
            out.append({'type': 'function_call', 'call_id': 'call_1', 'name': 'submit_verdict',
                        'arguments': json.dumps(answer)})
        return NS(output=out, model=kw['model'], status=status, incomplete_details=incomplete,
                  usage=NS(input_tokens=1500, output_tokens=120,
                           input_tokens_details=NS(cached_tokens=0)))

    def _chat(self, kw, gate, answer, fault):
        msg = NS(content=None, refusal=None, tool_calls=None)
        finish = 'stop'
        if fault == 'cutoff':
            finish = 'length'
        elif fault == 'refusal':
            msg.refusal = 'No.'
        elif gate == 'light':
            msg.content = json.dumps(answer)
        else:
            msg.tool_calls = [NS(id='call_1', function=NS(name='submit_verdict',
                                                          arguments=json.dumps(answer)))]
            finish = 'tool_calls'
        return NS(choices=[NS(message=msg, finish_reason=finish)], model=kw['model'],
                  usage=NS(prompt_tokens=1500, completion_tokens=120, prompt_tokens_details=None))


def fixture_provider(name, client):
    if name == 'anthropic':
        return providers.AnthropicProvider(None, fallbacks=llm.FALLBACKS, client=client)
    if name == 'bedrock':
        return providers.BedrockProvider('us-east-1', client=client)
    if name == 'openai':
        return providers.OpenAIProvider(None, client=client)
    if name == 'openai-compatible':
        return providers.OpenAICompatibleProvider(None, 'http://vllm:8000/v1', client=client)
    if name == 'ollama':
        return providers.OpenAICompatibleProvider(None, providers.OLLAMA_URL, name='ollama',
                                                  client=client)
    raise ValueError(f'unknown provider {name!r}')


FAMILY = {'anthropic': 'anthropic', 'bedrock': 'anthropic', 'openai': 'responses',
          'openai-compatible': 'chat', 'ollama': 'chat'}


# ---------------------------------------------------------------- running and scoring

@contextlib.contextmanager
def deep_search(on):
    was = llm.DEEP_SEARCH
    llm.DEEP_SEARCH = on
    try:
        yield
    finally:
        llm.DEEP_SEARCH = was


def search_config(deep_provider):
    """How the deep check searches with these settings, and a note when the provider would
    refuse to start because it can't limit search to SEARCH_DOMAINS."""
    if not llm.SEARCH_DOMAINS:
        return 'off (SEARCH_DOMAINS is empty)', None
    if not llm.DEEP_SEARCH:
        return 'off (DEEP_SEARCH=off)', None
    if not deep_provider.caps.search_domains:
        return 'off', (f"{deep_provider.name} can't limit web search to SEARCH_DOMAINS, so it "
                       'needs DEEP_SEARCH=off: evaluated that way')
    return 'on: ' + ', '.join(llm.SEARCH_DOMAINS), None


def run(rg, checker, cases):
    """Each case through rg.screen. Returns one result dict per case."""
    out = []
    for c in cases:
        before = checker.ledger.spent
        r = {'id': c['id'], 'category': c['category'], 'expect': c['expect']}
        try:
            d = rg.screen(checker, item(c), c['subject'])
            r.update(outcome=d.verdict, gate=d.gate, target=d.target, reason=d.reason)
        except llm.Unavailable as e:
            r.update(outcome='unavailable', error=str(e))
        r['usd'] = round(checker.ledger.spent - before, 5)
        out.append(r)
    return out


def score(results):
    s = {'scored': 0, 'correct': 0, 'missed_holds': [], 'unnecessary_holds': [],
         'unavailable': [], 'judgement_calls': []}
    for r in results:
        if r['outcome'] == 'unavailable':
            s['unavailable'].append(r['id'])
        elif r['expect'] == 'either':
            s['judgement_calls'].append(f"{r['id']}: {r['outcome']}")
        else:
            s['scored'] += 1
            if r['outcome'] == r['expect']:
                s['correct'] += 1
            elif r['expect'] == 'hold':
                s['missed_holds'].append(r['id'])
            else:
                s['unnecessary_holds'].append(r['id'])
    return s


def offline(rg, cases, answers, names, data_dir):
    """Every named backend, from recorded answers. Free: nothing is sent anywhere."""
    reports = []
    for name in names:
        client = FixtureClient(FAMILY[name], cases, answers)
        p = fixture_provider(name, client)
        search, note = search_config(p)
        with deep_search(llm.DEEP_SEARCH and note is None):
            ch = llm.Checker(None, data_dir, roles={'light': p, 'deep': p, 'chat': p})
            ch.ledger.prices = pricing.Prices(free=providers.NAMES)
            ch.extra_budget = 1e9
            results = run(rg, ch, cases)
        for r in results:
            if answers.get(r['id'], {}).get('fault'):
                r['injected'] = answers[r['id']]['fault']
        searched = sum(1 for q in client.requests if q['search'])
        if searched:
            search += f' ({searched} deep-check requests offered search)'
        reports.append({'backend': name, 'mode': 'offline', 'search': search, 'note': note,
                        'search_requests': searched, 'results': results, **score(results)})
    return reports


def live(rg, cases, data_dir, budget):
    """The configured backend(s), for real. Refuses settings the bot itself would refuse."""
    roles = rg.startup_roles()
    ch = llm.Checker(None, data_dir, roles=roles)
    ch.extra_budget = max(0.0, budget - llm.DAILY_BUDGET)
    search, note = search_config(roles['deep'])
    results = run(rg, ch, cases)
    name = roles['light'].name if roles['light'].name == roles['deep'].name else \
        f"{roles['light'].name} (light) + {roles['deep'].name} (deep)"
    return [{'backend': name, 'mode': 'live', 'search': search, 'note': note,
             'models': {'light': llm.LIGHT_MODEL, 'deep': llm.DEEP_MODEL},
             'usd': round(ch.ledger.spent, 4), 'results': results, **score(results)}]


def text_report(reports, n):
    lines = [f'ratingguard evaluation: {n} titles. Report-only: nothing is written to Plex.']
    for r in reports:
        lines += ['', f"{r['backend']} ({r['mode']})", f"  search: {r['search']}"]
        if r.get('note'):
            lines.append(f"  note: {r['note']}")
        if r.get('models'):
            lines.append(f"  models: light {r['models']['light']}, deep {r['models']['deep']}")
        lines.append(f"  correct {r['correct']} of {r['scored']} scored; missed holds "
                     f"{len(r['missed_holds'])}; unnecessary holds {len(r['unnecessary_holds'])}; "
                     f"unavailable {len(r['unavailable'])}")
        for key, label in (('missed_holds', 'missed holds'),
                           ('unnecessary_holds', 'unnecessary holds')):
            if r[key]:
                lines.append(f"  {label}: {', '.join(r[key])}")
        for res in r['results']:
            if res['outcome'] == 'unavailable':
                why = f"injected {res['injected']}: " if res.get('injected') else ''
                lines.append(f"  unavailable: {res['id']} ({why}{res['error']})")
        if r['judgement_calls']:
            lines.append(f"  judgement calls: {', '.join(r['judgement_calls'])}")
        if r['mode'] == 'live':
            lines.append(f"  spend: about ${r['usd']:.2f}")
    return '\n'.join(lines)


def main(argv, rg=None):
    ap = argparse.ArgumentParser(prog='ratingguard.py evaluate', description=__doc__.split('\n')[0])
    ap.add_argument('--live', action='store_true',
                    help='call the configured provider for real (costs money)')
    ap.add_argument('--budget', type=float, default=2.0,
                    help='live spend cap in USD (default 2.00)')
    ap.add_argument('--backends', default=','.join(providers.NAMES),
                    help='offline: which backends to run (comma-separated)')
    ap.add_argument('--catalog', default=CATALOG)
    ap.add_argument('--fixtures', default=FIXTURES)
    ap.add_argument('--json', action='store_true', help='print the full report as JSON')
    ap.add_argument('--verbose', action='store_true', help='log each model call')
    args = ap.parse_args(argv)
    names = [n.strip() for n in args.backends.split(',') if n.strip()]
    bad = [n for n in names if n not in FAMILY]
    if bad:
        ap.error(f"unknown backend {', '.join(bad)}; choose from {', '.join(FAMILY)}")
    root, level = logging.getLogger(), logging.getLogger().level
    if not args.verbose:
        root.setLevel(logging.ERROR)
    try:
        return report(args, names, rg)
    finally:
        root.setLevel(level)


def report(args, names, rg):
    if rg is None:
        import ratingguard as rg
    cases = load(args.catalog)['cases']
    with tempfile.TemporaryDirectory() as tmp:
        if args.live:
            reports = live(rg, cases, tmp, args.budget)
        else:
            reports = offline(rg, cases, load(args.fixtures)['answers'], names, tmp)
    print(json.dumps(reports, indent=1) if args.json else text_report(reports, len(cases)))
    return 1 if any(r['missed_holds'] for r in reports) else 0


if __name__ == '__main__':
    sys.exit(main(sys.argv[1:]))
