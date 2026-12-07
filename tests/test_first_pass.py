"""Offline tests for the first pass and its one-time allowance (#9) and screening health (#12).

Plex is a fake; the checker is a fake on top of the real spend ledger and budget check.
"""
import datetime
import importlib
import json
import os
import sys
import time
from types import SimpleNamespace

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..', 'app'))

DAY1 = datetime.date(2026, 12, 6)


class FakePlex:
    def __init__(self, items):
        self.items = {i['ratingKey']: i for i in items}

    def item(self, rk):
        return self.items.get(rk)

    def children(self, rk):
        return []

    def upstream_rating(self, guid):
        return None

    def sections(self):
        return [('1', 'movie')]

    def all_items(self, sec, type_no):
        return list(self.items.values())


class FakeChecker:
    """Each quick check costs `cost` USD through the real Ledger; `down` = provider error."""
    def __init__(self, llm, data, cost=0.75):
        self.llm, self.ledger = llm, llm.Ledger(data)
        self.extra_budget, self.auth_error = 0.0, None
        self.cost, self.down, self.calls = cost, None, 0

    def light(self, sub):
        self.llm.Checker._budget(self)            # the real budget check
        if self.down:
            raise self.llm.Unavailable(self.down)
        self.calls += 1
        # claude-opus-5-5 input is $4 per million tokens
        self.ledger.add('claude-opus-5-5', 'light', sub['title'],
                        SimpleNamespace(input_tokens=int(self.cost / 4 * 1e6)))
        return {'plausible': True}

    def deep(self, sub):
        return {'verdict': 'allow', 'suitable_rating': 'PG', 'reason': 'fine'}


def movie(rk, rating='G'):
    return {'ratingKey': rk, 'type': 'movie', 'title': f'Film {rk}', 'contentRating': rating}


@pytest.fixture
def boot(tmp_path, monkeypatch):
    """boot(items, day=DAY1) -> (rg, guard): a fresh process on the same /data."""
    for k in list(os.environ):
        if k.startswith(('PLEX_', 'TELEGRAM_', 'ANTHROPIC_', 'SONARR_', 'RADARR_', 'KID_')):
            monkeypatch.delenv(k)
    monkeypatch.setenv('DATA_DIR', str(tmp_path))
    monkeypatch.setenv('SECRETS_DIR', str(tmp_path / 'secrets'))
    monkeypatch.setenv('HEALTH_FILE', str(tmp_path / 'health.json'))
    monkeypatch.setenv('PLEX_TOKEN', 'plex-test')
    monkeypatch.setenv('ANTHROPIC_API_KEY', 'sk-ant-test')
    monkeypatch.setenv('DAILY_BUDGET_USD', '0.50')
    monkeypatch.setenv('BACKFILL_BUDGET_USD', '1.00')
    monkeypatch.setenv('REPORT_ONLY', '1')

    def make(items, day=DAY1):
        for m in ('llm', 'chat', 'ratingguard'):
            sys.modules.pop(m, None)
        rg = importlib.import_module('ratingguard')
        llm = sys.modules['llm']
        monkeypatch.setattr(llm.Ledger, '_day', staticmethod(lambda: day.isoformat()))
        g = rg.Guard()
        g.plex, g.checker = FakePlex(items), FakeChecker(llm, str(tmp_path))
        g.notices, g.stream_ok_at = [], time.time()
        g.notify = lambda text, *a, **kw: g.notices.append(text)
        return rg, g
    return make


def run_pass(g):
    """What worker() does until the queue is empty, then the completion check."""
    g.sweep()
    while g.queue:
        g.queue = {rk: 0 for rk in g.queue}
        g.process(g.take_due())
        g.sync_allowance()
    return g.finish_first_pass()


def test_budget_spent_mid_pass_keeps_pass_open(boot):
    rg, g = boot([movie('1'), movie('2'), movie('3')])
    assert not run_pass(g)
    # $0.50 daily + $1.00 allowance pays for two $0.75 checks; the third is deferred
    assert g.checker.calls == 2
    assert g.store.meta('backfill_done') is None and g.backfilling
    assert g.checker.extra_budget == pytest.approx(1.0)     # not withdrawn while work is open
    assert not g.notices                                    # no "finished" message
    h = g.health()
    assert h['ok'] and h['problems'] == []                  # nothing for an `ok` watcher yet
    assert h['screening']['waiting'] == 1 and h['screening']['reason'] == 'budget spent'
    assert h['screening']['state'] == 'pending'
    fp = h['first_pass']
    assert (fp['state'], fp['deferred'], fp['completed']) == ('running', 1, 2)
    assert fp['allowance_used_usd'] == pytest.approx(1.0)
    text = g.status_text()
    assert '1 deferred' in text and '2 checked' in text and 'budget spent 1' in text


