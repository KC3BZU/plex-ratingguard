"""Offline regression tests for hold targets (#2) and stale approvals/restores (#3).

Plex and Telegram are fakes; nothing leaves the process.
"""
import copy
import json
import importlib
import os
import sqlite3
import sys
import time

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..', 'app'))

UID = 111


class FakePlex:
    def __init__(self, items, upstream=None):
        self.items = {i['ratingKey']: i for i in items}
        self.upstream = upstream or {}
        self.writes = []

    def item(self, rk):
        it = self.items.get(rk)
        return copy.deepcopy(it) if it else None

    def children(self, rk):
        return [copy.deepcopy(i) for i in self.items.values() if i.get('grandparentRatingKey') == rk]

    def upstream_rating(self, guid):
        return self.upstream.get(guid)

    def set_rating(self, item, rating, add_label=None, remove_label=None):
        self.writes.append((item['ratingKey'], rating))
        self.items[item['ratingKey']]['contentRating'] = rating
        lock(self.items[item['ratingKey']])


class FakeTg:
    def __init__(self):
        self.sent, self.edits, self.answers = [], [], []

    def send(self, chat_id, text, buttons=None):
        self.sent.append((chat_id, text, buttons))
        return {'message_id': len(self.sent)}

    def edit(self, chat_id, message_id, text, buttons=None):
        self.edits.append((chat_id, message_id, text))

    def call(self, method, **kw):
        self.answers.append(kw.get('text'))


def lock(it):
    it['Field'] = [{'name': 'contentRating', 'locked': True}]
    return it


def movie(rk, rating, **kw):
    return {'ratingKey': rk, 'type': 'movie', 'title': f'Movie {rk}', 'contentRating': rating,
            'librarySectionID': 1, 'guid': f'plex://movie/{rk}', **kw}


def show(rk, rating, **kw):
    return {'ratingKey': rk, 'type': 'show', 'title': f'Show {rk}', 'contentRating': rating,
            'librarySectionID': 2, 'guid': f'plex://show/{rk}', **kw}


def episode(rk, show_rk, rating, **kw):
    return {'ratingKey': rk, 'type': 'episode', 'title': f'Ep {rk}', 'contentRating': rating,
            'grandparentRatingKey': show_rk, 'grandparentTitle': f'Show {show_rk}',
            'parentIndex': 1, 'index': int(rk), 'librarySectionID': 2, **kw}


@pytest.fixture
def mk(tmp_path, monkeypatch):
    """mk(items, kid='TV-Y,TV-G,G', upstream=None, report_only=False) -> (rg module, guard)"""
    def make(items, kid='TV-Y,TV-G,G', upstream=None, report_only=False):
        for k in list(os.environ):
            if k.startswith(('PLEX_', 'TELEGRAM_', 'ANTHROPIC_', 'SONARR_', 'RADARR_', 'KID_')):
                monkeypatch.delenv(k)
        monkeypatch.setenv('DATA_DIR', str(tmp_path))
        monkeypatch.setenv('SECRETS_DIR', str(tmp_path / 'secrets'))
        monkeypatch.setenv('PLEX_TOKEN', 'plex-test')
        monkeypatch.setenv('ANTHROPIC_API_KEY', 'sk-ant-test')
        monkeypatch.setenv('KID_RATINGS', kid)
        monkeypatch.setenv('TELEGRAM_ALLOWED_USERS', f'{UID}:Parent')
        monkeypatch.setenv('REPORT_ONLY', '1' if report_only else '0')
        monkeypatch.setenv('HEALTH_FILE', str(tmp_path / 'health.json'))
        for m in ('llm', 'chat', 'ratingguard'):
            sys.modules.pop(m, None)
        rg = importlib.import_module('ratingguard')
        g = rg.Guard()
        g.plex, g.tg = FakePlex(items, upstream), FakeTg()
        return rg, g
    return make


def cb(data, chat=UID, message_id=1):
    return {'id': 'q', 'from': {'id': UID}, 'data': data,
            'message': {'chat': {'id': chat}, 'message_id': message_id, 'text': 'msg'}}


# ---------------------------------------------------------------- #2 targets

def test_safe_target_custom_kid_ratings(mk):
    rg, _ = mk([], kid='TV-Y,TV-G,TV-Y7,TV-PG,G,PG')
    tv, film = episode('1', '9', 'TV-Y'), movie('2', 'G')
    assert rg.safe_target(tv, ['TV-Y7'], walk=False) is None       # kid-visible
    assert rg.safe_target(tv, ['TV-Y7']) == 'TV-14'               # walks past TV-PG too
    assert rg.safe_target(film, [None]) == 'PG-13'                # fallback skips visible PG
    assert rg.safe_target(film, ['TV-MA']) == 'R'                 # wrong system: by age
    assert rg.safe_target(film, ['gb/15']) == 'R'


