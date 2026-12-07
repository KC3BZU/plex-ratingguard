"""Offline tests: no Plex, Telegram or Anthropic calls."""
import datetime
import importlib
import json
import os
import sys
import time
import types

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..', 'app'))

import ratings  # noqa: E402


@pytest.mark.parametrize('rating,age', [
    ('TV-Y', 0), ('G', 0), ('TV-Y7', 7), ('PG', 8), ('PG-13', 13), ('TV-MA', 17), ('R', 17),
    ('gb/15', 15), ('de/12', 12), ('au/MA 15+', 15), ('gb/U', 0),
    (None, None), ('', None), ('NR', None), ('Not Rated', None), ('XYZ', None),
])
def test_age(rating, age):
    assert ratings.age(rating) == age


def test_looser_and_stricter():
    assert ratings.looser('TV-Y', 'TV-MA')
    assert not ratings.looser('TV-MA', 'TV-Y')
    assert not ratings.looser('TV-Y', None)       # unknown never counts
    assert ratings.stricter('PG', 'R') == 'R'
    assert ratings.stricter(None, 'PG') == 'PG'


@pytest.fixture
def env(tmp_path, monkeypatch):
    for k in list(os.environ):
        if k.startswith(('PLEX_', 'TELEGRAM_', 'ANTHROPIC_', 'SONARR_', 'RADARR_', 'KID_',
                         'LLM_', 'OPENAI_', 'AWS_', 'LIGHT_', 'DEEP_', 'CHAT_', 'ALLOW_MIXED')):
            monkeypatch.delenv(k)
    monkeypatch.setenv('DATA_DIR', str(tmp_path))
    monkeypatch.setenv('SECRETS_DIR', str(tmp_path / 'secrets'))
    monkeypatch.setenv('PLEX_TOKEN', 'plex-test')
    monkeypatch.setenv('ANTHROPIC_API_KEY', 'sk-ant-test')
    return tmp_path


def load(name):
    for m in ('llm', 'chat', 'shadow', 'ratingguard'):
        sys.modules.pop(m, None)
    return importlib.import_module(name)


def test_secret_sources(env, monkeypatch):
    rg = load('ratingguard')
    assert rg.secret('PLEX_TOKEN') == 'plex-test'
    f = env / 'tok'
    f.write_text('from-file\n')
    monkeypatch.setenv('SONARR_API_KEY_FILE', str(f))
    assert rg.secret('SONARR_API_KEY') == 'from-file'
    (env / 'secrets').mkdir()
    (env / 'secrets' / 'radarr_api_key').write_text('docker-secret')
    assert rg.secret('RADARR_API_KEY') == 'docker-secret'
    assert rg.secret('TELEGRAM_BOT_TOKEN', required=False) is None
    with pytest.raises(SystemExit):
        rg.secret('TELEGRAM_BOT_TOKEN')


def test_guard_starts_without_optional_services(env):
    rg = load('ratingguard')
    g = rg.Guard()
    assert g.tg is None
    assert g.sonarr.certification({'tvdb': '1'}) is None   # not configured -> skipped
    g.notify('hello')                                       # no Telegram: logs only
    assert os.path.exists(env / 'plex_client_id')
    assert rg.client_id() == (env / 'plex_client_id').read_text()


def test_prompts_follow_kid_ratings(env, monkeypatch):
    monkeypatch.setenv('KID_RATINGS', 'TV-Y,TV-Y7,G')
    monkeypatch.setenv('KID_AGES', '5 to 9')
    llm = load('llm')
    assert 'TV-Y, TV-Y7, G' in llm.LIGHT_SYSTEM
    assert '5 to 9' in llm.DEEP_SYSTEM
    chat = load('chat')
    assert '{' not in chat.SYSTEM.format(kid='G', ages='5 to 9')


class FakeTelegram:
    def __init__(self, guard, updates):
        self.g, self.updates, self.sent = guard, updates, []

    def call(self, method, **kw):
        if method == 'getUpdates':
            self.g.stop.set()   # one batch, then the loop ends
            ups, self.updates = self.updates, []
            return ups
        if method == 'answerCallbackQuery':
            self.sent.append((None, kw.get('text')))
        return {}

    def send(self, chat_id, text, buttons=None):
        self.sent.append((chat_id, text))
        return {'message_id': 1}


def _guard(rg):
    g = rg.Guard()
    g.status_text = lambda: 'status ok'
    g.tg = FakeTelegram(g, [])
    return g


def _msg(uid, chat_type, text, chat_id=None):
    return {'update_id': 1, 'message': {'from': {'id': uid}, 'text': text,
                                        'chat': {'id': chat_id or uid, 'type': chat_type}}}


