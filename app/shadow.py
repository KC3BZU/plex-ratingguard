"""Shadow mode (#33): a candidate model screens the same titles as the trusted one during a
scoring period, and only its decision is recorded. It never holds, alerts, or writes to Plex.

SHADOW_LIGHT_MODEL and/or SHADOW_DEEP_MODEL name the candidate for one or both gates
(SHADOW_PROVIDER: its provider, default the trusted light provider). A gate without a
candidate reuses the trusted answer for that title when there is one, so trying a cheaper deep
model doesn't pay for the quick check twice. The shadow has its own daily budget and ledger
(DATA_DIR/shadow/usage.jsonl) and stops by itself after SHADOW_DAYS. /shadow, the end-of-period
message to admins, and `ratingguard.py shadow-report` compare the two.
"""
import logging
import os
import time

import llm
import providers

log = logging.getLogger('ratingguard.shadow')

LIGHT = os.environ.get('SHADOW_LIGHT_MODEL', '').strip()
DEEP = os.environ.get('SHADOW_DEEP_MODEL', '').strip()
PROVIDER = os.environ.get('SHADOW_PROVIDER', '').strip().lower()
DAYS = float(os.environ.get('SHADOW_DAYS', '14'))
BUDGET = float(os.environ.get('SHADOW_DAILY_BUDGET_USD', '0.25'))
ENABLED = bool(LIGHT or DEEP)
MAX_LISTED = 15   # titles listed per section of a report


def candidate():
    """A label for the configured candidate; results are kept per candidate, so changing it
    starts a new scoring period."""
    name = PROVIDER or llm.ROLE_PROVIDERS['light']
    return f"{name}: light {LIGHT or '(trusted)'}, deep {DEEP or '(trusted)'}"


def build(trusted, secret, data_dir):
    """The shadow Checker, or None when shadow mode is off. trusted: the trusted {role:
    provider}. Raises ValueError for settings the bot must refuse."""
    if not ENABLED:
        return None
    name = PROVIDER or trusted['light'].name
    if name not in providers.NAMES:
        raise ValueError(f'SHADOW_PROVIDER {name!r} is not one of {", ".join(providers.NAMES)}')
    in_use = {p.name: p for p in trusted.values()}
    if name not in in_use and not llm.ALLOW_MIXED:
        raise ValueError(f'SHADOW_PROVIDER {name} is not a provider the checks already use: set '
                         'ALLOW_MIXED_PROVIDERS=1 to send titles to it as well')
    p = in_use.get(name) or providers.make(name, secret, fallbacks=llm.FALLBACKS)
    roles = {'light': p if LIGHT else trusted['light'], 'deep': p if DEEP else trusted['deep']}
    roles['chat'] = roles['deep']
    if (DEEP and llm.SEARCH_DOMAINS and llm.DEEP_SEARCH and trusted['deep'].caps.search_domains
            and not p.caps.search_domains):
        log.warning('shadow: %s can\'t limit web search to SEARCH_DOMAINS, so the candidate\'s '
                    'deep check runs without search (the trusted one searches)', p.name)
    models = {'light': LIGHT or llm.LIGHT_MODEL, 'deep': DEEP or llm.DEEP_MODEL}
    os.makedirs(data_dir, exist_ok=True)
    return llm.Checker(None, data_dir, roles=roles, models=models, budget=BUDGET)


def pairs(checker):
    """(provider, model) for the shadow's candidate gates, for the startup price check."""
    return [(checker.roles[r].name, checker.model(r)) for r, m in (('light', LIGHT), ('deep', DEEP))
            if m]


class Recording:
    """Wraps the trusted Checker for one title, keeping its answers for the shadow."""
    def __init__(self, checker):
        self.c, self.answers = checker, {}

    def light(self, sub):
        self.answers['light'] = v = self.c.light(sub)
        return v

    def deep(self, sub):
        self.answers['deep'] = v = self.c.deep(sub)
        return v


class Candidate:
    """The shadow Checker for one title: candidate gates call the shadow; the others reuse the
    trusted answer, or ask the trusted model on the shadow's budget if it wasn't asked."""
    def __init__(self, shadow_checker, recorded):
        self.c, self.recorded = shadow_checker, recorded

    def light(self, sub):
        if not LIGHT and 'light' in self.recorded:
            return self.recorded['light']
        return self.c.light(sub)

    def deep(self, sub):
        if not DEEP and 'deep' in self.recorded:
            return self.recorded['deep']
        return self.c.deep(sub)


