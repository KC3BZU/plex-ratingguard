"""ratingguard: screen Plex age ratings after each add or refresh, and hold the wrong ones.

Post-update screening, not a gate: a title Plex adds or re-rates is visible to kid profiles
with its new rating during the debounce, the checks, and any fail-open retry.

Flow:
- Plex's local event stream says which movies, shows and episodes it just added or refreshed;
  a sweep every SWEEP_HOURS catches anything the stream missed. Items are debounced
  (DEBOUNCE_SECONDS), then:
- Gate 0, rules (free): rating loosened since last seen; looser than Sonarr/Radarr's
  certification or Plex's upstream metadata; an episode looser than its show.
- Gate 1, a fast Claude model (LIGHT_MODEL): new or changed titles whose rating could be too
  permissive.
- Gate 2, a stronger Claude model (DEEP_MODEL): titles a kid profile would see (KID_RATINGS).
- A failed gate = hold: the stricter rating is written and locked (movies/shows also get the
  label ratingguard-held), and Telegram (optional) asks Allow original / Keep held.
  REPORT_ONLY=1 sends the same message without changing anything.
- Fail open: if the LLM is unavailable or the budget is spent, the item keeps its rating and is
  retried later; health's `screening` block shows what is waiting and why.
- Locked ratings are a person's decision: never touched, never checked.
- Health for an external monitor: HEALTH_FILE (default /data/health.json).
"""
import collections
import datetime
import hashlib
import json
import logging
import os
import re
import sys
import threading
import time
import uuid

import arr
import chat
import llm
import plex
import pricing
import providers
import ratings
import shadow
from store import Store, display_title
from telegram import Telegram, Redact

# ---------------------------------------------------------------- config

def secret(name, required=True):
    """A credential from, in order: the env var NAME, a file named by NAME_FILE, or
    /run/secrets/<name> (Docker/Compose secrets). Empty or missing -> None, or exit if required."""
    val = os.environ.get(name, '').strip()
    path = os.environ.get(name + '_FILE') or os.path.join(
        os.environ.get('SECRETS_DIR', '/run/secrets'), name.lower())
    if not val and os.path.isfile(path):
        with open(path) as f:
            val = f.read().strip()
    if not val and required:
        sys.exit(f'ratingguard: {name} is not set (env var {name}, {name}_FILE, or {path})')
    return val or None


def env_bool(k, default):
    return os.environ.get(k, default).strip().lower() in ('1', 'true', 'yes', 'on')


DATA = os.environ.get('DATA_DIR', '/data')
HEALTH = os.environ.get('HEALTH_FILE', os.path.join(DATA, 'health.json'))
HEARTBEAT = '/tmp/heartbeat'
PLEX_URL = os.environ.get('PLEX_URL', 'http://127.0.0.1:32400')
SONARR_URL = os.environ.get('SONARR_URL', '')   # optional; empty = skip the Sonarr comparison
RADARR_URL = os.environ.get('RADARR_URL', '')   # optional; empty = skip the Radarr comparison
REPORT_ONLY = env_bool('REPORT_ONLY', '1')
KID_RATINGS = {r.strip().upper() for r in os.environ.get('KID_RATINGS', 'TV-Y,TV-G,G').split(',') if r.strip()}
DEBOUNCE = int(os.environ.get('DEBOUNCE_SECONDS', '60'))
SWEEP_HOURS = float(os.environ.get('SWEEP_HOURS', '6'))
RETRY_MINUTES = int(os.environ.get('LLM_RETRY_MINUTES', '30'))
G1_MIN_CONFIDENCE = float(os.environ.get('GATE1_MIN_CONFIDENCE', '0.6'))
BACKFILL_BUDGET = float(os.environ.get('BACKFILL_BUDGET_USD', '4.00'))
# Kid-visible items waiting longer than this for a verdict = screening 'degraded' in health.
SCREENING_DEGRADED_MINUTES = float(os.environ.get('SCREENING_DEGRADED_MINUTES', '15'))
STRAY_RECHECK = 300           # first pass: how often to requeue reviews nothing else will retry
EPISODE_BATCH = 25            # episodes per LLM review; every one is in the prompt
STREAM_GRACE = 300            # event stream down this long = unhealthy
LABEL = 'ratingguard-held'
PROPOSAL_TTL = 7 * 86400   # an untapped chat proposal older than this asks for a fresh look
ALLOWED_LABEL = 'ratingguard-allowed'   # added when a parent allows a title onto kid profiles


def digest(obj):
    return hashlib.sha256(json.dumps(obj, sort_keys=True, default=str).encode()).hexdigest()[:16]


# The settings a review ran under. A change re-reviews a kid-visible title the next time it is
# touched (event, or the sweep seeing it updated), not the whole library at once.
POLICY = digest({'kid_ratings': sorted(KID_RATINGS), 'kid_ages': llm.KID_AGES,
                 'light': llm.LIGHT_MODEL, 'deep': llm.DEEP_MODEL, 'deep_effort': llm.DEEP_EFFORT,
                 'gate1_min_confidence': G1_MIN_CONFIDENCE,
                 **({} if llm.ROLE_PROVIDERS['light'] == llm.ROLE_PROVIDERS['deep'] == 'anthropic'
                    and llm.DEEP_SEARCH else
                    {'providers': llm.ROLE_PROVIDERS, 'deep_search': llm.DEEP_SEARCH})})
PLEX_TOKEN_HELP = ('Plex token rejected (401): get a new one with '
                   '`docker compose run --rm ratingguard plex-login` and update PLEX_TOKEN')

# Telegram user IDs that get alerts and may press the buttons: "id:Name,id:Name" (name optional).
USERS = {}
for part in os.environ.get('TELEGRAM_ALLOWED_USERS', '').replace(' ', '').split(','):
    if part:
        uid, _, name = part.partition(':')
        USERS[int(uid)] = name or uid
# Who may top up today's budget with /budget +N: TELEGRAM_ADMIN_USERS ("id,id"; ":Name" is
# ignored), else the first allowlisted user. An admin must also be in TELEGRAM_ALLOWED_USERS.
ADMINS = {int(p.partition(':')[0]) for p in
          os.environ.get('TELEGRAM_ADMIN_USERS', '').replace(' ', '').split(',') if p}
if not ADMINS and USERS:
    ADMINS = {next(iter(USERS))}
# Heads-up to admins once a day when a budget is this far used; 0 = off.
BUDGET_WARN_PERCENT = float(os.environ.get('BUDGET_WARN_PERCENT', '80'))
BUDGET_BUTTONS = (1, 2)   # top-up buttons, USD
BUDGET_USAGE = ('/budget shows today\'s spend. Admins can add to today\'s cap: /budget +2 '
                '(checks) or /budget chat +1 (chat).')

logging.basicConfig(level=logging.INFO, format='%(asctime)s %(levelname)s %(name)s %(message)s')
log = logging.getLogger('ratingguard')


def audit(**rec):
    rec = {'ts': datetime.datetime.now().astimezone().isoformat(timespec='seconds'), **rec}
    with open(os.path.join(DATA, 'audit.jsonl'), 'a') as f:
        f.write(json.dumps(rec) + '\n')
    log.info('AUDIT %s', rec)


def is_locked(it):
    return any(f.get('name') == 'contentRating' and f.get('locked') for f in it.get('Field') or [])


def kid_visible(rating):
    return bool(rating) and rating.strip().upper() in KID_RATINGS


def same_rating(a, b):
    return (a or '').strip().upper() == (b or '').strip().upper()


def tightens(it, target):
    """Writing `target` on `it` (as Plex has it now) hides it from kid profiles and raises its
    rating: a rating of its own system, outside KID_RATINGS, older than the current one."""
    t = (target or '').strip().upper()
    cur = ratings.age(it.get('contentRating'))
    return (t in ratings.ladder(it['type']) and not kid_visible(t)
            and cur is not None and ratings.AGES[t] > cur)


def safe_target(it, candidates, prior=None, walk=True):
    """The one check for every hold target (rules, model checks, Hold now). The strictest of
    the candidates and the prior rating is the wish, so a hold never undoes a stricter rating
    seen before. If that wish doesn't tighten (see tightens), walk=True goes up the item's
    ladder from PG / TV-PG (the Y7 tiers are labelled for children) to the first rating at
    least as strict that does. None = nothing fits: write nothing, the caller records a finding."""
    known = [c.strip().upper() for c in list(candidates) + [prior] if ratings.age(c) is not None]
    need = -1
    if known:
        best = max(known, key=ratings.age)
        if tightens(it, best):
            return best
        need = ratings.age(best)
    if not walk:
        return None
    lad = ratings.ladder(it['type'])
    for r in lad[lad.index('PG' if it['type'] == 'movie' else 'TV-PG'):]:
        if ratings.AGES[r] >= need and tightens(it, r):
            return r
    return None


def spent_so_far(checker):
    led = getattr(checker, 'ledger', None)
    return led.spent if led else 0.0


Decision = collections.namedtuple('Decision', 'verdict target reason gate')