def test_bot_ignores_group_chats(env, monkeypatch):
    monkeypatch.setenv('TELEGRAM_ALLOWED_USERS', '111:Sam')
    rg = load('ratingguard')
    g = _guard(rg)
    handled = []
    g.chat.handle = lambda *a: handled.append(a)
    g.tg.updates = [_msg(111, 'group', '/status', -500), _msg(111, 'supergroup', '/review', -600),
                    _msg(111, 'group', 'which movies are PG?', -500),
                    {'update_id': 2, 'callback_query': {
                        'id': 'q', 'from': {'id': 111}, 'data': 'ok:1',
                        'message': {'message_id': 9, 'text': 'x', 'chat': {'id': -500, 'type': 'group'}}}}]
    g.telegram_loop()
    assert g.tg.sent == [] and handled == []


def test_bot_answers_allowlisted_user_in_private_chat(env, monkeypatch):
    monkeypatch.setenv('TELEGRAM_ALLOWED_USERS', '111:Sam')
    rg = load('ratingguard')
    g = _guard(rg)
    handled = []
    g.chat.handle = lambda *a: handled.append(a)
    g.tg.updates = [_msg(111, 'private', '/status'), _msg(222, 'private', '/status'),
                    _msg(111, 'private', 'which movies are PG?')]
    g.telegram_loop()
    for _ in range(100):   # free text is handled on its own thread
        if handled:
            break
        time.sleep(0.01)
    assert g.tg.sent == [(111, 'status ok')]
    assert handled == [(111, 'Sam', 'which movies are PG?')]


def test_usage_ledger_keeps_no_chat_text(env, monkeypatch):
    monkeypatch.setenv('TELEGRAM_ALLOWED_USERS', '111:Sam')
    rg = load('ratingguard')
    llm = sys.modules['llm']
    g = _guard(rg)
    usage = types.SimpleNamespace(input_tokens=1000, output_tokens=200)
    resp = types.SimpleNamespace(usage=usage, stop_reason='end_turn',
                                 content=[types.SimpleNamespace(type='text', text='Two of them.')])
    g.checker.provider.client = types.SimpleNamespace(messages=types.SimpleNamespace(create=lambda **kw: resp))
    g.checker.ledger.add(llm.LIGHT_MODEL, 'light', 'Bluey (2018)', usage)
    g.chat.handle(111, 'Sam', 'is my daughter Emma ready for Coraline?')
    assert (111, 'Two of them.') in g.tg.sent
    raw = (env / 'usage.jsonl').read_text()
    assert 'Emma' not in raw and 'Coraline' not in raw
    recs = [json.loads(line) for line in raw.splitlines()]
    assert [r['gate'] for r in recs] == ['light', 'chat']
    assert recs[0]['subject'] == 'Bluey (2018)'
    assert 'subject' not in recs[1] and recs[1]['request']

    # Today's spend is rebuilt from the file after a restart.
    again = llm.Ledger(str(env))
    assert again.spent == pytest.approx(g.checker.ledger.spent)
    assert g.checker.ledger.chat_spent > 0
    assert again.chat_spent == pytest.approx(g.checker.ledger.chat_spent)


def test_usage_ledger_prunes_old_records_and_chat_text(env):
    llm = load('llm')
    today = datetime.date.today()
    old = (today - datetime.timedelta(days=llm.Ledger.KEEP_DAYS + 1)).isoformat()
    recent = (today - datetime.timedelta(days=3)).isoformat()
    rows = [{'day': old, 'gate': 'light', 'subject': 'Old', 'usd': 1.0},
            {'day': recent, 'gate': 'chat', 'subject': 'private words', 'usd': 0.2},
            {'day': today.isoformat(), 'gate': 'chat', 'subject': 'more words', 'usd': 0.3},
            {'day': today.isoformat(), 'gate': 'deep', 'subject': 'Bluey', 'usd': 0.1}]
    (env / 'usage.jsonl').write_text(''.join(json.dumps(r) + '\n' for r in rows))
    led = llm.Ledger(str(env))
    assert led.spent == pytest.approx(0.4) and led.chat_spent == pytest.approx(0.3)
    raw = (env / 'usage.jsonl').read_text()
    assert 'Old' not in raw and 'words' not in raw and 'Bluey' in raw
    assert len(raw.splitlines()) == 3

# ---- screening coverage (fakes for Plex and the LLM checker)

class FakePlex:
    def __init__(self, items):
        self.items = {i['ratingKey']: i for i in items}
        self.fail_set = False

    def item(self, rk):
        return self.items.get(rk)

    def children(self, rk):
        return [i for i in self.items.values() if i.get('grandparentRatingKey') == rk]

    def upstream_rating(self, guid):
        return None

    def set_rating(self, it, rating, add_label=None):
        if self.fail_set:
            raise RuntimeError('plex 500')
        it['contentRating'] = rating
        it['Field'] = [{'name': 'contentRating', 'locked': True}]