def period(store, now=None):
    """(start, end) of the current candidate's scoring period; start is None before its first
    title."""
    start = store.meta('shadow_start:' + candidate())
    if start is None:
        return None, None
    start = float(start)
    return start, start + DAYS * 86400


def run(store, checker, screen, it, sub, trusted, trusted_usd, recorded, title):
    """Screen one title with the candidate and record both decisions. Never raises."""
    try:
        now = time.time()
        start, end = period(store)
        if start is None:
            store.set_meta('shadow_start:' + candidate(), now)
        elif now >= end:
            return False
        before = checker.ledger.spent
        try:
            d = screen(Candidate(checker, recorded), it, sub)
            shadow = {'s_verdict': d.verdict, 's_gate': d.gate, 's_target': d.target,
                      's_reason': d.reason}
        except llm.Unavailable as e:
            shadow = {'s_verdict': 'unavailable', 's_reason': str(e)[:300]}
        store.add_shadow(candidate=candidate(), rk=it['ratingKey'], title=title,
                         t_verdict=trusted.verdict, t_gate=trusted.gate, t_target=trusted.target,
                         t_reason=(trusted.reason or '')[:300], t_usd=round(trusted_usd, 5),
                         s_usd=round(max(0.0, checker.ledger.spent - before), 5), **shadow)
        log.info('shadow %s: trusted %s, candidate %s', title, trusted.verdict,
                 shadow['s_verdict'])
        return True
    except Exception:
        log.exception('shadow check failed for %s', title)
        return False


def summary(store, now=None):
    """The comparison for the current candidate's period (all of it, also once over)."""
    now = now or time.time()
    start, end = period(store)
    rows = store.shadow_rows(candidate(), start or 0.0) if start is not None else []
    s = {'candidate': candidate(), 'start': start, 'end': end, 'over': bool(end and now >= end),
         'titles': len(rows), 'compared': 0, 'agree': 0, 'missed_holds': [], 'extra_holds': [],
         'unavailable': 0, 'trusted_usd': 0.0, 'shadow_usd': 0.0}
    for r in rows:
        s['trusted_usd'] += r['t_usd'] or 0
        s['shadow_usd'] += r['s_usd'] or 0
        if r['s_verdict'] == 'unavailable':
            s['unavailable'] += 1
            continue
        s['compared'] += 1
        if r['s_verdict'] == r['t_verdict']:
            s['agree'] += 1
        elif r['t_verdict'] == 'hold':
            s['missed_holds'].append({'title': r['title'], 'trusted': r['t_reason'],
                                      'candidate': r['s_reason'],
                                      'overruled': store.allowed_after(r['rk'], r['ts'])})
        else:
            s['extra_holds'].append({'title': r['title'], 'candidate': r['s_reason']})
    return s


def text(s, now=None):
    now = now or time.time()
    if s['start'] is None:
        return (f"Shadow mode is on for {s['candidate']}. No title has been checked yet; the "
                f'{DAYS:g}-day scoring period starts with the first one.')
    days = (min(now, s['end']) - s['start']) / 86400
    head = (f"Shadow mode, {s['candidate']}\n"
            + (f'Scoring period over ({DAYS:g} days).' if s['over'] else
               f'Day {days:.1f} of {DAYS:g}.'))
    if not s['compared']:
        return head + f"\nNo comparisons yet ({s['unavailable']} unavailable)."
    pct = 100 * s['agree'] / s['compared']
    lines = [head, f"Compared {s['compared']} titles: the candidate agreed on {s['agree']} "
                   f'({pct:.0f}%).']
    m = s['missed_holds']
    lines.append(f"Missed holds: {len(m)}" + (' (titles the trusted model held and the candidate '
                                              'would have let through)' if m else ''))
    for x in m[:MAX_LISTED]:
        lines.append(f"- {x['title']}" + (' (a parent later allowed it)' if x['overruled'] else '')
                     + f": {x['candidate'] or ''}".rstrip(': '))
    e = s['extra_holds']
    lines.append(f'Extra holds: {len(e)}')
    for x in e[:MAX_LISTED]:
        lines.append(f"- {x['title']}: {x['candidate'] or ''}".rstrip(': '))
    if s['unavailable']:
        lines.append(f"Unavailable: {s['unavailable']} (errors, refusals, budget)")
    lines.append(f"Spend on these titles: candidate ${s['shadow_usd']:.2f}, trusted "
                 f"${s['trusted_usd']:.2f}.")
    return '\n'.join(lines)