def test_safe_target_defaults_and_never_loosens(mk):
    rg, _ = mk([])
    assert rg.safe_target(show('1', 'TV-Y'), [None]) == 'TV-PG'
    assert rg.safe_target(movie('2', 'G'), ['PG-13']) == 'PG-13'
    assert rg.safe_target(show('3', 'TV-Y'), ['TV-Y7']) == 'TV-Y7'  # evidence outside kid set
    # target must be stricter than the current rating
    assert rg.safe_target(show('4', 'TV-PG'), ['TV-PG'], walk=False) is None


def test_no_safe_target_when_everything_visible(mk):
    rg, _ = mk([], kid='TV-Y,TV-G,TV-Y7,TV-Y7-FV,TV-PG,TV-14,TV-MA')
    assert rg.safe_target(show('1', 'TV-G'), ['TV-MA']) is None


def test_rules_hold_keeps_prior_stricter_rating(mk):
    rg, g = mk([show('1', 'TV-Y')], upstream={'plex://show/1': 'TV-G'})
    g.store.save_item(show('1', 'TV-14'), 'TV-14', False)          # seen before as TV-14
    g.process(['1'])
    assert g.plex.writes == [('1', 'TV-14')]                       # not TV-G (kid-visible)


def test_rules_no_target_records_finding(mk):
    kid = 'TV-Y,TV-G,TV-Y7,TV-Y7-FV,TV-PG,TV-14,TV-MA'
    rg, g = mk([show('1', 'TV-Y')], kid=kid, upstream={'plex://show/1': 'TV-MA'})
    g.process(['1'])
    assert g.plex.writes == []
    assert len(g.store.findings()) == 1
    assert any('Needs you' in t for _, t, _ in g.tg.sent)
    assert any('need a rating set by hand' in p for p in g.health()['problems'])
    g.process(['1'])                                               # not reported twice
    assert len(g.store.findings()) == 1
    lock(g.plex.items['1'])                                        # a parent decides
    g.process(['1'])
    assert g.store.findings() == []
    assert not any('by hand' in p for p in g.health()['problems'])


class Checker:
    def __init__(self, light, deep=None):
        self.l, self.d, self.deep_calls = light, deep, 0

    def light(self, sub):
        return self.l

    def deep(self, sub):
        self.deep_calls += 1
        return self.d


def test_light_unsafe_target_falls_through_to_deep(mk):
    rg, g = mk([movie('1', 'G')], kid='G,PG,TV-Y,TV-G')
    g.checker = Checker({'plausible': False, 'expected_rating': 'PG', 'confidence': 0.9},
                        {'verdict': 'hold', 'suitable_rating': 'PG', 'reason': 'scary'})
    g.llm_check([(g.plex.item('1'), g.evidence(g.plex.item('1'), None))], None)
    assert g.checker.deep_calls == 1
    assert g.plex.writes == [('1', 'PG-13')]                       # PG is visible: walk up


def test_light_safe_target_holds(mk):
    rg, g = mk([movie('1', 'G')])
    g.checker = Checker({'plausible': False, 'expected_rating': 'pg-13', 'confidence': 0.9})
    g.llm_check([(g.plex.item('1'), g.evidence(g.plex.item('1'), None))], None)
    assert g.plex.writes == [('1', 'PG-13')] and g.checker.deep_calls == 0


def test_hold_now_validates_target(mk):
    rg, g = mk([movie('1', 'G')], report_only=True)
    # A finding stored before this fix (or before KID_RATINGS changed) with a visible target.
    hid = g.store.add_hold('Movie 1', 'rules', 'x', 'G', {'1': 'G'}, 'would-hold')
    g.on_callback(cb(f'hold:{hid}'))
    assert g.plex.writes == []
    assert 'would not hide them' in g.tg.edits[-1][2]


# ---------------------------------------------------------------- #3 stale decisions

def proposal(g, it, new):
    pid = g.store.add_proposal(it['ratingKey'], it['title'], it.get('contentRating'), new, 'why',
                               old_locked=rg_locked(it))
    g.store.set_proposal(pid, chat_id=UID, message_id=7)
    return pid


