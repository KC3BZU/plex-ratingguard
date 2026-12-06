"""Credentialed requests (Plex token, Sonarr/Radarr API key) must not follow redirects.
Offline: two local fake HTTP servers, synthetic credentials."""
import json
import os
import sys
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..', 'app'))

import arr  # noqa: E402
import plex  # noqa: E402
from noredirect import RedirectRefused  # noqa: E402

TOKEN = 'synthetic-plex-token'
KEY = 'synthetic-arr-key'


def serve(handler):
    srv = HTTPServer(('127.0.0.1', 0), handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, f'http://127.0.0.1:{srv.server_port}'


@pytest.fixture
def target():
    """The server a redirect points at. Records every request's headers; answers 200."""
    seen = []

    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_GET(self):
            seen.append(dict(self.headers))
            body = json.dumps({'MediaContainer': {'Directory': [{'key': '1', 'type': 'movie'}]}}
                              if not self.path.startswith('/api/') else [{'certification': 'PG'}])
            self.send_response(200)
            self.send_header('Content-Type', 'application/json')
            self.end_headers()
            self.wfile.write(body.encode())

        do_PUT = do_GET

    srv, url = serve(H)
    yield url, seen
    srv.shutdown()


@pytest.fixture
def redirector(target):
    """A server that answers everything with a redirect to the target (another port)."""
    to = target[0]
    state = {'code': 302}

    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_GET(self):
            self.send_response(state['code'])
            self.send_header('Location', to + self.path)
            self.send_header('Content-Length', '0')
            self.end_headers()

        do_PUT = do_GET

    srv, url = serve(H)
    yield url, state
    srv.shutdown()


@pytest.mark.parametrize('code', [301, 302, 303, 307, 308])
def test_plex_refuses_redirect(redirector, target, code):
    url, state = redirector
    state['code'] = code
    with pytest.raises(RedirectRefused) as e:
        plex.Plex(url, TOKEN, 'cid').sections()
    msg = str(e.value)
    assert url in msg and target[0] in msg and str(code) in msg
    assert TOKEN not in msg
    assert target[1] == []                 # the token never reached the other server


def test_plex_event_stream_refuses_redirect(redirector, target):
    with pytest.raises(RedirectRefused):
        next(plex.Plex(redirector[0], TOKEN, 'cid').events(threading.Event()))
    assert target[1] == []


def test_arr_refuses_redirect(redirector, target):
    a = arr.Arr(redirector[0], KEY, 'series')
    with pytest.raises(RedirectRefused) as e:
        a._get('series', tvdbId='1')
    assert KEY not in str(e.value)
    assert a.certification({'tvdb': '1'}) is None   # lookup fails open, as when Sonarr is down
    assert target[1] == []


def test_direct_requests_still_work(target):
    url, seen = target
    assert plex.Plex(url, TOKEN, 'cid').sections() == [('1', 'movie')]
    assert arr.Arr(url, KEY, 'series').certification({'tvdb': '1'}) == 'PG'
    assert seen[0]['X-Plex-Token'] == TOKEN and seen[1]['X-Api-Key'] == KEY
