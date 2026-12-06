"""Sonarr / Radarr certification lookups (read-only), cached for an hour. Both are optional."""
import json
import logging
import time
import urllib.parse
import urllib.request

from noredirect import OPENER

log = logging.getLogger('ratingguard.arr')


class Arr:
    def __init__(self, url, key, kind):
        self.url, self.key, self.kind = (url or '').rstrip('/'), key, kind   # kind: 'series' | 'movie'
        self.cache = {}

    def _get(self, path, **params):
        q = urllib.parse.urlencode(params)
        req = urllib.request.Request(f'{self.url}/api/v3/{path}?{q}', headers={'X-Api-Key': self.key})
        with OPENER.open(req, timeout=20) as r:
            return json.loads(r.read())

    def certification(self, ids):
        """ids: {'tvdb': '..', 'tmdb': '..', 'imdb': 'tt..'} from Plex's Guid list.
        Returns the certification string, or None if the app doesn't have the title (or isn't
        configured)."""
        if not self.url or not self.key:
            return None
        if self.kind == 'series':
            key = ('tvdbId', ids.get('tvdb'))
        else:
            key = ('tmdbId', ids.get('tmdb'))
        if not key[1]:
            return None
        hit = self.cache.get(key)
        if hit and time.time() - hit[0] < 3600:
            return hit[1]
        try:
            rows = self._get(self.kind, **{key[0]: key[1]})
        except Exception as e:   # the app being down must not stop the other checks
            log.warning('%s lookup %s: %s', self.kind, key, e)
            return None
        cert = None
        if isinstance(rows, list) and rows:
            cert = rows[0].get('certification') or None
        self.cache[key] = (time.time(), cert)
        return cert


def guid_ids(item):
    """{'tvdb': .., 'tmdb': .., 'imdb': ..} from a Plex item's Guid list."""
    out = {}
    for g in item.get('Guid') or []:
        scheme, _, val = (g.get('id') or '').partition('://')
        if scheme in ('tvdb', 'tmdb', 'imdb') and val:
            out[scheme] = val
    return out