def screen(checker, it, sub):
    """What the model checks decide for one title (`it` as Plex has it, `sub` from
    Guard.subject), with no side effects, so the evaluation runs the same path. A hold's target
    is None when no rating fits (the caller records a finding). Raises llm.Unavailable."""
    v1 = checker.light(sub)
    exp = v1.get('expected_rating')
    # Held at the model's rating only if that hides it; otherwise (e.g. it expects a rating
    # that is in KID_RATINGS) a kid-visible title goes on to the deep check.
    tgt = safe_target(it, [exp], walk=False)
    if not v1.get('plausible') and tgt and float(v1.get('confidence') or 0) >= G1_MIN_CONFIDENCE:
        return Decision('hold', tgt, f"Quick check: {v1.get('reason')} (expects {exp})", 'light')
    if kid_visible(it.get('contentRating')):
        v2 = checker.deep(sub)
        if v2['verdict'] == 'hold':
            return Decision('hold', safe_target(it, [v2.get('suitable_rating')]),
                            f"Deep review: {v2.get('reason')}", 'deep')
        return Decision('allow', None, v2.get('reason'), 'deep')
    return Decision('allow', None, v1.get('reason'), 'light')


def inputs_changed(old, new):
    """Whether review inputs changed (fingerprints from Guard.fingerprint). A source with no
    rating now is ignored: Sonarr, Radarr or Plex's metadata service being unreachable reads as
    no rating, and must not cost a review each time it flaps."""
    try:
        old, new = json.loads(old), json.loads(new)
    except (TypeError, ValueError):
        return True
    return old.get('text') != new.get('text') or any(
        old.get('ratings', {}).get(k) != v for k, v in new.get('ratings', {}).items())


def unscreened(old, rating):
    """True if this item's last review didn't finish at its current rating."""
    return old is None or old['coverage'] is None or old['screened'] != rating


def startup_roles():
    """{role: provider} from the settings, after the checks that would otherwise only fail on
    the first title: unknown or unreachable-by-design settings, Claude defaults left for another
    provider, models the budgets can't price, and local models that don't call tools."""
    models = {'light': ('LIGHT_MODEL', llm.LIGHT_MODEL), 'deep': ('DEEP_MODEL', llm.DEEP_MODEL),
              'chat': ('CHAT_MODEL', chat.CHAT_MODEL)}
    try:
        roles = llm.build_providers(lambda n: secret(n, required=False))
        problems = llm.check_models(roles, models)
        prices = pricing.Prices(free={p.name for p in roles.values() if providers.free(p)})
        missing = llm.unpriced([(roles[r].name, m) for r, (_, m) in models.items()], prices)
    except ValueError as e:   # a bad provider setting or a malformed MODEL_PRICES
        sys.exit(f'ratingguard: {e}')
    if problems:
        sys.exit('ratingguard: ' + '; '.join(problems))
    if missing:
        sys.exit(f"ratingguard: no price for {', '.join(missing)}, so the daily budgets can't "
                 'be enforced. Set MODEL_PRICES, e.g. MODEL_PRICES="model=1.25/10" (USD per '
                 'million input/output tokens), or "model=ceiling" to count it at the highest '
                 'known rate.')
    problems = llm.check_tools(roles, {r: m for r, (_, m) in models.items()})
    if problems:
        sys.exit('ratingguard: ' + '; '.join(problems))
    return roles


def startup_shadow(roles):
    """The shadow Checker (#33), or None: refused like the trusted settings when it can't run
    or its budget can't be enforced."""
    try:
        sc = shadow.build(roles, lambda n: secret(n, required=False), os.path.join(DATA, 'shadow'))
        if sc is None:
            return None
        missing = llm.unpriced(shadow.pairs(sc), sc.ledger.prices)
    except ValueError as e:
        sys.exit(f'ratingguard: shadow mode: {e}')
    if missing:
        sys.exit(f"ratingguard: shadow mode: no price for {', '.join(missing)}, so "
                 'SHADOW_DAILY_BUDGET_USD can\'t be enforced. Set MODEL_PRICES.')
    if shadow.DEEP:
        problems = llm.check_tools({'deep': sc.roles['deep'], 'chat': sc.roles['deep']},
                                   {'deep': shadow.DEEP, 'chat': shadow.DEEP})
        if problems:
            sys.exit('ratingguard: shadow mode: ' + problems[0])
    log.info('shadow mode on: %s (budget $%.2f/day, %g days)', shadow.candidate(),
             shadow.BUDGET, shadow.DAYS)
    return sc


# ---------------------------------------------------------------- the guard

