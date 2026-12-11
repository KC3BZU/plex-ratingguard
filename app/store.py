"""SQLite state: the last rating seen per item, what was screened, holds, and LLM retries."""
import json
import sqlite3
import threading
import time

SCHEMA = """
create table if not exists items (
  rk text primary key, type text, title text, show_rk text, season integer,
  rating text, locked integer, updated_at integer, first_seen real, last_checked real,
  screened text, coverage text,
  inputs text, policy text);
create table if not exists holds (
  id integer primary key autoincrement, title text, gate text, reason text, target text,
  originals text, state text, ts real, chat_id integer, message_id integer, decided_by text);
create table if not exists hold_items (
  hold_id integer, rk text, original text, target text, applied integer default 0, skipped text,
  primary key (hold_id, rk));
create table if not exists pending (
  rk text primary key, due real, tries integer, last_error text, since real);
create table if not exists meta (k text primary key, v text);
create table if not exists shadow (
  id integer primary key autoincrement, ts real, candidate text, rk text, title text,
  t_verdict text, t_gate text, t_target text, t_reason text, t_usd real,
  s_verdict text, s_gate text, s_target text, s_reason text, s_usd real);
create table if not exists checks (
  id integer primary key autoincrement, ts real, rk text, rks text, title text, type text,
  plex_rating text, subject text, policy text,
  light_provider text, light_model text, light text, light_ms integer,
  deep_provider text, deep_model text, deep text, deep_ms integer,
  verdict text, gate text, target text, usd real);
create index if not exists checks_rk on checks(rk);
create table if not exists proposals (
  id integer primary key autoincrement, rk text, title text, old_rating text, new_rating text,
  note text, state text, ts real, chat_id integer, message_id integer, decided_by text,
  old_locked integer);
"""
# Columns added after a release: (table, column, type). Added to existing databases at start.
MIGRATIONS = [('proposals', 'old_locked', 'integer'),
              ('items', 'inputs', 'text'), ('items', 'policy', 'text')]