def rg_locked(it):
    return any(f.get('locked') for f in it.get('Field') or [])


def test_stale_proposal_not_applied(mk):
    rg, g = mk([movie('1', 'PG')])
    pid = proposal(g, g.plex.item('1'), 'G')
    g.plex.items['1']['contentRating'] = 'R'                       # changed after the proposal
    g.on_callback(cb(f'apply:{pid}', message_id=7))
    assert g.plex.writes == []
    assert g.store.proposal(pid)['state'] == 'stale'
    assert 'Not applied' in g.tg.edits[-1][2]


def test_proposal_locked_since_not_applied(mk):
    rg, g = mk([movie('1', 'PG')])
    pid = proposal(g, g.plex.item('1'), 'G')
    lock(g.plex.items['1'])
    g.on_callback(cb(f'apply:{pid}', message_id=7))
    assert g.plex.writes == []


def test_proposal_bound_to_its_message_and_chat(mk):
    rg, g = mk([movie('1', 'PG')])
    pid = proposal(g, g.plex.item('1'), 'G')
    g.on_callback(cb(f'apply:{pid}', message_id=8))                # another message
    g.on_callback(cb(f'apply:{pid}', chat=-100, message_id=7))     # a group chat
    assert g.plex.writes == []
    g.on_callback(cb(f'apply:{pid}', message_id=7))
    assert g.plex.writes == [('1', 'G')]
    g.on_callback(cb(f'apply:{pid}', message_id=7))                # repeated tap
    assert g.plex.writes == [('1', 'G')] and g.tg.answers[-1] == 'Already applied.'


def test_show_apply_preserves_locked_episodes(mk):
    eps = [episode('11', '1', 'TV-14'), lock(episode('12', '1', 'TV-MA')), episode('13', '1', 'TV-Y')]
    rg, g = mk([show('1', 'TV-14')] + eps)
    pid = proposal(g, g.plex.item('1'), 'TV-Y')
    text, _ = g.proposal_message(g.store.proposal(pid), g.plex.item('1'))
    assert '1 would change too' in text and '1 with their own locked rating' in text
    g.on_callback(cb(f'apply:{pid}', message_id=7))
    assert sorted(g.plex.writes) == [('1', 'TV-Y'), ('11', 'TV-Y')]
    assert g.plex.items['12']['contentRating'] == 'TV-MA'
    assert '1 episode(s) with their own locked rating' in g.tg.edits[-1][2]


def test_stale_restore_skipped(mk):
    rg, g = mk([movie('1', 'PG'), movie('2', 'PG')])
    hid = g.store.add_hold('x', 'rules', 'r', 'PG', {'1': 'G', '2': 'G'}, 'held')
    g.plex.items['2']['contentRating'] = 'R'                       # a parent changed it later
    g.on_callback(cb(f'allow:{hid}'))
    assert g.plex.writes == [('1', 'G')]
    assert '1 left alone' in g.tg.edits[-1][2]


def test_would_hold_buttons_skip_stale_items(mk):
    rg, g = mk([movie('1', 'G'), movie('2', 'PG-13')], report_only=True)
    hid = g.store.add_hold('x', 'rules', 'r', 'PG', {'1': 'G', '2': 'G'}, 'would-hold')
    g.on_callback(cb(f'ok:{hid}'))
    assert g.plex.writes == [('1', 'G')]
    assert '1 item(s) left alone' in g.tg.edits[-1][2]


def test_callback_from_other_chat_refused(mk):
    rg, g = mk([movie('1', 'G')], report_only=True)
    hid = g.store.add_hold('x', 'rules', 'r', 'PG', {'1': 'G'}, 'would-hold')
    g.on_callback(cb(f'hold:{hid}', chat=-100))
    assert g.plex.writes == [] and g.tg.answers[-1] == 'Not allowed here.'


def test_proposals_migration(tmp_path):
    import store
    path = str(tmp_path / 'old.db')
    db = sqlite3.connect(path)
    db.executescript(store.SCHEMA.replace(',\n  old_locked integer', ''))
    db.execute("insert into proposals(rk,state,ts) values('1','proposed',?)", (time.time(),))
    db.commit()
    db.close()
    s = store.Store(path)
    assert s.proposal(1)['old_locked'] is None
    store.Store(path)                                              # idempotent


# ---------------------------------------------------------------- #8 partial holds