def test_restart_before_retry_does_not_regrant_allowance(boot):
    items = [movie('1'), movie('2'), movie('3')]
    rg, g = boot(items)
    run_pass(g)
    due = g.store.one("select due from pending where rk='3'")['due']
    assert due > time.time()                                # retry not due yet

    # Restart the same day: the ledger still holds today's spend, allowance unchanged.
    rg, g = boot(items)
    assert not run_pass(g)
    assert g.checker.calls == 0 and g.checker.extra_budget == pytest.approx(1.0)
    assert g.store.one("select 1 from pending where rk='3'")      # still outstanding

    # Restart the next day: only the daily budget, the spent allowance is not granted again.
    rg, g = boot(items, day=DAY1 + datetime.timedelta(days=1))
    g.sweep()
    assert g.checker.extra_budget == 0.0
    assert g.store.one("select 1 from pending where rk='3'")
    while g.queue:
        g.queue = {rk: 0 for rk in g.queue}
        g.process(g.take_due())
    assert g.checker.calls == 1                             # $0.50 left today pays for one
    assert g.finish_first_pass()                            # nothing outstanding: done
    assert g.store.meta('backfill_done') and not g.backfilling
    assert g.checker.extra_budget == 0 and g.notices
    assert json.loads(g.store.meta('backfill_allowance'))['used'] == pytest.approx(1.0)
    assert g.health()['first_pass']['state'] == 'done'

    rg, g = boot(items, day=DAY1 + datetime.timedelta(days=2))
    g.sweep()
    assert not g.backfilling and g.checker.extra_budget == 0.0


def test_provider_unavailable_keeps_pass_open_and_health_degrades(boot):
    rg, g = boot([movie('1'), movie('2', 'PG-13')])
    g.checker.down = 'gate 1 API error: OverloadedError'
    assert not run_pass(g)
    assert g.store.meta('backfill_done') is None
    h = g.health()
    sc = h['screening']
    assert sc['waiting'] == 1                               # PG-13 is not kid-visible
    assert (sc['reason'], sc['state']) == ('provider error', 'pending')
    assert 'Overloaded' in sc['detail']
    assert h['first_pass']['deferred'] == 2

    # 20 minutes later: degraded, but `ok` and `problems` stay as before (no new alerts)
    g.store.q('update pending set since=?', time.time() - 1200)
    h = g.health()
    assert h['screening']['state'] == 'degraded' and h['ok'] and not h['problems']
    assert 'screening delayed' in g.status_text()
    g.write_health()
    rec = json.loads(open(rg.HEALTH).read())
    assert rec['ok'] and rec['screening']['state'] == 'degraded'

    # past the existing hour rule it becomes a problem, as in 0.2
    g.store.q('update pending set since=?', time.time() - 3700)
    h = g.health()
    assert not h['ok'] and any('LLM checks failing' in p for p in h['problems'])

    # provider back: the retries clear and the pass finishes
    g.checker.down = None
    g.store.q('update pending set due=0')
    for rk in g.store.due_pending():
        g.enqueue(rk, delay=0)
    g.process(g.take_due())
    assert g.finish_first_pass()
    sc = g.health()['screening']
    assert (sc['state'], sc['waiting'], sc['reason']) == ('ok', 0, None)


def test_unfinished_review_is_requeued_or_forgotten(boot):
    rg, g = boot([movie('1')])
    g.backfilling = True
    g.store.save_item(movie('1'), 'G', False)               # seen, review never finished
    g.store.save_item(movie('gone'), 'G', False)            # and since deleted from Plex
    assert not g.finish_first_pass()
    assert g.store.item('gone') is None and '1' in g.queue
    assert g.health()['screening']['reason'] == 'queued'
    g.queue = {'1': 0}
    g.process(g.take_due())
    assert g.finish_first_pass()


def test_normal_debounce_does_not_degrade(boot):
    rg, g = boot([movie('1')])
    g.store.set_meta('backfill_done', 1)
    g.enqueue('1')                                          # new title, debounce running
    h = g.health()
    assert h['screening']['state'] == 'ok' and h['screening']['queued'] == 1 and h['ok']