class Store:
    def __init__(self, path):
        self.db = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        self.db.row_factory = sqlite3.Row
        self.lock = threading.Lock()
        with self.lock:
            self.db.execute('pragma journal_mode=wal')
            self.db.executescript(SCHEMA)
            for table, col, typ in MIGRATIONS:
                cols = {r[1] for r in self.db.execute(f'pragma table_info({table})')}
                if col not in cols:
                    self.db.execute(f'alter table {table} add column {col} {typ}')
            cols = {r[1] for r in self.db.execute('pragma table_info(items)')}
            if 'coverage' not in cols:
                # Older databases only had the observed rating. Treat what they already saw as
                # screened (else the upgrade re-checks the whole library), except items that were
                # waiting on an LLM retry.
                self.db.execute('alter table items add column screened text')
                self.db.execute('alter table items add column coverage text')
                self.db.execute("update items set screened=rating, coverage='legacy' "
                                'where rk not in (select rk from pending)')

    def q(self, sql, *args):
        with self.lock:
            return self.db.execute(sql, args).fetchall()

    def one(self, sql, *args):
        rows = self.q(sql, *args)
        return rows[0] if rows else None

    # ---- meta
    def meta(self, k, default=None):
        r = self.one('select v from meta where k=?', k)
        return r['v'] if r else default

    def set_meta(self, k, v):
        self.q('insert into meta(k,v) values(?,?) on conflict(k) do update set v=excluded.v', k, str(v))

    # ---- items
    def item(self, rk):
        return self.one('select * from items where rk=?', rk)

    def save_item(self, it, rating, locked, checked=True):
        now = time.time()
        self.q("""insert into items(rk,type,title,show_rk,season,rating,locked,updated_at,first_seen,last_checked)
                  values(?,?,?,?,?,?,?,?,?,?)
                  on conflict(rk) do update set type=excluded.type, title=excluded.title,
                    show_rk=excluded.show_rk, season=excluded.season, rating=excluded.rating,
                    locked=excluded.locked, updated_at=excluded.updated_at,
                    last_checked=coalesce(excluded.last_checked, items.last_checked)""",
               it['ratingKey'], it['type'], display_title(it), it.get('grandparentRatingKey'),
               it.get('parentIndex'), rating, int(locked), it.get('updatedAt') or 0, now,
               now if checked else None)

    # Screening is tracked apart from the observed rating: save_item advances `rating` as soon
    # as an item is seen; `screened`/`coverage` only move when its review finished. An item
    # whose screened rating isn't its observed one (or has no coverage) still owes a review,
    # so a crash between the two can't skip it.
    # inputs/policy: fingerprints of what the review saw and the settings it ran under (see
    # Guard.fingerprint). None keeps the stored ones.
    def mark_screened(self, rk, rating, coverage, inputs=None, policy=None):
        self.q('update items set screened=?, coverage=?, inputs=coalesce(?, inputs), '
               'policy=coalesce(?, policy) where rk=?', rating, coverage, inputs, policy, rk)

    def set_fingerprint(self, rk, inputs, policy):
        self.q('update items set inputs=?, policy=? where rk=?', inputs, policy, rk)

    def coverage_counts(self):
        return {r['coverage']: r['n'] for r in self.q('select coverage, count(*) n from items group by coverage')}

    def count_items(self):
        return self.one('select count(*) n from items')['n']

    # ---- shadow mode: what a candidate model would have decided, next to the trusted one
    def add_shadow(self, **cols):
        cols.setdefault('ts', time.time())
        names = ', '.join(cols)
        self.q(f'insert into shadow({names}) values({", ".join("?" * len(cols))})', *cols.values())

    def shadow_rows(self, candidate, since=0.0):
        return self.q('select * from shadow where candidate=? and ts>=? order by ts', candidate, since)

    def allowed_after(self, rk, ts):
        """Whether a parent allowed a hold on this item made at or after ts (Allow as is or
        Allow original): the trusted model's hold was overruled."""
        return self.one("select 1 from hold_items i join holds h on h.id=i.hold_id "
                        "where i.rk=? and h.ts>=? and h.state='allowed'", rk, ts - 5) is not None

    # ---- checks: exactly what the screening models were shown and answered, per title, so a
    # model can later be tested on this household's own history (each row's rk joins holds)
    def add_check(self, **cols):
        cols.setdefault('ts', time.time())
        for k in ('rks', 'subject', 'light', 'deep'):
            if k in cols and not isinstance(cols[k], (str, type(None))):
                cols[k] = json.dumps(cols[k], ensure_ascii=False, sort_keys=True)
        names = ', '.join(cols)
        self.q(f'insert into checks({names}) values({", ".join("?" * len(cols))})', *cols.values())

    def checks(self, since=0.0):
        return self.q('select * from checks where ts>=? order by ts', since)

    # ---- holds
    def add_hold(self, title, gate, reason, target, originals, state):
        with self.lock:
            cur = self.db.execute(
                'insert into holds(title,gate,reason,target,originals,state,ts) values(?,?,?,?,?,?,?)',
                (title, gate, reason, target, json.dumps(originals), state, time.time()))
            return cur.lastrowid

    def hold(self, hid):
        return self.one('select * from holds where id=?', hid)

    # A hold that writes to Plex is recorded with every item's intent first (state 'applying',
    # one hold_items row each), in one transaction that also marks the items as owing a review.
    # Each item is marked applied after its Plex write; the hold becomes 'held' only when no
    # item is left, so a failure or restart in between leaves the rest as work to resume.
    def start_hold(self, title, gate, reason, target, originals):
        with self.lock:
            self.db.execute('begin immediate')
            try:
                cur = self.db.execute(
                    'insert into holds(title,gate,reason,target,originals,state,ts) values(?,?,?,?,?,?,?)',
                    (title, gate, reason, target, json.dumps(originals), 'applying', time.time()))
                hid = cur.lastrowid
                for rk, orig in originals.items():
                    self.db.execute('insert into hold_items(hold_id,rk,original,target) values(?,?,?,?)',
                                    (hid, rk, orig, target))
                    self.db.execute('update items set coverage=null where rk=?', (rk,))
                self.db.execute('commit')
            except BaseException:
                self.db.execute('rollback')
                raise
            return hid

    def hold_items(self, hid):
        return self.q('select * from hold_items where hold_id=? order by rowid', hid)

    def set_hold_item(self, hid, rk, **cols):
        sets = ', '.join(f'{k}=?' for k in cols)
        self.q(f'update hold_items set {sets} where hold_id=? and rk=?', *cols.values(), hid, rk)

    def applying_holds(self):
        return self.q("select * from holds where state='applying' order by ts")

    def pending_hold_rks(self, hid=None):
        """Items with a Plex write still owed by an unfinished hold (one hold, or any)."""
        sql = ("select i.rk from hold_items i join holds h on h.id=i.hold_id "
               "where h.state='applying' and i.applied=0 and i.skipped is null")
        rows = self.q(sql + ' and h.id=?', hid) if hid is not None else self.q(sql)
        return [r['rk'] for r in rows]

    def finish_hold(self, hid, state, title, originals):
        """'applying' -> state, once: False if another call already finished it."""
        with self.lock:
            cur = self.db.execute("update holds set state=?, title=?, originals=? "
                                  "where id=? and state='applying'",
                                  (state, title, json.dumps(originals), hid))
            return cur.rowcount == 1

    def set_hold(self, hid, **cols):
        sets = ', '.join(f'{k}=?' for k in cols)
        self.q(f'update holds set {sets} where id=?', *cols.values(), hid)

    def open_holds(self):
        return self.q("select * from holds where state='held' order by ts")

    # ---- findings: kid-visible titles no rating could hide (state 'no-target'), for a parent
    def findings(self):
        return self.q("select * from holds where state='no-target' order by ts")

    def resolve_findings(self, rk):
        """The item got a lock or a rating kids can't see: its findings are settled."""
        for h in self.findings():
            if rk in json.loads(h['originals']):
                self.set_hold(h['id'], state='resolved')

    # ---- chat proposals (a rating change waiting for a tap)
    def add_proposal(self, rk, title, old, new, note, old_locked=None):
        # old_rating/old_locked are what the parent is shown; Apply checks Plex still matches.
        with self.lock:
            cur = self.db.execute(
                'insert into proposals(rk,title,old_rating,new_rating,note,state,ts,old_locked) '
                'values(?,?,?,?,?,?,?,?)',
                (rk, title, old, new, note, 'proposed', time.time(),
                 None if old_locked is None else int(old_locked)))
            return cur.lastrowid

    def proposal(self, pid):
        return self.one('select * from proposals where id=?', pid)

    def set_proposal(self, pid, **cols):
        sets = ', '.join(f'{k}=?' for k in cols)
        self.q(f'update proposals set {sets} where id=?', *cols.values(), pid)

    # ---- LLM retries (fail open: the item stays visible meanwhile)
    def add_pending(self, rk, err, delay):
        now = time.time()
        self.q("""insert into pending(rk,due,tries,last_error,since) values(?,?,1,?,?)
                  on conflict(rk) do update set due=excluded.due, tries=pending.tries+1,
                    last_error=excluded.last_error""", rk, now + delay, err, now)

    def due_pending(self):
        return [r['rk'] for r in self.q('select rk from pending where due<=?', time.time())]

    def requeue_pending(self, like):
        """Make retries whose last error contains `like` due now; returns their keys."""
        with self.lock:
            rks = [r['rk'] for r in self.db.execute(
                "select rk from pending where last_error like '%' || ? || '%'", (like,))]
            self.db.execute("update pending set due=? where last_error like '%' || ? || '%'",
                            (time.time(), like))
            return rks

    def drop_pending(self, rk):
        self.q('delete from pending where rk=?', rk)

    def pending_stats(self):
        r = self.one('select count(*) n, min(since) oldest, max(last_error) err from pending')
        return r['n'], r['oldest'], r['err']

    # ---- reviews without a verdict yet (health and the first pass)
    def unverdicted(self):
        """Items still waiting for a verdict: every LLM retry, plus unlocked items whose review
        didn't finish at their current rating. `since` is when it started waiting (the first
        failed try, else when the rating was observed); `err` is set for retries."""
        return self.q("""
            select i.rk, i.rating, coalesce(p.since, i.last_checked, i.first_seen) since,
                   p.last_error err, p.rk is not null retrying
            from items i left join pending p on p.rk = i.rk
            where p.rk is not null
               or (coalesce(i.locked, 0) = 0 and (i.coverage is null or i.screened is not i.rating))
            union all
            select p.rk, null, p.since, p.last_error, 1 from pending p
            where p.rk not in (select rk from items)""")

    def forget_item(self, rk):
        """The item is gone from Plex: nothing left to review."""
        self.q('delete from pending where rk=?', rk)
        self.q('delete from items where rk=?', rk)


def display_title(it):
    if it.get('type') == 'episode':
        return (f"{it.get('grandparentTitle', '?')} S{int(it.get('parentIndex') or 0):02d}"
                f"E{int(it.get('index') or 0):02d} {it.get('title', '')}")
    y = f" ({it['year']})" if it.get('year') else ''
    return f"{it.get('title', '?')}{y}"