class FlakyPlex(FakePlex):
    """set_rating raises once for each rk in fail_on (a Plex 500 between edits)."""
    def __init__(self, items, upstream=None, fail_on=()):
        super().__init__(items, upstream)
        self.fail_on = set(fail_on)

    def set_rating(self, item, rating, add_label=None, remove_label=None):
        if item['ratingKey'] in self.fail_on:
            self.fail_on.discard(item['ratingKey'])
            raise RuntimeError('plex 500')
        super().set_rating(item, rating, add_label, remove_label)


def partial(mk):
    """A kid-rated show whose rules hold fails on its second episode's write."""
    items = [show('1', 'TV-Y'), episode('11', '1', 'TV-Y'), episode('12', '1', 'TV-Y')]
    rg, g = mk(items)
    g.plex = FlakyPlex(items, {'plex://show/1': 'TV-14'}, fail_on={'12'})
    g.process(['1'])
    return rg, g


def holds(g):
    return g.store.q('select * from holds')


def test_failure_between_edits_keeps_rest_pending(mk):
    rg, g = partial(mk)
    assert g.plex.writes == [('1', 'TV-14'), ('11', 'TV-14')]
    assert [h['state'] for h in holds(g)] == ['applying']
    assert g.store.pending_hold_rks() == ['12']
    assert g.tg.sent == []                                         # nothing claimed yet
    assert g.store.open_holds() == []
    assert g.store.item('1')['coverage'] is None                   # still owed for screening
    assert rg.unscreened(g.store.item('12'), 'TV-Y')
    assert '12' in g.queue                                         # retried by the worker
    g.process(['1'])                                               # retry: finish, don't redo
    assert g.plex.writes == [('1', 'TV-14'), ('11', 'TV-14'), ('12', 'TV-14')]
    (h,) = holds(g)
    assert h['state'] == 'held' and set(json.loads(h['originals'])) == {'1', '11', '12'}
    assert len(g.tg.sent) == 1 and 'changed 3 items to TV-14' in g.tg.sent[0][1]
    assert g.store.pending_hold_rks() == []


def test_restart_resumes_pending_writes(mk):
    rg, g = partial(mk)
    plex = g.plex
    g.store.db.close()
    rg, g2 = mk([])                                                # a new process, same database
    g2.plex = plex
    assert '12' in g2.queue
    due = g2.take_due()
    assert due == ['12']
    g2.process(due)
    assert plex.writes[-1] == ('12', 'TV-14') and len(plex.writes) == 3
    assert [h['state'] for h in holds(g2)] == ['held']
    assert len(g2.tg.sent) == 1


def test_write_that_landed_before_crash_counts(mk):
    rg, g = partial(mk)
    g.plex.set_rating(g.plex.item('12'), 'TV-14')                 # landed; not yet recorded
    g.plex.writes.clear()
    g.resume_holds()
    assert g.plex.writes == []
    (h,) = holds(g)
    assert h['state'] == 'held' and '12' in json.loads(h['originals'])


def test_duplicate_delivery_writes_and_notifies_once(mk):
    rg, g = partial(mk)
    for _ in range(3):
        g.process(['1', '11', '12'])
        g.resume_holds()
        g.apply_hold(1)
    assert sorted(g.plex.writes) == [('1', 'TV-14'), ('11', 'TV-14'), ('12', 'TV-14')]
    assert len(holds(g)) == 1 and len(g.tg.sent) == 1


def test_item_locked_meanwhile_is_skipped(mk):
    rg, g = partial(mk)
    lock(g.plex.items['12'])                                       # a parent decided: TV-Y, locked
    g.process(['1'])
    assert ('12', 'TV-14') not in g.plex.writes
    assert g.plex.items['12']['contentRating'] == 'TV-Y'
    (h,) = holds(g)
    assert h['state'] == 'held' and set(json.loads(h['originals'])) == {'1', '11'}
    text = g.tg.sent[0][1]
    assert 'changed 2 items' in text and '1 item(s) left alone' in text


def test_hold_items_table_added_to_old_db(tmp_path):
    import store
    path = str(tmp_path / 'old.db')
    db = sqlite3.connect(path)
    db.executescript(store.SCHEMA.split('create table if not exists hold_items')[0])
    db.execute("insert into holds(title,state,originals) values('x','held','{}')")
    db.commit()
    db.close()
    s = store.Store(path)
    assert s.hold(1)['state'] == 'held' and s.pending_hold_rks() == []


# ---------------------------------------------------------------- #11 rescreen on input change

class Counting:
    def __init__(self):
        self.light_calls, self.deep_calls = [], 0

    def light(self, sub):
        self.light_calls.append(sub)
        return {'plausible': True}

    def deep(self, sub):
        self.deep_calls += 1
        return {'verdict': 'allow', 'reason': 'fine'}


