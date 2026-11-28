"""Durable local inbox for notification replies. Only inference runs in the background."""
from contextlib import closing
import json
import re
import threading
import time
import replies

REASON = 'Reply needs attention'
_locks = {}
_locks_guard = threading.Lock()


def initialize(db):
    db.execute('''CREATE TABLE IF NOT EXISTS reply_job(
        request TEXT PRIMARY KEY, payload TEXT NOT NULL, task INTEGER, snapshot TEXT,
        status TEXT NOT NULL, created REAL NOT NULL, updated REAL NOT NULL,
        result TEXT, feedback INTEGER)''')


def snapshot(db, task):
    if task is None:return None
    values=[]
    for table,key in (('task','id'),('details','task'),('ownership','task'),('task_attention','task')):
        row=db.execute(f'SELECT * FROM {table} WHERE {key}=?',(task,)).fetchone()
        values.append(dict(row) if row else None)
    return json.dumps(values,sort_keys=True)


def enqueue(db, data, now=None):
    now=time.time() if now is None else now
    text=data.get('text');request=data.get('request');note=data.get('notification')
    if not isinstance(text,str) or not 0<len(text.strip())<=2000:raise ValueError('Write a reply of 1–2,000 characters')
    if not isinstance(request,str) or not re.fullmatch(r'[A-Za-z0-9-]{8,80}',request):raise ValueError('Missing reply request ID')
    if note is not None and type(note) is not int:raise ValueError('Invalid notification')
    payload={k:data[k] for k in ('notification','text','request','timezone') if k in data}
    payload['text']=text.strip()
    encoded=json.dumps(payload,sort_keys=True)
    with db:
        db.execute('BEGIN IMMEDIATE')
        old=db.execute('SELECT * FROM reply_job WHERE request=?',(request,)).fetchone()
        if old:
            if old['payload']!=encoded:raise ValueError('Reply request ID was already used')
            return {'queued':True,'request':request,'status':old['status']}
        alert=db.execute('SELECT task FROM notification WHERE id=?',(note,)).fetchone() if note else None
        if note is not None and not alert:raise ValueError('This notification is no longer available')
        task=alert['task'] if alert else None
        db.execute('INSERT INTO reply_job VALUES(?,?,?,?,?,?,?,NULL,NULL)',
                   (request,encoded,task,snapshot(db,task),'queued',now,now))
        for prior in db.execute("SELECT payload,feedback FROM reply_job WHERE feedback IS NOT NULL AND status IN ('error','clarify')"):
            if json.loads(prior['payload']).get('notification')==note:
                db.execute('UPDATE notification SET shown=COALESCE(shown,?) WHERE id=?',(now,prior['feedback']))
        title=db.execute('SELECT title FROM task WHERE id=?',(task,)).fetchone() if task else None
        db.execute("INSERT INTO conversation(role,text,at) VALUES('user',?,?)",
                   ((title[0]+'\n' if title else '')+text.strip(),now))
    return {'queued':True,'request':request,'status':'queued'}


def process_one(db, config=None, now=None):
    clock=time.time() if now is None else now
    with db:
        db.execute('BEGIN IMMEDIATE')
        job=db.execute("SELECT * FROM reply_job WHERE status='queued' OR (status='running' AND updated<?) ORDER BY created, rowid LIMIT 1",(clock-120,)).fetchone()
        if not job:return False
        db.execute("UPDATE reply_job SET status='running',updated=? WHERE request=?",(clock,job['request']))
    payload=json.loads(job['payload'])
    try:
        # A crash after application but before acknowledgement must not replay it.
        previous=db.execute('SELECT result FROM notification_reply WHERE request=?',(job['request'],)).fetchone()
        if previous:
            result=json.loads(previous['result'])
        else:
            if snapshot(db,job['task'])!=job['snapshot']:
                raise ValueError('This task changed after you sent the note. Please check it and send the change again.')
            result=replies.reply(db,payload,config,job['created'])
        status='done' if result.get('close') else 'clarify'
    except Exception as exc:
        message=str(exc) if isinstance(exc,ValueError) else 'I couldn’t process that note. Please try again.'
        result={'answer':message};status='error'
    with db:
        feedback=None
        if status in ('error','clarify'):
            feedback=db.execute("INSERT INTO notification(message,mood,reason,created) VALUES(?,'friendly',?,?)",(result['answer'],REASON,time.time())).lastrowid
        db.execute('UPDATE reply_job SET status=?,updated=?,result=?,feedback=? WHERE request=?',
                   (status,time.time(),json.dumps(result),feedback,job['request']))
        title=db.execute('SELECT title FROM task WHERE id=?',(job['task'],)).fetchone()
        db.execute("INSERT INTO conversation(role,text,at) VALUES('assistant',?,?)",((title[0]+'\n' if title else '')+result['answer'],time.time()))
    return True


def run_pending(path, connect, config):
    with _locks_guard:lock=_locks.setdefault(str(path),threading.Lock())
    if not lock.acquire(blocking=False):return
    try:
        with closing(connect(path)) as db:
            for _ in range(20):
                if not process_one(db,config()):break
    finally:lock.release()


def kick(path, connect, config):
    threading.Thread(target=run_pending,args=(path,connect,config),daemon=True,name='paco-reply-inbox').start()


def feedback(db, note):
    job=db.execute('SELECT * FROM reply_job WHERE feedback=?',(note,)).fetchone()
    if not job:return {}
    payload=json.loads(job['payload']);result=json.loads(job['result'])
    latest=db.execute('SELECT result FROM notification_reply WHERE notification IS ? AND created>? ORDER BY id DESC LIMIT 1',
                      (payload.get('notification'),job['created'])).fetchone()
    if latest:
        result=json.loads(latest['result'])
    task=db.execute('SELECT title FROM task WHERE id=?',(job['task'],)).fetchone()
    return dict(task=job['task'],title=task['title'] if task else 'Your reply',nudge='',
                reply_attention=True,reply_notification=payload.get('notification'),
                reply_answer=result['answer'],reply_draft=payload['text'] if job['status']=='error' and not latest else '')