class Guard:
    def __init__(self):
        self.plex = plex.Plex(PLEX_URL, secret('PLEX_TOKEN'), client_id())
        self.sonarr = arr.Arr(SONARR_URL, secret('SONARR_API_KEY', required=bool(SONARR_URL)), 'series')
        self.radarr = arr.Arr(RADARR_URL, secret('RADARR_API_KEY', required=bool(RADARR_URL)), 'movie')
        roles = startup_roles()
        self.checker = llm.Checker(None, DATA, roles=roles)
        self.shadow = startup_shadow(roles)
        tok = secret('TELEGRAM_BOT_TOKEN', required=False)
        self.tg = Telegram(tok) if tok else None
        self.store = Store(os.path.join(DATA, 'ratingguard.db'))
        self.queue, self.qlock = {}, threading.Lock()
        self.stop = threading.Event()
        self.stream_ok_at = 0.0
        self.stream_error = None
        self.last_sweep_error = None
        self.backfilling = False
        self.sweeping = False
        self.tg_error = None
        self.kid_ratings = KID_RATINGS
        self.chat = chat.Chat(self)
        self.fps = {}     # rk -> review-input fingerprint for done() (set by process())
        self.budget_hit = False
        self.notice_lock = threading.Lock()
        for rk in self.store.pending_hold_rks():   # a hold a restart interrupted: resume it
            self.enqueue(rk, delay=0)

    # ---- queueing

    def enqueue(self, rk, delay=DEBOUNCE):
        with self.qlock:
            due = time.time() + delay
            self.queue[rk] = max(self.queue.get(rk, 0), due) if delay else min(self.queue.get(rk, due), due)

    def take_due(self, limit=100):
        now = time.time()
        with self.qlock:
            due = sorted((t, rk) for rk, t in self.queue.items() if t <= now)[:limit]
            due = [rk for _, rk in due]
            for rk in due:
                del self.queue[rk]
        return due

    # ---- event stream

    def listen(self):
        backoff = 5
        while not self.stop.is_set():
            try:
                for ev in self.plex.events(self.stop):
                    self.stream_ok_at, self.stream_error, backoff = time.time(), None, 5
                    if ev:
                        rk, kind = ev
                        log.info('event %s %s', kind, rk)
                        self.enqueue(rk)
                self.stream_error = 'event stream closed'
            except Exception as e:
                self.stream_error = f'event stream: {type(e).__name__}: {e}'
                if getattr(e, 'code', None) == 401:
                    self.stream_error = PLEX_TOKEN_HELP
                log.warning('%s', self.stream_error)
            self.stop.wait(backoff)
            backoff = min(backoff * 2, 120)

    # ---- sweep (safety net, and the first-run backfill)

    def sweep(self):
        self.sweeping = True
        try:
            return self._sweep()
        finally:
            self.sweeping = False

    def _sweep(self):
        first = not self.store.meta('backfill_done')
        if first:
            self.backfilling = True
            used = self.sync_allowance()
            log.info('first pass over the whole library (one-time allowance $%.2f, $%.2f used)',
                     BACKFILL_BUDGET, used)
        n = 0
        for sec, kind in self.plex.sections():
            for type_no in ((1,) if kind == 'movie' else (2, 4)):
                for it in self.plex.all_items(sec, type_no):
                    old = self.store.item(it['ratingKey'])
                    rating = it.get('contentRating') or None
                    if (old is None or (it.get('updatedAt') or 0) > (old['updated_at'] or 0)
                            or rating != old['rating'] or unscreened(old, rating)):
                        self.enqueue(it['ratingKey'], delay=0 if first else 5)
                        n += 1
        log.info('sweep queued %d item(s)', n)
        return n

    def probe_credentials(self):
        """Anthropic key + Telegram token checks; a rejected credential is a named health problem."""
        self.checker.probe()
        if not self.tg:
            return
        try:
            self.tg.call('getMe')
            self.tg_error = None
        except RuntimeError as e:
            if ' 401 ' in str(e) or ' 404 ' in str(e):
                self.tg_error = ('Telegram bot token rejected: make a new one with @BotFather and '
                                 'update TELEGRAM_BOT_TOKEN')
            log.warning('telegram probe: %s', e)

    def sweeper(self):
        """Credentials checked hourly; library swept every SWEEP_HOURS (10 min after a failure)."""
        next_sweep = 0.0
        while not self.stop.is_set():
            self.probe_credentials()
            self.shadow_over()
            if time.time() >= next_sweep:
                try:
                    self.sweep()
                    self.last_sweep_error = None
                    next_sweep = time.time() + SWEEP_HOURS * 3600
                except Exception as e:
                    self.last_sweep_error = f'sweep: {type(e).__name__}: {e}'
                    if getattr(e, 'code', None) == 401:
                        self.last_sweep_error = PLEX_TOKEN_HELP
                    log.exception('sweep failed')
                    next_sweep = time.time() + 600
            self.stop.wait(min(3600, max(60, next_sweep - time.time())))

    # ---- worker

    def worker(self):
        while not self.stop.is_set():
            open(HEARTBEAT, 'w').close()
            for rk in self.store.due_pending():
                self.enqueue(rk, delay=0)
            due = self.take_due()
            if due:
                try:
                    self.process(due)
                except Exception:
                    log.exception('processing %d item(s) failed; requeued', len(due))
                    for rk in due:
                        self.enqueue(rk, delay=300)
                if self.backfilling:
                    self.sync_allowance()
            elif self.backfilling and not self.queue and not self.sweeping:
                self.finish_first_pass()
            self.budget_watch()
            self.write_health()
            self.stop.wait(5)

    # ---- the first pass (#9)

    def sync_allowance(self):
        """The first pass may spend BACKFILL_BUDGET_USD on top of the daily budget, once. What it
        has used (check spend over the daily budget, per day) is kept in meta, so neither a
        restart nor a new day grants it again. Sets checker.extra_budget; returns USD used."""
        try:
            rec = json.loads(self.store.meta('backfill_allowance') or '{}')
        except ValueError:
            rec = {}
        left = self.checker.ledger.remaining()   # rolls the ledger over to today first
        day = self.checker.ledger.today
        used, today = float(rec.get('used', 0)), float(rec.get('today', 0))
        if rec.get('day') != day:
            used, today = used + today, 0.0
        today = max(today, -left, 0.0)
        new = {'used': round(used, 6), 'day': day, 'today': round(today, 6)}
        if new != rec:
            self.store.set_meta('backfill_allowance', json.dumps(new))
        self.checker.extra_budget = max(0.0, BACKFILL_BUDGET - used) if self.backfilling else 0.0
        return used + today

    def finish_first_pass(self):
        """Called when the queue is empty and no sweep is running. The pass ends only when no
        review is outstanding in the database: a retry (provider error, spent budget) or a
        review that didn't finish. Reviews nothing else will retry are requeued now and then."""
        waiting = self.store.unverdicted()
        if not waiting:
            self.sync_allowance()
            self.backfilling = False
            self.checker.extra_budget = 0
            self.store.set_meta('backfill_done', int(time.time()))
            log.info('first pass finished')
            self.notify('ratingguard finished its first pass over the library. '
                        + ('Report-only mode: nothing was changed.' if REPORT_ONLY else ''))
            return True
        now = time.time()
        if now - getattr(self, '_strays_at', 0) >= STRAY_RECHECK:
            self._strays_at = now
            for r in waiting:
                if r['retrying']:
                    continue          # comes back when its retry is due
                try:
                    it = self.plex.item(r['rk'])
                except Exception as e:
                    log.warning('first pass: checking %s: %s', r['rk'], e)
                    break
                if it is None:
                    self.store.forget_item(r['rk'])
                else:
                    self.enqueue(r['rk'], delay=0)
        return False

    def process(self, rks):
        self.resume_holds()
        unwritten = set(self.store.pending_hold_rks())   # a hold still owes these a Plex write
        self.fps = {}     # rk -> fingerprint of its review inputs, recorded by done()
        self.budget_hit = False   # set by llm_check when a check is deferred for budget
        shows = {}

        def show_of(it):
            srk = it.get('grandparentRatingKey')
            if srk and srk not in shows:
                shows[srk] = self.plex.item(srk)
            return shows.get(srk)

        llm_groups = {}   # key -> list of (item, evidence)
        rule_groups = {}  # key -> (target, [items], [problems])
        for rk in rks:
            open(HEARTBEAT, 'w').close()
            if rk in unwritten:
                continue          # stays owed; its hold is retried (see resume_holds)
            it = self.plex.item(rk)
            if not it or it.get('type') not in ('movie', 'show', 'episode'):
                self.store.drop_pending(rk)
                continue
            old = self.store.item(rk)
            rating = it.get('contentRating') or None
            locked = is_locked(it)
            if locked:
                self.store.save_item(it, rating, True)
                self.done([it], 'skip')
                self.store.resolve_findings(rk)   # a person decided
                continue
            ev = self.evidence(it, show_of(it) if it['type'] == 'episode' else None)
            problems = self.rules(it, rating, old, ev)
            retry = self.store.one('select 1 from pending where rk=?', rk) is not None
            # Owed before the baseline moves: save_item leaves screened/coverage alone, so an
            # exception from here on leaves the item unscreened and the retry still reviews it.
            owed = unscreened(old, rating) or retry
            fp = self.fps[rk] = self.fingerprint(it, ev, show_of(it) if it['type'] == 'episode' else None)
            if old is not None and old['inputs'] is not None:
                # Same rating, but what a review would see (or, for a title kids can see, the
                # settings it ran under) changed since the last one: review it again.
                if inputs_changed(old['inputs'], fp) or (old['policy'] != POLICY and kid_visible(rating)):
                    if not owed:
                        log.info('review inputs changed for %s: screening again', display_title(it))
                    owed = True
            elif old is not None and not owed:
                self.store.set_fingerprint(rk, fp, POLICY)   # reviewed before fingerprints: baseline
            self.store.save_item(it, rating, False)
            if not kid_visible(rating):
                self.store.resolve_findings(rk)
            if problems:
                # The prior rating counts too: a TV-14 show that Plex flips to TV-Y, with Sonarr
                # saying TV-G, goes back to TV-14, not to a TV-G that kids can still see.
                prior = None if old is None else old['screened'] if old['rating'] == rating else old['rating']
                target = safe_target(it, [ev['strictest']], prior=prior)
                key = (('ep', it.get('grandparentRatingKey'), it.get('parentIndex'), target)
                       if it['type'] == 'episode' else ('title', rk))
                g = rule_groups.setdefault(key, (target, [], []))
                g[1].append(it)
                g[2].extend(x for x in problems if x not in g[2])
                continue
            if not owed:
                continue
            a = ratings.age(rating)
            if a is None or a >= 17:
                # Unknown ratings aren't shown to kid profiles; TV-MA/R can't be too loose.
                self.done([it], 'skip')
                continue
            if ev.get('show_locked'):
                self.done([it], 'skip')
                continue          # approved show: no LLM check for its episodes
            if it['type'] == 'episode':
                if self.backfilling:
                    # First pass: episodes get the rules only; their show gets the LLM with a
                    # sample of episodes. Recorded as 'sample', not 'full', so it stays visible
                    # as partial coverage; a later rating change gets a full review.
                    self.done([it], 'sample')
                    continue
                key = ('ep', it.get('grandparentRatingKey'), it.get('parentIndex'), rating)
            else:
                key = ('title', rk)
            llm_groups.setdefault(key, []).append((it, ev))

        for target, items, problems in rule_groups.values():
            if self.hold(items, target, '; '.join(problems), 'rules'):
                self.done(items, 'rules')

        for key, members in llm_groups.items():
            show = show_of(members[0][0]) if key[0] == 'ep' else None
            # Bounded batches: a verdict only ever covers episodes the model was shown.
            for i in range(0, len(members), EPISODE_BATCH):
                self.llm_check(members[i:i + EPISODE_BATCH], show)
        if self.budget_hit:
            self.checks_budget_spent()   # after the batch, so the count includes all of it

    # ---- evidence + rules

    def evidence(self, it, show):
        ids_src = show if it['type'] == 'episode' and show else it
        show_rating = (show or {}).get('contentRating') if it['type'] == 'episode' else None
        if it['type'] == 'episode' and show and is_locked(show):
            # A person set (or approved) the show's rating: that is the allow-list. Its episodes
            # are judged against the show alone, not Sonarr or Plex's metadata service.
            return {'arr': None, 'arr_name': 'sonarr', 'upstream': None, 'show_rating': show_rating,
                    'strictest': show_rating if ratings.age(show_rating) is not None else None,
                    'show_locked': True}
        ids = arr.guid_ids(ids_src)
        app = self.radarr if it['type'] == 'movie' else self.sonarr
        cert = app.certification(ids)
        up = self.plex.upstream_rating(it.get('guid'))
        strictest = None
        for r in (cert, up, show_rating):
            if ratings.age(r) is not None:
                strictest = ratings.stricter(strictest, r) if strictest else r
        return {'arr': cert, 'arr_name': 'radarr' if it['type'] == 'movie' else 'sonarr',
                'upstream': up, 'show_rating': show_rating, 'strictest': strictest}

    def rules(self, it, rating, old, ev):
        p = []
        # If an interrupted run already advanced the baseline, compare with what was screened.
        prev = None if old is None else old['screened'] if old['rating'] == rating else old['rating']
        if prev and ratings.looser(rating, prev):
            p.append(f"rating loosened from {prev} to {rating}")
        if ratings.looser(rating, ev['arr']):
            p.append(f"{ev['arr_name'].capitalize()} says {ev['arr']}")
        if ratings.looser(rating, ev['upstream']):
            p.append(f"Plex's metadata service says {ev['upstream']}")
        if ratings.looser(rating, ev['show_rating']):
            p.append(f"the show is rated {ev['show_rating']}")
        return p

    # ---- LLM gates

    def subject(self, members, show, sample=True):
        it, ev = members[0]
        rating = it.get('contentRating')
        srcs = {'plex': rating, ev['arr_name']: ev['arr'], 'plex_upstream': ev['upstream']}
        def meta(x):
            return {'title': x.get('title'), 'year': x.get('year'), 'studio': x.get('studio'),
                    'genres': [g['tag'] for g in x.get('Genre') or []],
                    'summary': (x.get('summary') or '')[:1500], 'tagline': x.get('tagline')}
        if it['type'] == 'episode':
            return {'kind': 'episodes', 'title': f"{it.get('grandparentTitle')} season {it.get('parentIndex')}",
                    'show': {**meta(show or {}), 'show_rating': ev['show_rating']},
                    'episodes': [{'episode': f"S{int(m.get('parentIndex') or 0):02d}E{int(m.get('index') or 0):02d}",
                                  'title': m.get('title'), 'summary': (m.get('summary') or '')[:600]}
                                 for m, _ in members],   # process() caps this at EPISODE_BATCH
                    'plex_rating': rating, 'ratings_by_source': srcs}
        sub = {'kind': it['type'], **meta(it), 'plex_rating': rating, 'ratings_by_source': srcs}
        if it['type'] == 'show' and sample:
            # Evidence for the show's own rating only: the verdict never clears these episodes
            # (they are reviewed on their own, or marked 'sample' during the first pass).
            eps = self.plex.children(it['ratingKey'])
            sub['sample_episodes'] = [{'title': e.get('title'), 'summary': (e.get('summary') or '')[:300]}
                                      for e in eps[:15]]
            sub['episodes_in_show'] = len(eps)
        return sub

    def llm_check(self, members, show):
        items = [m for m, _ in members]
        rating = items[0].get('contentRating')
        sub = self.subject(members, show)
        name = sub['title']
        sc = getattr(self, 'shadow', None)
        rec = llm.Recording(self.checker)
        spent = spent_so_far(self.checker)
        try:
            d = screen(rec, items[0], sub)
        except llm.Unavailable as e:
            log.warning('LLM unavailable for %s: %s (fail open, retry in %d min)', name, e, RETRY_MINUTES)
            for i in items:
                self.store.add_pending(i['ratingKey'], str(e)[:300], RETRY_MINUTES * 60)
            if isinstance(e, llm.BudgetSpent):
                self.budget_hit = True
            return
        cost = max(0.0, spent_so_far(self.checker) - spent)
        as_seen = dict(items[0])   # the shadow judges the title as the trusted model saw it
        self.record_check(items, sub, d, cost, rec)
        if d.verdict == 'hold':
            settled = self.hold(items, d.target, d.reason, d.gate)
        else:
            if d.gate == 'deep':
                audit(action='allow', gate='deep', title=name, rating=rating,
                      reason=d.reason, items=[i['ratingKey'] for i in items])
            settled = True
        if settled:
            self.done(items)
        # else: Plex writes pending, still owed, resumed later
        if sc:
            # After the real decision has acted: the candidate never delays or changes it.
            shadow.run(self.store, sc, screen, as_seen, sub, d, cost, rec.answers, name)
            self.shadow_over()

    def record_check(self, items, sub, d, cost, rec):
        """Keep what the models were shown and answered for this title (store.checks). It only
        records: a failure here is logged and never touches screening."""
        try:
            roles = getattr(self.checker, 'roles', {})
            cols = {}
            for gate in ('light', 'deep'):
                if gate in rec.answers:
                    p = roles.get(gate)
                    model = getattr(self.checker, 'model', None)
                    cols.update({f'{gate}_provider': getattr(p, 'name', None),
                                 f'{gate}_model': model(gate) if model else None,
                                 gate: rec.answers[gate], f'{gate}_ms': rec.ms.get(gate)})
            it = items[0]
            self.store.add_check(rk=it['ratingKey'], rks=[i['ratingKey'] for i in items],
                                 title=sub.get('title'), type=it.get('type'),
                                 plex_rating=it.get('contentRating'), subject=sub, policy=POLICY,
                                 verdict=d.verdict, gate=d.gate, target=d.target,
                                 usd=round(cost, 5), **cols)
        except Exception:
            log.exception('could not record the check for %s', sub.get('title'))

    def done(self, items, coverage='full'):
        for i in items:
            fp = self.fps.get(i['ratingKey'])
            self.store.drop_pending(i['ratingKey'])
            self.store.mark_screened(i['ratingKey'], i.get('contentRating') or None, coverage,
                                     fp, POLICY if fp else None)

    def fingerprint(self, it, ev, show):
        """What a review of this one item would be shown, built like subject() from what
        process() already fetched (a show's sample episodes are left out: no extra Plex call).
        The text is hashed; the ratings by source are kept as they are (see inputs_changed)."""
        sub = self.subject([(it, ev)], show, sample=False)
        srcs = sub.pop('ratings_by_source')
        return json.dumps({'text': digest(sub), 'ratings': {k: v for k, v in srcs.items() if v}},
                          sort_keys=True)

    # ---- holds

    def hold(self, items, target, reason, gate):
        """Hide `items` at `target`. True once settled (held, noted, reported, or nothing to
        do); False while Plex writes are still pending: the items stay owed for screening and
        the worker resumes the hold (see apply_hold), so callers mark them done only on True."""
        if not kid_visible(items[0].get('contentRating')):
            # Too loose, but no kid profile can see it either way (e.g. TV-14 that should be
            # TV-MA): note it, change nothing, send nothing. Widen KID_RATINGS to act on these.
            audit(action='noted', gate=gate, title=display_title(items[0]),
                  rating=items[0].get('contentRating'), target=target, reason=reason,
                  items=[i['ratingKey'] for i in items])
            return True
        if target is None:
            self.finding(items, reason, gate)
            return True
        if not REPORT_ONLY:
            # Skip anything a hold earlier in this batch (e.g. its show's) already locked.
            fresh = [self.plex.item(i['ratingKey']) for i in items]
            items = [f for f in fresh if f and not is_locked(f)]
        # Each item on its own (current) rating: the target must still hide it and tighten it.
        items = [i for i in items if safe_target(i, [target], walk=False)]
        if not items:
            return True
        first = items[0]
        title = self.hold_title(items)
        extra = []
        if first['type'] == 'show':
            # A held show takes its kid-rated episodes with it (they can surface in "recently added").
            extra = [e for e in self.plex.children(first['ratingKey'])
                     if not is_locked(e) and safe_target(e, [target], walk=False)]
        originals = {i['ratingKey']: i.get('contentRating') for i in items + extra}
        if REPORT_ONLY:
            if self.already_reported(originals, target):
                log.info('would-hold %s already reported', title)
                return True
            hid = self.store.add_hold(title, gate, reason, target, originals, 'would-hold')
            audit(action='would-hold', hold=hid, gate=gate, title=title,
                  rating=first.get('contentRating'), target=target, reason=reason,
                  items=list(originals))
            self.notify(*self.would_hold_message(self.store.hold(hid)), hid=hid)
            return True
        # Intent first (every item, its rating now, the target), then the writes.
        hid = self.store.start_hold(title, gate, reason, target, originals)
        return self.apply_hold(hid)

    def resume_holds(self):
        """Finish holds a Plex error or a restart interrupted, before anything else is screened."""
        for h in self.store.applying_holds():
            self.apply_hold(h['id'])

    def apply_hold(self, hid):
        """Write the hold's outstanding items, each re-read and re-checked first. Safe to repeat:
        an item already written is never written again. True when the hold is finished."""
        h = self.store.hold(hid)
        if not h or h['state'] != 'applying':
            return True
        target = h['target']
        try:
            for row in self.store.hold_items(hid):
                if row['applied'] or row['skipped']:
                    continue
                open(HEARTBEAT, 'w').close()
                rk = row['rk']
                full = self.plex.item(rk)
                if not full:
                    self.store.set_hold_item(hid, rk, skipped='gone')
                elif is_locked(full) and same_rating(full.get('contentRating'), target):
                    # Plex already has it held (a write that landed just before a crash).
                    self.store.save_item(full, target, True)
                    self.store.set_hold_item(hid, rk, applied=1)
                elif is_locked(full):
                    self.store.set_hold_item(hid, rk, skipped='locked')   # a person decided
                elif not safe_target(full, [target], walk=False):
                    self.store.set_hold_item(hid, rk, skipped='changed')  # target no longer hides it
                else:
                    self.plex.set_rating(full, target, add_label=LABEL)
                    self.store.save_item(full, target, True)
                    self.store.set_hold_item(hid, rk, applied=1,
                                             original=full.get('contentRating') or None)
        except Exception as e:
            left = self.store.pending_hold_rks(hid)
            log.warning('hold %s (%s): %d Plex write(s) left after %s: %s; retrying',
                        hid, h['title'], len(left), type(e).__name__, e)
            for rk in left:
                self.enqueue(rk, delay=300)
            return False
        self.finish_hold(h)
        return True

    def finish_hold(self, h):
        """All writes are reconciled: report what Plex confirmed, once."""
        rows = self.store.hold_items(h['id'])
        done = [r for r in rows if r['applied']]
        originals = {r['rk']: r['original'] for r in done}
        cov = 'rules' if h['gate'] == 'rules' else 'full'
        for r in done:
            self.store.mark_screened(r['rk'], h['target'], cov)
        for r in rows:
            if not r['applied']:
                self.enqueue(r['rk'])   # locked or changed meanwhile: looked at again on its own
        first = self.plex.item(done[0]['rk']) if done else None
        title = self.hold_title([first] * len(done)) if first else h['title']
        if not self.store.finish_hold(h['id'], 'held' if done else 'skipped', title, originals):
            return            # finished by an earlier call: already reported
        skipped = len(rows) - len(done)
        audit(action='held' if done else 'hold-skipped', hold=h['id'], gate=h['gate'], title=title,
              target=h['target'], reason=h['reason'], items=list(originals), skipped=skipped)
        if not done:
            return
        was = done[0]['original']
        what = 'it' if len(done) == 1 else f'{len(done)} items'
        text = (f'🛑 Held from the kids profile: {title}\n'
                f'Plex had it as {was}; I changed {what} to {h["target"]} and locked '
                f'{"it" if len(done) == 1 else "them"}.\nWhy: {h["reason"]}'
                + (f'\n{skipped} item(s) left alone: locked or changed in Plex meanwhile.'
                   if skipped else ''))
        self.notify(text, [[{'text': f'↩️ Allow original ({was})', 'callback_data': f'allow:{h["id"]}'},
                            {'text': '✋ Keep held', 'callback_data': f'keep:{h["id"]}'}]], hid=h['id'])

    def hold_title(self, items):
        first = items[0]
        return (f"{first.get('grandparentTitle')} season {first.get('parentIndex')} "
                f"({len(items)} episode{'s' if len(items) != 1 else ''})"
                if first['type'] == 'episode' else display_title(first))

    def finding(self, items, reason, gate):
        """Too loose, kid-visible, and no rating of its system both raises it and is outside
        KID_RATINGS: write nothing, ask a parent. Shown in health until the item is locked or
        no longer kid-visible."""
        originals = {i['ratingKey']: i.get('contentRating') for i in items}
        if self.already_reported(originals, None, state='no-target'):
            return
        title, was = self.hold_title(items), items[0].get('contentRating')
        hid = self.store.add_hold(title, gate, reason, None, originals, 'no-target')
        audit(action='no-target', hold=hid, gate=gate, title=title, rating=was, reason=reason,
              items=list(originals))
        self.notify(f'⚠️ Needs you: {title}\nRated {was}, which kid profiles show.\nWhy: {reason}\n\n'
                    f'No rating stricter than {was} is outside KID_RATINGS '
                    f"({', '.join(sorted(KID_RATINGS))}), so nothing was changed. Set and lock its "
                    'rating in Plex, or narrow KID_RATINGS.', hid=hid)

    def would_hold_message(self, h):
        was = next(iter(json.loads(h['originals']).values()), None)
        text = (f"🧪 Report-only: would hold {h['title']}\n"
                f"Rated {was} in Plex; would change it to {h['target']}.\nWhy: {h['reason']}\n\n"
                'Nothing was changed. Allow keeps it as is for good (locks the rating, which '
                'ratingguard treats as your decision).')
        return text, [[{'text': f'✅ Allow as is (lock {was})', 'callback_data': f'ok:{h["id"]}'},
                       {'text': f"✋ Hold now ({h['target']})", 'callback_data': f'hold:{h["id"]}'}]]

    def review(self, chat_id):
        """Re-send undecided report-only findings that a kid profile can still see, with buttons."""
        todo = []
        for h in self.store.q("select * from holds where state='would-hold' order by ts"):
            first = self.plex.item(next(iter(json.loads(h['originals'])), ''))
            if first and not is_locked(first) and kid_visible(first.get('contentRating')):
                todo.append(h)
        if not todo:
            return self.tg.send(chat_id, 'Nothing waiting for review.')
        self.tg.send(chat_id, f"{len(todo)} finding{'s' if len(todo) != 1 else ''} waiting for you:")
        failed = 0
        for h in todo:   # one message each, so each keeps its own buttons
            text, buttons = self.would_hold_message(h)
            try:
                msg = self.tg.send(chat_id, text, buttons)
                self.store.set_hold(h['id'], chat_id=chat_id, message_id=msg['message_id'])
            except RuntimeError as e:
                log.warning('review: sending %s failed: %s', h['title'], e)
                failed += 1
        if failed:
            self.tg.send(chat_id, f'{failed} of them failed to send (Telegram network error). '
                                  'Send /review again for the rest.')

    def proposal_message(self, p, it=None):
        was = p['old_rating'] or 'no rating'
        kid = ('kid profiles would see it' if kid_visible(p['new_rating'])
               else 'kid profiles would not see it')
        eps = ''
        if it and it['type'] == 'show':
            change, locked = self.proposal_episodes(it, p['new_rating'])
            eps = f"\nEpisodes: {len(change)} would change too" + (
                f", {len(locked)} with their own locked rating are left as they are" if locked else '')
        text = (f"✏️ Change {p['title']}: {was} → {p['new_rating']} (locked)\n"
                f"{p['note']}\nIf applied, {kid}.{eps}")
        return text, [[{'text': '✅ Apply', 'callback_data': f"apply:{p['id']}"},
                       {'text': '✖ Skip', 'callback_data': f"skip:{p['id']}"}]]

    @staticmethod
    def loosens(new, current):
        return ratings.looser(new, current) or ratings.age(current) is None

    def proposal_episodes(self, show, new):
        """Episodes a show-wide change would also set (those that would otherwise disagree), and
        the ones left alone because they carry their own lock (a separate decision)."""
        loosen = self.loosens(new, show.get('contentRating'))
        change, locked = [], []
        for e in self.plex.children(show['ratingKey']):
            er = e.get('contentRating')
            if (ratings.age(er) is None or ratings.age(er) > ratings.age(new)) if loosen \
                    else ratings.looser(er, new):
                (locked if is_locked(e) else change).append(e)
        return change, locked

    def proposal_changed(self, p, it):
        """Why Plex no longer matches what the parent was shown, or None."""
        if not it:
            return 'it is no longer in Plex'
        if not same_rating(it.get('contentRating'), p['old_rating']):
            return f"its rating is now {it.get('contentRating') or 'none'}"
        if is_locked(it) and p['old_locked'] == 0:
            return 'someone has locked its rating since'
        return None

    def apply_proposal(self, p):
        """Set and lock the rating; for a show, also episodes that would otherwise disagree,
        except separately locked ones. Returns (items changed, locked episodes skipped, why not):
        nothing is written when Plex no longer matches the proposal."""
        it = self.plex.item(p['rk'])
        why = self.proposal_changed(p, it)
        if why:
            return 0, 0, why
        new = p['new_rating']
        label = ALLOWED_LABEL if self.loosens(new, it.get('contentRating')) and kid_visible(new) else None
        change, locked = self.proposal_episodes(it, new) if it['type'] == 'show' else ([], [])
        self.plex.set_rating(it, new, add_label=label)
        self.store.save_item(it, new, True)
        for e in change:
            self.plex.set_rating(e, new)
            self.store.save_item(e, new, True)
        return 1 + len(change), len(locked), None

    def already_reported(self, originals, target, state='would-hold'):
        seen = set()
        for h in self.store.q('select originals from holds where state=? and target is ?', state, target):
            for rk, orig in json.loads(h['originals']).items():
                seen.add((rk, orig))
        return all((rk, orig) in seen for rk, orig in originals.items())

    def notify(self, text, buttons=None, hid=None):
        if not self.tg:
            log.info('NOTIFY %s', text.replace('\n', ' | '))
            return
        for uid in USERS:
            try:
                msg = self.tg.send(uid, text, buttons)
                if hid:
                    self.store.set_hold(hid, chat_id=uid, message_id=msg['message_id'])
            except Exception as e:
                log.warning('telegram send failed: %s', e)

    def on_callback(self, cq):
        uid = cq['from']['id']
        who = USERS.get(uid)
        answered = []

        def answer(t):
            # Telegram only accepts an answer within ~15 s and only once; never let it fail the action.
            if answered:
                return
            answered.append(t)
            try:
                self.tg.call('answerCallbackQuery', callback_query_id=cq['id'], text=t)
            except RuntimeError as e:
                log.info('answerCallbackQuery: %s', e)
        if not who:
            return answer('Not allowed.')
        # Buttons only count in an allowlisted user's private chat with the bot (ids are equal).
        if ((cq.get('message') or {}).get('chat') or {}).get('id') not in USERS:
            return answer('Not allowed here.')
        kind, _, hid = (cq.get('data') or '').partition(':')
        if kind == 'budget':
            return self.on_budget_button(cq, uid, hid, answer)
        if kind in ('apply', 'skip'):
            return self.on_proposal(cq, who, kind, hid, answer)
        h = self.store.hold(int(hid)) if hid.isdigit() else None
        if not h:
            return answer('Unknown hold.')
        when = datetime.datetime.now().strftime('%a %H:%M')
        msg = cq.get('message') or {}
        base = msg.get('text', '')
        if kind in ('ok', 'hold'):
            if h['state'] != 'would-hold':
                return answer(f"Already {h['state']}.")
            answer('Working on it…')   # a big show can take a while; the message updates when done
            n, stale, unsafe = 0, 0, 0
            for rk, orig in json.loads(h['originals']).items():
                it = self.plex.item(rk)
                if not it or is_locked(it):
                    continue          # someone already decided this one
                if not same_rating(it.get('contentRating'), orig):
                    stale += 1        # not what the parent was shown
                    continue
                if kind == 'hold' and not safe_target(it, [h['target']], walk=False):
                    unsafe += 1       # e.g. KID_RATINGS changed: the target would not hide it
                    continue
                if kind == 'ok':
                    self.plex.set_rating(it, it.get('contentRating') or '')
                    self.store.save_item(it, it.get('contentRating'), True)
                else:
                    self.plex.set_rating(it, h['target'], add_label=LABEL)
                    self.store.save_item(it, h['target'], True)
                n += 1
            skipped = ''.join([
                f'\n{stale} item(s) left alone: their rating changed since this was sent '
                '(/review shows them again if still visible).' if stale else '',
                f"\n{unsafe} item(s) left alone: {h['target']} would not hide them now; "
                'set their rating in Plex.' if unsafe else ''])
            if kind == 'ok':
                self.store.set_hold(h['id'], state='allowed', decided_by=who)
                audit(action='allow-as-is', hold=h['id'], by=who, title=h['title'], items=n, stale=stale)
                self.tg.edit(msg['chat']['id'], msg['message_id'],
                             base + f'\n\n✅ Allowed as is by {who}, {when}: rating locked on {n} '
                             'item(s). ratingguard will leave it alone, including new episodes of a show.'
                             + skipped)
                return answer('Allowed.')
            self.store.set_hold(h['id'], state='held', decided_by=who,
                                chat_id=msg['chat']['id'], message_id=msg['message_id'])
            audit(action='hold-now', hold=h['id'], by=who, title=h['title'], items=n,
                  stale=stale, unsafe=unsafe)
            was = next(iter(json.loads(h['originals']).values()), None)
            self.tg.edit(msg['chat']['id'], msg['message_id'],
                         base + f"\n\n🛑 Held by {who}, {when}: changed to {h['target']} and locked "
                         f'on {n} item(s).' + skipped,
                         [[{'text': f'↩️ Allow original ({was})', 'callback_data': f'allow:{h["id"]}'}]])
            return answer('Held.')
        if h['state'] != 'held':
            return answer(f"Already {h['state']}.")
        if kind == 'keep':
            self.store.set_hold(h['id'], state='kept', decided_by=who)
            audit(action='keep', hold=h['id'], by=who, title=h['title'])
            self.tg.edit(msg['chat']['id'], msg['message_id'], base + f'\n\n✋ Kept held by {who}, {when}.')
            return answer('Kept.')
        if kind == 'allow':
            n, skipped = 0, 0
            for rk, orig in json.loads(h['originals']).items():
                it = self.plex.item(rk)
                if not it:
                    continue
                if not same_rating(it.get('contentRating'), h['target']):
                    skipped += 1      # no longer our hold: a later decision stands
                    continue
                self.plex.set_rating(it, orig or '', remove_label=LABEL)   # stays locked
                self.store.save_item(it, orig, True)
                n += 1
            self.store.set_hold(h['id'], state='allowed', decided_by=who)
            audit(action='allow-original', hold=h['id'], by=who, title=h['title'], items=n, skipped=skipped)
            self.tg.edit(msg['chat']['id'], msg['message_id'],
                         base + f'\n\n↩️ Original rating restored (and locked) by {who}, {when}'
                         + (f' on {n} item(s); {skipped} left alone because their rating was '
                            f"changed after the hold." if skipped else '.'))
            return answer('Restored.')
        return answer('?')

    def on_proposal(self, cq, who, kind, pid, answer):
        p = self.store.proposal(int(pid)) if pid.isdigit() else None
        if not p:
            return answer('Unknown change.')
        if p['state'] != 'proposed':
            return answer(f"Already {p['state']}.")
        msg = cq.get('message') or {}
        if p['message_id'] and (msg.get('chat', {}).get('id'), msg.get('message_id')) != \
                (p['chat_id'], p['message_id']):
            return answer('This button belongs to another message.')
        base = msg.get('text', '')
        when = datetime.datetime.now().strftime('%a %H:%M')
        if kind == 'apply' and time.time() - (p['ts'] or 0) > PROPOSAL_TTL:
            self.store.set_proposal(p['id'], state='expired')
            self.tg.edit(msg['chat']['id'], msg['message_id'],
                         base + '\n\n⌛ Expired, nothing changed. Ask again for a fresh look.')
            return answer('Expired.')
        if kind == 'skip':
            self.store.set_proposal(p['id'], state='skipped', decided_by=who)
            self.tg.edit(msg['chat']['id'], msg['message_id'], base + f'\n\n✖ Skipped by {who}, {when}.')
            return answer('Skipped.')
        answer('Working on it…')
        n, kept, why = self.apply_proposal(p)
        if why:
            self.store.set_proposal(p['id'], state='stale', decided_by=who)
            audit(action='chat-stale', proposal=p['id'], by=who, title=p['title'], why=why)
            self.tg.edit(msg['chat']['id'], msg['message_id'],
                         base + f'\n\n⚠️ Not applied: {why}, so this is no longer the change you '
                         'were shown. Ask again for a fresh look.')
            return
        self.store.set_proposal(p['id'], state='applied', decided_by=who)
        audit(action='chat-apply', proposal=p['id'], by=who, title=p['title'],
              rating=p['old_rating'], target=p['new_rating'], items=n, locked_kept=kept)
        self.tg.edit(msg['chat']['id'], msg['message_id'],
                     base + f"\n\n✅ Applied by {who}, {when}: {p['new_rating']}, locked"
                     + (f' ({n} items incl. episodes)' if n > 1 else '')
                     + (f'; {kept} episode(s) with their own locked rating left as they were.'
                        if kept else '.'))

    def status_text(self):
        n, oldest, err = self.store.pending_stats()
        h = self.health()
        held = self.store.open_holds()
        would = self.store.q("select id from holds where state='would-hold'")
        sc, fp = h['screening'], h['first_pass']
        lines = [f"ratingguard: {'OK' if h['ok'] else 'UNHEALTHY'}"
                 f"{', screening delayed' if sc['state'] == 'degraded' else ''}"
                 f"{' (report-only)' if REPORT_ONLY else ''}",
                 f"Items tracked: {self.store.count_items()}",
                 f"Holds waiting for you: {len(held)}",
                 f"Report-only findings: {len(would)} (/review)",
                 f"Need a rating set by hand: {len(self.store.findings())}",
                 f"LLM retries pending: {n}",
                 f"Episodes covered only by their show's sample: {self.store.coverage_counts().get('sample', 0)}",
                 f"API spend today: ${self.checker.ledger.spent_today():.3f} "
                 f"(checks budget ${llm.DAILY_BUDGET:.2f}, chat ${self.checker.ledger.chat_spent:.3f} "
                 f"of ${llm.CHAT_BUDGET:.2f})"]
        if sc['waiting']:
            why = ', '.join(f'{k} {v}' for k, v in sorted(sc['by_reason'].items()))
            lines.append(f"{'⏳ ' if sc['state'] == 'degraded' else ''}Kid-visible items waiting for a "
                         f"verdict (still visible meanwhile): {sc['waiting']}, oldest "
                         f"{ago(sc['oldest_seconds'])} ({why})"
                         + (f"\n  last error: {sc['detail'][:150]}" if sc['detail'] else ''))
        else:
            lines.append('Kid-visible items waiting for a verdict: 0')
        if fp['state'] == 'done':
            lines.append('First pass: finished '
                         + datetime.datetime.fromtimestamp(fp['finished_at']).strftime('%Y-%m-%d'))
        else:
            lines.append(f"First pass: {fp['state']}, {fp['completed']} checked, {fp['deferred']} "
                         f"deferred, {fp['outstanding']} outstanding, {fp['queued']} queued "
                         f"(one-time allowance ${fp['allowance_used_usd']:.2f} of "
                         f"${fp['allowance_usd']:.2f} used)")
        lines += [f'⚠️ {p}' for p in h['problems']]
        return '\n'.join(lines)

    # ---- /budget: today's spend, an admin's top-up for today, and notices when a budget runs out

    def budget_text(self):
        b = self.checker.ledger.snapshot()
        sc = self.screening(self.store.unverdicted(), time.time())

        def line(name, spent, cap, topup):
            extra = f' + ${topup:.2f} top-up' if topup else ''
            return (f'{name}: ${spent:.3f} spent of ${cap:.2f}{extra}, '
                    f'${max(0.0, cap + topup - spent):.3f} left')
        lines = [f"Budget for {b['day']} (resets at midnight):",
                 line('Checks', b['checks_spent'], b['checks_budget'], b['checks_topup']),
                 line('Chat', b['chat_spent'], b['chat_budget'], b['chat_topup'])]
        if b['models']:
            lines.append('By model: ' + ', '.join(
                model_line(m, t) for m, t in sorted(b['models'].items(),
                                                    key=lambda kv: (-kv[1]['usd'], kv[0]))))
        if self.backfilling and self.checker.extra_budget:
            lines.append(f'First-pass allowance on top: ${self.checker.extra_budget:.2f}')
        lines.append('Kid-visible items waiting because the budget is spent: '
                     f"{sc['by_reason'].get('budget spent', 0)}")
        lines.append(f"Admins can top up today only: /budget +N or /budget chat +N "
                     f"(up to ${b['topup_max']:.2f} per budget per day).")
        return '\n'.join(lines), b['day']

    def budget_buttons(self, which, day):
        """Top-up buttons; the day is in the data, so a tap after midnight is refused."""
        label = '' if which == 'checks' else ' chat'
        return [[{'text': f'+${n}{label} today', 'callback_data': f'budget:{which}:+{n}:{day}'}
                 for n in BUDGET_BUTTONS]]

    def budget_command(self, uid, args):
        """/budget [chat] [+N] -> (reply, buttons). Showing is for any allowlisted user (admins
        also get top-up buttons); a top-up is admin-only."""
        if not args:
            text, day = self.budget_text()
            return text, (self.budget_buttons('checks', day) if uid in ADMINS else None)
        which = 'checks'
        if args[0].lower() == 'chat':
            which, args = 'chat', args[1:]
        amount = args[0] if len(args) == 1 else ''
        if not re.fullmatch(r'\+\$?\d{1,4}(\.\d{1,2})?', amount):
            return BUDGET_USAGE, None
        return self.topup(uid, which, amount)[1], None

    def topup(self, uid, which, amount):
        """Admin top-up of today's 'checks' or 'chat' budget by amount ('+2', '+$2.50').
        Returns (ok, reply). Budget-deferred checks are requeued to run now."""
        if uid not in ADMINS:
            return False, 'Sorry, only an admin can top up the budget. /budget shows today\'s spend.'
        usd = round(float(amount.lstrip('+$')), 2)
        try:
            day, total = self.checker.ledger.topup(which, usd)
        except ValueError as e:
            return False, f'No top-up: {e}'
        requeued = []
        if which == 'checks':
            # Budget-deferred checks run now instead of at their retry time.
            requeued = self.store.requeue_pending(llm.BUDGET_SPENT.split('$')[0])
            for rk in requeued:
                self.enqueue(rk, delay=0)
        audit(action='budget-topup', by=USERS.get(uid, str(uid)), user_id=uid, budget=which,
              usd=usd, day=day, topup_today=round(total, 2), requeued=len(requeued))
        led = self.checker.ledger
        left = led.remaining() if which == 'checks' else led.chat_remaining()
        msg = (f"Added ${usd:.2f} to today's {which} budget ({day} only). "
               f'Remaining today: ${max(0.0, left):.3f}.')
        if requeued:
            msg += f' {len(requeued)} deferred check(s) requeued now.'
        return True, msg

    def on_budget_button(self, cq, uid, data, answer):
        """budget:<checks|chat>:+N:<day>. Admin only, in their own private chat, same day."""
        which, amount, day = (data.split(':') + ['', '', ''])[:3]
        msg = cq.get('message') or {}
        if (msg.get('chat') or {}).get('id') != uid or uid not in ADMINS:
            return answer('Only an admin can top up the budget.')
        if which not in ('checks', 'chat') or not re.fullmatch(r'\+\d{1,2}', amount):
            return answer('Unknown button.')
        today = self.checker.ledger.snapshot()['day']
        if day != today:
            return answer(f'That button was for {day}; budgets reset at midnight. Send /budget.')
        ok, reply = self.topup(uid, which, amount)
        answer(reply[:190])
        if msg.get('message_id'):
            # Keep the buttons after a top-up so another tap adds more; the limit still applies.
            self.tg.edit(msg['chat']['id'], msg['message_id'],
                         f"{msg.get('text', '')}\n\n{'✅' if ok else '⚠️'} {reply}",
                         self.budget_buttons(which, today) if ok else None)

    def shadow_over(self):
        """Once the scoring period ends, tell admins how the candidate did (once)."""
        if not getattr(self, 'shadow', None):
            return
        start, end = shadow.period(self.store)
        key = 'shadow_reported:' + shadow.candidate()
        if start is None or time.time() < end or self.store.meta(key):
            return
        self.store.set_meta(key, time.time())
        self.notify_admins(shadow.text(shadow.summary(self.store)) + '\n\nThe candidate has '
                           'stopped. Remove SHADOW_LIGHT_MODEL / SHADOW_DEEP_MODEL, or set a new '
                           'candidate to score another.')

    def shadow_command(self):
        if not self.shadow:
            return ('Shadow mode is off. Set SHADOW_LIGHT_MODEL and/or SHADOW_DEEP_MODEL to score '
                    'a candidate model next to the trusted one (see the README).')
        return shadow.text(shadow.summary(self.store))

    def notify_admins(self, text, buttons=None, skip=None):
        if not self.tg:
            log.info('NOTIFY admins %s', text.replace('\n', ' | '))
            return
        for uid in ADMINS:
            if uid in USERS and uid != skip:
                try:
                    self.tg.send(uid, text, buttons)
                except Exception as e:
                    log.warning('telegram send failed: %s', e)

    def once_today(self, key):
        """True the first time per day (kept in meta, so a restart doesn't repeat it)."""
        day = self.checker.ledger.snapshot()['day']
        with self.notice_lock:
            if self.store.meta(key) == day:
                return False
            self.store.set_meta(key, day)
            return True

    def checks_budget_spent(self):
        """A check was just deferred for budget: tell admins, once a day."""
        if not self.once_today('budget_notice:checks'):
            return
        b = self.checker.ledger.snapshot()
        self.store.set_meta('budget_warn:checks', b['day'])
        n = self.screening(self.store.unverdicted(), time.time())['waiting']
        self.notify_admins(f"Today's check budget (${b['checks_budget'] + b['checks_topup']:.2f}) is "
                           f'used up; {n} kid-visible title(s) are waiting (they stay visible until '
                           'checked). Add more for today?', self.budget_buttons('checks', b['day']))

    def chat_budget_spent(self, chat_id):
        """Chat hit its cap: the reply says how to top up (with buttons for an admin), and
        the other admins hear about it once a day."""
        b = self.checker.ledger.snapshot()
        cap = b['chat_budget'] + b['chat_topup']
        admin = chat_id in ADMINS
        self.tg.send(chat_id, f"Today's chat budget (${cap:.2f}) is used up. It resets at midnight; "
                              'the automatic checks are unaffected. '
                     + ('Add more for today?' if admin else
                        'An admin can add more for today with /budget chat +N.'),
                     self.budget_buttons('chat', b['day']) if admin else None)
        if self.once_today('budget_notice:chat'):
            self.store.set_meta('budget_warn:chat', b['day'])
            self.notify_admins(f"Today's chat budget (${cap:.2f}) is used up. Add more for today?",
                               self.budget_buttons('chat', b['day']), skip=chat_id)

    def budget_watch(self):
        """Heads-up to admins, once a day per budget, at BUDGET_WARN_PERCENT of the cap (top-up
        included). Skipped if that budget's used-up notice already went out today."""
        if BUDGET_WARN_PERCENT <= 0:
            return
        b = self.checker.ledger.snapshot()
        for which, name in (('checks', 'check'), ('chat', 'chat')):
            cap = b[f'{which}_budget'] + b[f'{which}_topup']
            spent = b[f'{which}_spent']
            # At or past the cap the used-up notice speaks, when something has to wait.
            if cap <= 0 or not cap * BUDGET_WARN_PERCENT / 100 <= spent < cap:
                continue
            if self.store.meta(f'budget_notice:{which}') == b['day']:
                continue
            if self.once_today(f'budget_warn:{which}'):
                self.notify_admins(f"Heads-up: today's {name} budget is {spent / cap:.0%} used "
                                   f'(${spent:.2f} of ${cap:.2f}). /budget for details.')

    def telegram_loop(self):
        # The bot only answers allowlisted users in their private chat with it: replies, chat
        # history and buttons never land in a group, even one an allowlisted user is in.
        offset = None
        ignored_at = {}   # chat id -> last time an ignored update was logged (rate limit)

        def ignore(what, where, uid):
            cid = where.get('id')
            if time.time() - ignored_at.get(cid, 0) > 300:
                ignored_at[cid] = time.time()
                log.info('IGNORED %s from %s in %s chat %s', what, uid, where.get('type'), cid)
        try:
            self.tg.call('setMyCommands', commands=[
                {'command': 'status', 'description': 'Health, holds, spend'},
                {'command': 'review', 'description': 'Findings waiting for allow or hold'},
                {'command': 'budget', 'description': "Today's spend; admins: /budget +N to top up"},
                {'command': 'shadow', 'description': 'How a candidate model compares (shadow mode)'},
                {'command': 'new', 'description': 'Start a fresh chat conversation'}])
        except Exception as e:
            log.warning('setMyCommands: %s', e)
        while not self.stop.is_set():
            try:
                params = {'timeout': 50, 'allowed_updates': ['message', 'callback_query']}
                if offset:
                    params['offset'] = offset
                ups = self.tg.call('getUpdates', http_timeout=70, **params)
            except Exception as e:
                log.warning('%s', e)
                self.stop.wait(10)
                continue
            for u in ups:
                offset = u['update_id'] + 1
                try:
                    if 'callback_query' in u:
                        cq = u['callback_query']
                        where = (cq.get('message') or {}).get('chat')
                        if where and where.get('type') != 'private':
                            ignore('button', where, cq['from']['id'])
                            continue
                        self.on_callback(cq)
                    elif 'message' in u:
                        m = u['message']
                        uid = (m.get('from') or {}).get('id')
                        where = m.get('chat') or {}
                        if uid not in USERS or where.get('type') != 'private':
                            ignore('message', where, uid)
                            continue
                        text = (m.get('text') or '').strip()
                        if text.startswith('/review'):
                            self.review(m['chat']['id'])
                        elif (text.split() or [''])[0].split('@')[0] == '/budget':
                            self.tg.send(m['chat']['id'], *self.budget_command(uid, text.split()[1:]))
                        elif (text.split() or [''])[0].split('@')[0] == '/shadow':
                            self.tg.send(m['chat']['id'], self.shadow_command())
                        elif text.startswith('/status') or text == '/start' or not text:
                            self.tg.send(m['chat']['id'], self.status_text())
                        else:
                            # Free text: chat with Claude, off this thread so buttons keep working.
                            threading.Thread(target=self.chat.handle, daemon=True, name='chat',
                                             args=(m['chat']['id'], USERS[uid], text)).start()
                except Exception:
                    log.exception('update failed')

    # ---- health (for an external monitor; also shown by /status)

    def health(self):
        problems = []
        now = time.time()
        if now - self.stream_ok_at > STREAM_GRACE:
            problems.append(self.stream_error or 'Plex event stream not connected')
        if self.last_sweep_error:
            problems.append(self.last_sweep_error)
        if self.checker.auth_error:
            problems.append(self.checker.auth_error)
        if self.tg_error:
            problems.append(self.tg_error)
        n, oldest, err = self.store.pending_stats()
        if n and oldest and now - oldest > 3600:
            problems.append(f'LLM checks failing for {n} item(s): {err}')
        found = self.store.findings()
        if found:
            problems.append(f"{len(found)} kid-visible title(s) need a rating set by hand (no rating "
                            f"outside KID_RATINGS fits): {', '.join(h['title'] for h in found[:5])}")
        # `ok` and `problems` are unchanged by the blocks below: a slow verdict only becomes a
        # problem through the hour-old retry rule above, so watchers of `ok` stay quiet through
        # normal debounce and short outages. `screening.state` says 'degraded' sooner.
        waiting = self.store.unverdicted()
        return {'ok': not problems, 'problems': problems,
                'screening': self.screening(waiting, now),
                'first_pass': self.first_pass(waiting)}

    def screening(self, waiting, now):
        """Kid-visible items (by the rating Plex last showed) still waiting for a verdict,
        and why. They stay visible meanwhile (fail open)."""
        rows = [r for r in waiting if kid_visible(r['rating'])]
        by_reason, oldest = {}, None
        for r in rows:
            if r['retrying']:
                why = 'budget spent' if 'budget' in (r['err'] or '') else 'provider error'
            else:
                why = 'queued' if r['rk'] in self.queue else 'awaiting recheck'
            by_reason[why] = by_reason.get(why, 0) + 1
            if oldest is None or (r['since'] or now) < (oldest['since'] or now):
                oldest = {**dict(r), 'why': why}
        age = int(now - (oldest['since'] or now)) if oldest else None
        state = ('ok' if not rows else
                 'degraded' if age >= SCREENING_DEGRADED_MINUTES * 60 else 'pending')
        return {'state': state, 'waiting': len(rows), 'oldest_seconds': age,
                'reason': oldest['why'] if oldest else None,
                'detail': (oldest['err'] or None) if oldest else None,
                'by_reason': by_reason, 'queued': len(self.queue),
                'degraded_after_minutes': SCREENING_DEGRADED_MINUTES}

    def first_pass(self, waiting):
        done_at = self.store.meta('backfill_done')
        try:
            rec = json.loads(self.store.meta('backfill_allowance') or '{}')
        except ValueError:
            rec = {}
        used = float(rec.get('used', 0)) + float(rec.get('today', 0))
        fp = {'state': 'done' if done_at else 'running' if self.backfilling else 'not started',
              'finished_at': int(done_at) if done_at else None,
              'allowance_usd': BACKFILL_BUDGET, 'allowance_used_usd': round(used, 4)}
        if not done_at:
            fp.update(completed=max(0, self.store.count_items() - len(waiting)),
                      deferred=sum(1 for r in waiting if r['retrying']),
                      outstanding=len(waiting), queued=len(self.queue))
        return fp

    def write_health(self):
        h = self.health()
        prev = getattr(self, '_unhealthy_since', None)
        self._unhealthy_since = None if h['ok'] else (prev or time.time())
        rec = {'ts': time.time(), **h, 'unhealthy_since': self._unhealthy_since,
               'report_only': REPORT_ONLY, 'open_holds': len(self.store.open_holds()),
               'spent_today_usd': round(self.checker.ledger.spent_today(), 4)}
        tmp = HEALTH + '.tmp'
        try:
            with open(tmp, 'w') as f:
                json.dump(rec, f)
            os.replace(tmp, HEALTH)
        except OSError as e:
            log.warning('health write: %s', e)

    def run(self):
        if self.tg and not USERS:
            log.warning('TELEGRAM_BOT_TOKEN is set but TELEGRAM_ALLOWED_USERS is empty: '
                        'nobody gets alerts or can use the bot')
        r = self.checker.roles
        log.info('ratingguard starting: report_only=%s kid_ratings=%s light=%s/%s deep=%s/%s '
                 'budget=$%.2f/day users=%s', REPORT_ONLY, sorted(KID_RATINGS), r['light'].name,
                 llm.LIGHT_MODEL, r['deep'].name, llm.DEEP_MODEL, llm.DAILY_BUDGET,
                 ', '.join(USERS.values()) or 'NONE')
        self.stream_ok_at = time.time()   # grace period at start
        for target in (self.listen, self.sweeper) + ((self.telegram_loop,) if self.tg else ()):
            threading.Thread(target=target, daemon=True, name=target.__name__).start()
        self.worker()