def screened(mk, items, upstream=None):
    rg, g = mk(items, upstream=upstream)
    g.checker = Counting()
    g.process([i['ratingKey'] for i in items])
    return rg, g


def touch(g, rk, **changes):
    g.plex.items[rk].update(changes)
    g.plex.items[rk]['updatedAt'] = g.plex.items[rk].get('updatedAt', 0) + 1
    g.process([rk])


def test_summary_change_same_rating_rescreens(mk):
    rg, g = screened(mk, [movie('1', 'G', summary='A gentle film.')])
    assert len(g.checker.light_calls) == 1 and g.checker.deep_calls == 1
    touch(g, '1', summary='Now with a graphic war scene.')
    assert len(g.checker.light_calls) == 2 and g.checker.deep_calls == 2
    assert 'graphic' in g.checker.light_calls[-1]['summary']
    touch(g, '1')                                                  # nothing new since
    assert len(g.checker.light_calls) == 2


def test_unchanged_inputs_not_rescreened(mk):
    rg, g = screened(mk, [show('1', 'TV-Y', summary='s'), episode('11', '1', 'TV-Y', summary='e')])
    n = len(g.checker.light_calls)
    touch(g, '1')                                                  # Plex refresh, same metadata
    touch(g, '11')
    assert len(g.checker.light_calls) == n


def test_episode_summary_change_rescreens_episode(mk):
    rg, g = screened(mk, [show('1', 'TV-Y'), episode('11', '1', 'TV-Y', summary='calm')])
    n = len(g.checker.light_calls)
    touch(g, '11', summary='scary')
    assert len(g.checker.light_calls) == n + 1
    assert g.checker.light_calls[-1]['episodes'][0]['summary'] == 'scary'


def test_locked_item_not_rescreened(mk):
    rg, g = screened(mk, [movie('1', 'G', summary='a')])
    lock(g.plex.items['1'])
    touch(g, '1', summary='b')
    assert len(g.checker.light_calls) == 1 and g.plex.writes == []


def test_evidence_change_rescreens_but_outage_does_not(mk):
    rg, g = screened(mk, [movie('1', 'PG-13')], upstream={'plex://movie/1': 'PG-13'})
    assert len(g.checker.light_calls) == 1
    g.plex.upstream = {}                                           # metadata service unreachable
    touch(g, '1')
    assert len(g.checker.light_calls) == 1
    g.plex.upstream = {'plex://movie/1': 'PG'}                     # evidence really changed
    touch(g, '1')
    assert len(g.checker.light_calls) == 2


def test_policy_change_rescreens_kid_visible_when_touched(mk, monkeypatch):
    items = [movie('1', 'G'), movie('2', 'PG-13')]
    rg, g = screened(mk, items)
    assert len(g.checker.light_calls) == 2
    plex = g.plex
    g.store.db.close()
    monkeypatch.setenv('DEEP_MODEL', 'claude-sonnet-5-5')
    rg, g = mk([])                                                 # restarted with a new setting
    g.plex, g.checker = plex, Counting()
    assert g.queue == {}                                           # no library-wide rescreen
    touch(g, '2')                                                  # kids can't see it: no review
    assert g.checker.light_calls == []
    touch(g, '1')
    assert len(g.checker.light_calls) == 1 and g.checker.deep_calls == 1
    touch(g, '1')                                                  # reviewed under the new policy
    assert len(g.checker.light_calls) == 1


def test_items_screened_before_fingerprints_get_a_baseline(mk):
    rg, g = screened(mk, [movie('1', 'G', summary='a')])
    g.store.q('update items set inputs=null, policy=null')         # as after the upgrade
    touch(g, '1')
    assert len(g.checker.light_calls) == 1                         # no review just for upgrading
    assert g.store.item('1')['inputs'] is not None
    touch(g, '1', summary='b')
    assert len(g.checker.light_calls) == 2


def test_fingerprint_columns_added_to_old_db(tmp_path):
    import store
    path = str(tmp_path / 'old.db')
    db = sqlite3.connect(path)
    db.executescript(store.SCHEMA.replace(',\n  inputs text, policy text', ''))
    db.execute("insert into items(rk, rating, screened, coverage) values ('a', 'G', 'G', 'full')")
    db.commit()
    db.close()
    s = store.Store(path)
    row = s.item('a')
    assert row['inputs'] is None and row['coverage'] == 'full'
    store.Store(path)
