"""Minimal Telegram Bot API client."""
import json
import logging
import time
import urllib.error
import urllib.request

log = logging.getLogger('ratingguard.telegram')


class Redact(logging.Filter):
    """Keep tokens out of every log line (the Telegram token is part of the API URL)."""
    def __init__(self, secrets):
        super().__init__()
        self.secrets = [s for s in secrets if s]

    def filter(self, record):
        msg = record.getMessage()
        if any(s in msg for s in self.secrets):
            for s in self.secrets:
                msg = msg.replace(s, '<redacted>')
            record.msg, record.args = msg, ()
        return True


class Telegram:
    def __init__(self, token):
        self.base = f'https://api.telegram.org/bot{token}/'

    def call(self, method, http_timeout=20, tries=3, **params):
        """Network errors (e.g. connection reset) are retried twice; API errors are not."""
        req = urllib.request.Request(self.base + method, data=json.dumps(params).encode(),
                                     headers={'Content-Type': 'application/json'})
        for attempt in range(tries):
            try:
                with urllib.request.urlopen(req, timeout=http_timeout) as r:
                    body = json.loads(r.read())
                break
            except urllib.error.HTTPError as e:
                body = json.loads(e.read() or b'{}')
                raise RuntimeError(f'Telegram {method}: {e.code} {body.get("description")}') from None
            except (urllib.error.URLError, OSError) as e:
                if attempt + 1 < tries:
                    log.info('Telegram %s: %s, retrying', method, getattr(e, 'reason', e))
                    time.sleep(2 * (attempt + 1))
                    continue
                raise RuntimeError(f'Telegram {method}: {type(e).__name__} {getattr(e, "reason", e)}') from None
        if not body.get('ok'):
            raise RuntimeError(f'Telegram {method}: {body.get("description")}')
        return body['result']

    def send(self, chat_id, text, buttons=None):
        params = {'chat_id': chat_id, 'text': text[:4000], 'disable_web_page_preview': True}
        if buttons:
            params['reply_markup'] = {'inline_keyboard': buttons}
        return self.call('sendMessage', **params)

    def edit(self, chat_id, message_id, text, buttons=None):
        try:
            self.call('editMessageText', chat_id=chat_id, message_id=message_id, text=text[:4000],
                      disable_web_page_preview=True, reply_markup={'inline_keyboard': buttons or []})
        except RuntimeError as e:
            log.warning('edit failed: %s', e)