def model_line(model, t):
    """One model's share of today's spend for /budget: free and ceiling-priced use is shown
    too, so a local model's work or a guessed price is never invisible."""
    tokens = t['tokens']
    size = f'{tokens / 1e6:.1f}M' if tokens >= 1e6 else f'{tokens / 1e3:.0f}k' if tokens >= 1e3 \
        else str(tokens)
    n = t['attempts']
    calls = f"{n} call{'s' if n != 1 else ''}, {size} tokens"
    if t['priced'] == 'free' and not t['usd']:
        return f'{model} free ({calls})'
    note = ', at the highest known rate' if t['priced'] == 'ceiling' else ''
    return f"{model} ${t['usd']:.3f} ({calls}{note})"


def ago(seconds):
    m = int(seconds or 0) // 60
    return f'{m} min' if m < 120 else f'{m // 60} h {m % 60} min'


def client_id():
    """Plex device identity: PLEX_CLIENT_ID, else one made up once and kept in DATA_DIR."""
    cid = os.environ.get('PLEX_CLIENT_ID', '').strip()
    if cid:
        return cid
    path = os.path.join(DATA, 'plex_client_id')
    try:
        with open(path) as f:
            cid = f.read().strip()
    except FileNotFoundError:
        pass
    if not cid:
        cid = 'ratingguard-' + uuid.uuid4().hex[:12]
        with open(path, 'w') as f:
            f.write(cid)
    return cid


