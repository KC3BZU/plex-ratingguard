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
        if k.startswith(('PLEX_', 'TELEGRAM_', 'ANTHROPIC_', 'SONARR_', 'RADARR_', 'KID_')):
            monkeypatch.delenv(k)
    monkeypatch.setenv('DATA_DIR', str(tmp_path))
    monkeypatch.setenv('SECRETS_DIR', str(tmp_path / 'secrets'))
    monkeypatch.setenv('PLEX_TOKEN', 'plex-test')
    monkeypatch.setenv('ANTHROPIC_API_KEY', 'sk-ant-test')
    return tmp_path


def load(name):
    for m in ('llm', 'chat', 'ratingguard'):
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
    g.checker.client = types.SimpleNamespace(messages=types.SimpleNamespace(create=lambda **kw: resp))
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
