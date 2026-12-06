"""Offline tests: no Plex, Telegram or Anthropic calls."""
import importlib
import os
import sys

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
