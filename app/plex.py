"""Small Plex Media Server client: library reads, the local event stream, rating edits.

Only metadata reads and metadata edits. Nothing here restarts Plex, scans a library or
touches playback.
"""
import json
import logging
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

from noredirect import OPENER

log = logging.getLogger('ratingguard.plex')

PRODUCT = 'ratingguard'
UPSTREAM = 'https://metadata.provider.plex.tv'
TYPES = {1: 'movie', 2: 'show', 4: 'episode'}   # Plex metadata type numbers we care about


class Plex:
    def __init__(self, url, token, client_id):
        self.url = url.rstrip('/')
        self.headers = {'X-Plex-Token': token, 'X-Plex-Client-Identifier': client_id,
                        'X-Plex-Product': PRODUCT, 'Accept': 'application/json'}

    def _req(self, method, url, timeout=30):
        # Every request here sends the token, the upstream metadata one included: never follow
        # a redirect with it.
        req = urllib.request.Request(url, method=method, headers=self.headers)
        with OPENER.open(req, timeout=timeout) as r:
            body = r.read()
        return json.loads(body) if body else {}

    def get(self, path, **params):
        q = ('?' + urllib.parse.urlencode(params)) if params else ''
        return self._req('GET', f'{self.url}{path}{q}').get('MediaContainer', {})

    # ---- reads

    def sections(self):
        """[(section_id, 'movie'|'show')]"""
        return [(d['key'], d['type']) for d in self.get('/library/sections').get('Directory', [])
                if d.get('type') in ('movie', 'show')]

    def item(self, rk):
        try:
            md = self.get(f'/library/metadata/{rk}').get('Metadata') or []
        except urllib.error.HTTPError as e:
            if e.code == 404:
                return None
            raise
        return md[0] if md else None

    def all_items(self, section, type_no):
        return self.get(f'/library/sections/{section}/all', type=type_no).get('Metadata') or []

    def children(self, rk):
        return self.get(f'/library/metadata/{rk}/allLeaves').get('Metadata') or []

    def upstream_rating(self, guid):
        """Plex's metadata service rating for a plex:// guid, or None."""
        if not guid or not guid.startswith('plex://'):
            return None
        gid = guid.rsplit('/', 1)[-1]
        try:
            md = self._req('GET', f'{UPSTREAM}/library/metadata/{gid}', timeout=20) \
                .get('MediaContainer', {}).get('Metadata') or []
        except (urllib.error.URLError, OSError, ValueError) as e:
            log.warning('upstream %s: %s', gid, e)
            return None
        return (md[0].get('contentRating') or None) if md else None

    # ---- edits (metadata only)

    def set_rating(self, item, rating, add_label=None, remove_label=None):
        """Set contentRating and lock it. Movies and shows can also gain or lose one label
        (episodes have no labels in Plex). Adding re-sends the existing labels so none are lost."""
        t = {'movie': 1, 'show': 2, 'episode': 4}[item['type']]
        p = {'type': t, 'id': item['ratingKey'],
             'contentRating.value': rating, 'contentRating.locked': 1}
        if item['type'] in ('movie', 'show'):
            if add_label:
                tags = [l['tag'] for l in item.get('Label') or []]
                if add_label not in tags:
                    tags.append(add_label)
                for i, tag in enumerate(tags):
                    p[f'label[{i}].tag.tag'] = tag
            elif remove_label:
                p['label[].tag.tag-'] = remove_label
        q = urllib.parse.urlencode(p)
        self._req('PUT', f'{self.url}/library/sections/{item["librarySectionID"]}/all?{q}')

    # ---- live events

    def events(self, stop):
        """Yield (rating_key, type_name) for every library item Plex finishes adding or
        refreshing. Reads /:/eventsource/notifications (server-sent events). Returns when the
        stream ends; the caller reconnects."""
        req = urllib.request.Request(f'{self.url}/:/eventsource/notifications?filters=timeline',
                                     headers=self.headers)
        with OPENER.open(req, timeout=90) as r:   # Plex pings every ~10 s
            kind = None
            for raw in r:
                if stop.is_set():
                    return
                line = raw.decode('utf-8', 'replace').rstrip('\r\n')
                if line.startswith('event:'):
                    kind = line[6:].strip()
                    yield None   # liveness tick (pings included)
                elif line.startswith('data:') and kind == 'timeline':
                    try:
                        data = json.loads(line[5:])
                    except ValueError:
                        continue
                    entries = data.get('TimelineEntry') or []
                    if isinstance(entries, dict):
                        entries = [entries]
                    for e in entries:
                        # state 5 = finished; 9 = deleted. Only library items of our types.
                        if (e.get('identifier') == 'com.plexapp.plugins.library'
                                and e.get('type') in TYPES and e.get('state') == 5 and e.get('itemID')):
                            yield (str(e['itemID']), TYPES[e['type']])


def pin_login(client_id, wait=600):
    """Device sign-in (`ratingguard.py plex-login`): prints a code for plex.tv/link, returns the token."""
    # No token is sent here (the response carries it), so plain urlopen is fine.
    h = {'X-Plex-Client-Identifier': client_id, 'X-Plex-Product': PRODUCT,
         'X-Plex-Device-Name': 'ratingguard', 'Accept': 'application/json'}
    req = urllib.request.Request('https://plex.tv/api/v2/pins', data=b'', method='POST', headers=h)
    with urllib.request.urlopen(req, timeout=20) as r:
        pin = json.loads(r.read())
    print(f'\n  Go to https://plex.tv/link and enter this code:  {pin["code"]}\n', file=sys.stderr, flush=True)
    end = time.time() + wait
    while time.time() < end:
        time.sleep(3)
        req = urllib.request.Request(f'https://plex.tv/api/v2/pins/{pin["id"]}', headers=h)
        with urllib.request.urlopen(req, timeout=20) as r:
            tok = json.loads(r.read()).get('authToken')
        if tok:
            return tok
    raise SystemExit('Timed out waiting for plex.tv/link. Run it again.')

