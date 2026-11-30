"""Local, content-free model accounting. A separate SQLite file avoids task transaction locks."""
from contextlib import closing
import datetime
import json
import hashlib
import sqlite3
import time

ledger = None
BACKGROUND = {'gmail intake', 'chat intake', 'calendar intake', 'ownership', 'relationships',
              'completion', 'project tagging', 'project areas', 'activity'}
VERIFICATION = ('ownership','completion','relationships','reply intent')
ROUTES = ('gmail', 'tasks', 'mattermost', 'calendar', *VERIFICATION)
DEFAULT = dict(cap=10, zdr=False, routes={name:'off' for name in ROUTES})


def configure(path):
    global ledger
    with closing(sqlite3.connect(path)) as db:
        db.executescript("""
            CREATE TABLE IF NOT EXISTS call(id INTEGER PRIMARY KEY, at REAL, day TEXT, workflow TEXT,
                provider TEXT, model TEXT, status TEXT, elapsed REAL, inputs INTEGER, cached INTEGER,
                outputs INTEGER, proposed INTEGER, estimate REAL);
            CREATE INDEX IF NOT EXISTS call_day ON call(day,provider,workflow);
            CREATE TABLE IF NOT EXISTS setting(id INTEGER PRIMARY KEY, value TEXT);
            CREATE TABLE IF NOT EXISTS decision(key TEXT PRIMARY KEY, choice TEXT, confidence REAL);
            CREATE TABLE IF NOT EXISTS comparison(key TEXT PRIMARY KEY, route TEXT, agrees INTEGER);
        """)
        columns={row[1] for row in db.execute('PRAGMA table_info(call)')}
        for name,kind in [('signature','TEXT'),('retry','INTEGER DEFAULT 0')]:
            if name not in columns:db.execute(f'ALTER TABLE call ADD COLUMN {name} {kind}')
        db.execute('CREATE INDEX IF NOT EXISTS call_signature ON call(workflow,provider,signature,id)')
        db.commit()
    from pathlib import Path
    Path(path).chmod(0o600)
    ledger = path


def settings(db=None):
    if db is None and ledger:
        with closing(sqlite3.connect(ledger)) as conn:
            return settings(conn)
    row = db.execute('SELECT value FROM setting WHERE id=1').fetchone() if db else None
    current=json.loads(row[0]) if row else {}
    return {**DEFAULT,**current,'routes':{**DEFAULT['routes'],**current.get('routes',{})}}


def save(data, tasks_db):
    cap, routes, zdr = data.get('cap'), data.get('routes'), data.get('zdr')
    if type(cap) != int or not 0 <= cap <= 1000 or type(zdr) != bool:
        raise ValueError('Choose a daily limit between 0 and 1000')
    if not isinstance(routes, dict) or set(routes) != set(ROUTES) or any(
            mode not in ('off','shadow','live') for mode in routes.values()):
        raise ValueError('Unknown Jev route')
    if any(mode != 'off' for mode in routes.values()) and not zdr:
        raise ValueError('Enable zero data retention in TypeSafe first')
    if data.get('key'):
        import keyring
        keyring.set_password('paco.model','jev',data['key'].strip())
    if any(mode != 'off' for mode in routes.values()):
        import models
        models.secret('jev')
    import jev
    jev.reset_backoff()
    previous=settings()
    for source,mode in routes.items():
        if mode=='live' and previous['routes'].get(source)!='live':
            jev.validate_route(source,tasks_db)
    with closing(sqlite3.connect(ledger)) as db, db:
        db.execute('INSERT OR REPLACE INTO setting VALUES(1,?)',
                   (json.dumps(dict(cap=cap, routes=routes, zdr=zdr)),))


class BudgetReached(ValueError):
    pass


def start(workflow, provider, model, request=None):
    if ledger is None:
        return None
    signature=None
    if request is not None:
        # Strip the clock from replay detection. Keep only a hash of the normalized input.
        if isinstance(request,dict):
            request={k:v for k,v in request.items() if k not in ('now','local_time')}
        signature=hashlib.sha256(json.dumps(request,sort_keys=True).encode()).hexdigest()
    day = datetime.date.today().isoformat()
    with closing(sqlite3.connect(ledger,timeout=5)) as db, db:
        db.execute('BEGIN IMMEDIATE')
        if provider == 'codex_cli' and workflow in BACKGROUND:
            counts = db.execute('SELECT workflow,count(*) FROM call WHERE day=? AND provider=? GROUP BY workflow',(day,provider))
            if sum(n for name,n in counts if name in BACKGROUND) >= settings(db)['cap']:
                raise BudgetReached('Daily background Codex limit reached. Pending work resumes tomorrow.')
        previous=db.execute('SELECT status FROM call WHERE workflow=? AND provider=? AND signature=? ORDER BY id DESC LIMIT 1',
                            (workflow,provider,signature)).fetchone() if signature else None
        return db.execute("""INSERT INTO call(at,day,workflow,provider,model,status,signature,retry)
                          VALUES(?,?,?,?,?,'started',?,?)""",
                          (time.time(),day,workflow,provider,model,signature,int(bool(previous and previous[0]=='error')))).lastrowid


def finish(ident, started, status, metrics=None, value=None):
    if ident is None:
        return
    metrics = metrics or {}
    usage = metrics.get('usage') or {}
    inputs = usage.get('input_tokens',usage.get('prompt_tokens',usage.get('inputTokens')))
    cached = usage.get('cached_input_tokens',usage.get('cache_read_input_tokens',(usage.get('prompt_tokens_details') or {}).get('cached_tokens')))
    outputs = usage.get('output_tokens',usage.get('completion_tokens',usage.get('outputTokens')))
    estimate = inputs * .042 / 1_000_000 if metrics.get('provider') == 'jev' and type(inputs) is int else None
    proposed = sum(len(v) for k,v in (value or {}).items() if k in
                   ('actions','decisions','assignments','merges') and isinstance(v,list))
    with closing(sqlite3.connect(ledger)) as db, db:
        db.execute('''UPDATE call SET status=?,elapsed=?,inputs=?,cached=?,outputs=?,estimate=?,proposed=?,
                   model=coalesce(nullif(?,''),model) WHERE id=?''',
                   (status,time.monotonic()-started,inputs,cached,outputs,estimate,proposed,metrics.get('model'),ident))


def report(days):
    if days not in (7,30):
        raise ValueError('Choose 7 or 30 days')
    with closing(sqlite3.connect(ledger)) as db:
        db.row_factory = sqlite3.Row
        rows = db.execute("""SELECT workflow,provider,model,count(*) calls,
            sum(retry) retries, sum(status='error') errors, sum(status='started') unfinished,round(avg(elapsed),2) seconds,
            sum(inputs) inputs,sum(cached) cached,sum(outputs) outputs,sum(inputs IS NULL) unmetered,
            sum(estimate) estimate,sum(proposed) proposed FROM call WHERE at>=?
            GROUP BY workflow,provider,model ORDER BY calls DESC""",(time.time()-days*86400,))
        return dict(rows=[dict(row) for row in rows], settings=settings(db),
                    comparisons=[dict(r) for r in db.execute('SELECT route,count(*) samples,sum(agrees) agreements FROM comparison GROUP BY route')])