def main():
    os.makedirs(DATA, exist_ok=True)
    if sys.argv[1:] == ['plex-login']:
        # Signs in a new Plex device called "ratingguard" (revocable on its own under Plex >
        # Settings > Authorized Devices) and prints its token.
        print(plex.pin_login(client_id()))
        return
    if sys.argv[1:2] == ['shadow-report']:
        # The shadow comparison from the database; read-only, no model calls.
        if not shadow.ENABLED:
            sys.exit('shadow mode is off (SHADOW_LIGHT_MODEL / SHADOW_DEEP_MODEL not set)')
        st = Store(os.path.join(DATA, 'ratingguard.db'))
        s = shadow.summary(st)
        print(json.dumps(s, indent=1) if '--json' in sys.argv[2:] else shadow.text(s))
        return
    if sys.argv[1:2] == ['evaluate']:
        # Runs the evaluation catalog through the model checks; never touches Plex.
        import evaluate
        sys.exit(evaluate.main(sys.argv[2:], sys.modules[__name__]))
    if sys.argv[1:]:
        sys.exit('usage: ratingguard.py [plex-login | evaluate [--live] [--json] ... | '
                 'shadow-report [--json]]')
    for h in logging.getLogger().handlers:
        h.addFilter(Redact([secret(n, required=False) for n in
                            ('TELEGRAM_BOT_TOKEN', 'PLEX_TOKEN', 'ANTHROPIC_API_KEY',
                             'OPENAI_API_KEY', 'LLM_API_KEY', 'AWS_BEARER_TOKEN_BEDROCK',
                             'AWS_SECRET_ACCESS_KEY', 'AWS_SESSION_TOKEN',
                             'SONARR_API_KEY', 'RADARR_API_KEY')]))
    Guard().run()


if __name__ == '__main__':
    main()
