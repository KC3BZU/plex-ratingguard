"""urllib opener for requests that carry a credential: it never follows redirects.

urllib's default redirect handler re-sends the request headers (X-Plex-Token, X-Api-Key) to
whatever address the server names in Location, even another host or plain http. Requests made
through OPENER fail instead, so set the configured URL to the final address.
"""
import urllib.error
import urllib.parse
import urllib.request


def _origin(url):
    p = urllib.parse.urlsplit(url)
    return f'{p.scheme}://{p.netloc}'


class RedirectRefused(urllib.error.URLError):
    """A credentialed request got a redirect. Names both ends, never the credential."""

    def __init__(self, url, code, location):
        self.url, self.code, self.location = url, code, location
        super().__init__(f'{_origin(url)} answered HTTP {code} redirecting to {location}; '
                         'requests that carry a token or API key never follow redirects, so set '
                         'the URL to the final address (scheme, host and port)')

    def __str__(self):
        return self.reason


class _Refuse(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        fp.close()
        raise RedirectRefused(req.full_url, code, newurl)


OPENER = urllib.request.build_opener(_Refuse)