class FakeChecker:
    def __init__(self, verdict='allow'):
        self.verdict, self.subjects = verdict, []

    def light(self, sub):
        self.subjects.append(sub)
        return {'plausible': True}

    def deep(self, sub):
        return {'verdict': self.verdict, 'suitable_rating': 'TV-14', 'reason': 'test'}


def season(n, rating='TV-Y'):
    show = {'ratingKey': 's', 'type': 'show', 'title': 'Show', 'contentRating': rating}
    eps = [{'ratingKey': f'e{i}', 'type': 'episode', 'grandparentRatingKey': 's',
            'grandparentTitle': 'Show', 'parentIndex': 1, 'index': i, 'title': f'Ep {i}',
            'contentRating': rating} for i in range(1, n + 1)]
    return show, eps


def guard(items, verdict='allow'):
    rg = load('ratingguard')
    g = rg.Guard()
    g.plex, g.checker = FakePlex(items), FakeChecker(verdict)
    return rg, g


def test_season_split_into_fully_presented_batches(env):
    show, eps = season(30)
    rg, g = guard([show] + eps)
    g.process([e['ratingKey'] for e in eps])
    sizes = [len(s['episodes']) for s in g.checker.subjects]
    assert sizes == [rg.EPISODE_BATCH, 30 - rg.EPISODE_BATCH]
    shown = [e['title'] for s in g.checker.subjects for e in s['episodes']]
    assert sorted(shown) == sorted(e['title'] for e in eps)   # every cleared episode was shown


def test_verdict_cannot_clear_episode_outside_its_batch(env):
    show, eps = season(30)
    rg, g = guard([show] + eps)
    real = g.llm_check
    calls = []

    def first_batch_only(members, show):
        calls.append([m['ratingKey'] for m, _ in members])
        if len(calls) == 1:
            return real(members, show)
        raise RuntimeError('plex went away')   # second batch fails

    g.llm_check = first_batch_only
    with pytest.raises(RuntimeError):
        g.process([e['ratingKey'] for e in eps])
    done = {r['rk'] for r in g.store.q("select rk from items where coverage='full'")}
    assert done == set(calls[0]) and len(done) == rg.EPISODE_BATCH
    assert all(rg.unscreened(g.store.item(rk), 'TV-Y') for rk in calls[1])


def test_failure_after_preparation_is_screened_on_retry(env):
    movie = {'ratingKey': 'm', 'type': 'movie', 'title': 'Film', 'contentRating': 'G'}
    rg, g = guard([movie], verdict='hold')
    g.plex.fail_set = True
    rg.REPORT_ONLY = False
    g.process(['m'])                      # the hold's Plex write fails (#8: kept as pending work)
    row = g.store.item('m')
    assert row['rating'] == 'G' and row['coverage'] is None   # baseline moved, review still owed
    assert not g.store.due_pending()      # not an LLM retry, so health stays quiet
    assert g.store.pending_hold_rks() == ['m']
    g.plex.fail_set = False
    g.process(['m'])                      # same rating: the pending hold is finished
    assert len(g.checker.subjects) == 1   # the verdict stands; no second review
    assert not rg.kid_visible(g.plex.item('m')['contentRating'])   # held on the retry


def test_screened_items_stay_complete(env):
    movie = {'ratingKey': 'm', 'type': 'movie', 'title': 'Film', 'contentRating': 'G'}
    rg, g = guard([movie])
    g.process(['m'])
    g.process(['m'])                      # unchanged: no second review
    assert len(g.checker.subjects) == 1
    row = g.store.item('m')
    assert (row['screened'], row['coverage']) == ('G', 'full')


def test_backfill_episodes_marked_as_sample(env):
    show, eps = season(3)
    rg, g = guard([show] + eps)
    g.backfilling = True
    g.process(['s'] + [e['ratingKey'] for e in eps])
    assert len(g.checker.subjects) == 1 and g.checker.subjects[0]['episodes_in_show'] == 3
    assert g.store.coverage_counts() == {'full': 1, 'sample': 3}
    g.process([e['ratingKey'] for e in eps])   # no requeue loop: nothing owed
    assert len(g.checker.subjects) == 1


def test_upgrade_keeps_old_items_screened(env):
    import sqlite3
    import store
    db = sqlite3.connect(env / 'old.db')
    db.executescript(store.SCHEMA.replace(',\n  screened text, coverage text', ''))
    db.execute("insert into items(rk, rating) values ('a', 'G'), ('b', 'G')")
    db.execute("insert into pending(rk, due, tries, since) values ('b', 0, 1, 0)")
    db.commit()
    db.close()
    s = store.Store(str(env / 'old.db'))
    assert s.item('a')['coverage'] == 'legacy' and s.item('b')['coverage'] is None
