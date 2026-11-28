from contextlib import closing
from datetime import datetime
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import json
import uuid
import app,paco,replies,reply_jobs

class Inbox(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.path=Path(self.tmp.name)/'tasks'
        self.db=paco.connect(self.path);app.initialize(self.db)
        self.now=datetime(2026,11,28,11).timestamp()
        with self.db:
            self.db.execute("INSERT INTO task VALUES(1,'Renew permit',3,'open',0,0)")
            self.db.execute("INSERT INTO details VALUES(1,'',30,1806443940)")
            self.db.execute("INSERT INTO notification VALUES(1,1,'Renew permit','friendly','Ready',?,NULL)",(self.now,))
    def tearDown(self):self.db.close();self.tmp.cleanup()
    def note(self,text='Move it to 2 January',**kw):
        return dict(notification=1,text=text,request=uuid.uuid4().hex,**kw)
    def task(self):return dict(self.db.execute('SELECT * FROM task WHERE id=1').fetchone())

    def test_receipt_is_durable_and_no_inference_before_acceptance(self):
        note=self.note('Move 3rd of January and call it "Permit documents"')
        with patch('models.quick_reply') as model:
            receipt=reply_jobs.enqueue(self.db,note,self.now)
            model.assert_not_called()
        self.assertTrue(receipt['queued']);self.assertEqual(self.task()['due'],0)
        self.db.close();self.db=paco.connect(self.path)
        with patch('models.quick_reply',side_effect=AssertionError('Must execute locally')):
            self.assertTrue(reply_jobs.process_one(self.db,{},self.now))
        self.assertEqual(self.task()['title'],'Permit documents')
        self.assertEqual(self.task()['due'],datetime(2027,1,3,9).timestamp())
        self.assertEqual(self.db.execute('SELECT deadline FROM details').fetchone()[0],1806443940)
        self.assertEqual(self.db.execute('SELECT count(*) FROM notification').fetchone()[0],1)
        self.assertEqual(self.db.execute("SELECT count(*) FROM conversation WHERE role='assistant'").fetchone()[0],1)
        state=app.state(self.db)['tasks'][0]
        self.assertEqual(state['remind_at'],datetime(2027,1,3,9).timestamp())

    def test_duplicate_receipt_and_crash_recovery_apply_once(self):
        note=self.note()
        reply_jobs.enqueue(self.db,note,self.now);reply_jobs.enqueue(self.db,note,self.now)
        self.assertEqual(self.db.execute('SELECT count(*) FROM reply_job').fetchone()[0],1)
        with self.assertRaises(ValueError):reply_jobs.enqueue(self.db,dict(note,text='Done'),self.now)
        # Simulate a crash after mutation, before the job acknowledgement.
        replies.reply(self.db,note,{},self.now)
        with self.db:self.db.execute("UPDATE reply_job SET status='running',updated=?",(self.now-121,))
        reply_jobs.process_one(self.db,{},self.now)
        self.assertEqual(self.db.execute('SELECT count(*) FROM intervention').fetchone()[0],1)
        self.assertEqual(self.db.execute('SELECT status FROM reply_job').fetchone()[0],'done')

    def test_changed_task_returns_original_note_without_overwriting(self):
        note=self.note();reply_jobs.enqueue(self.db,note,self.now)
        with self.db:self.db.execute("UPDATE task SET title='New title' WHERE id=1")
        reply_jobs.process_one(self.db,{},self.now)
        self.assertEqual(self.task()['title'],'New title');self.assertEqual(self.task()['due'],0)
        row=self.db.execute('SELECT * FROM notification WHERE id>1').fetchone()
        value=app.banner_payload(self.db,row,self.now)
        self.assertTrue(value['reply_attention'])
        self.assertEqual(value['reply_notification'],1)
        self.assertEqual(value['reply_draft'],note['text'])

    def test_failure_and_clarification_are_recoverable(self):
        for result in (ValueError('Model unavailable'),({'intent':{'kind':'clarify'},'answer':'Which date?'},{})):
            with self.subTest(result=result):
                note=self.note('Could we park it until later?');reply_jobs.enqueue(self.db,note,self.now)
                with patch('models.quick_reply',side_effect=result if isinstance(result,Exception) else None,return_value=result):
                    reply_jobs.process_one(self.db,{'provider':'codex_cli'},self.now)
                job=self.db.execute('SELECT * FROM reply_job WHERE request=?',(note['request'],)).fetchone()
                self.assertIn(job['status'],('error','clarify'))
                feedback=reply_jobs.feedback(self.db,job['feedback'])
                self.assertEqual(feedback['reply_notification'],1)
                self.assertEqual(feedback['reply_draft'],note['text'] if isinstance(result,Exception) else '')
                self.assertEqual(self.task()['due'],0)

    def test_wrong_model_date_cannot_partially_rename_or_move(self):
        note=self.note('Could you move this to 2 January at ten and call it "Permit documents"?')
        reply_jobs.enqueue(self.db,note,self.now)
        with patch('models.quick_reply',return_value=({'intent':{'kind':'edit','title':'Permit documents','remind_at':'2027-03-02T10:00:00+01:00'}},{})):
            reply_jobs.process_one(self.db,{'provider':'codex_cli'},self.now)
        self.assertEqual(self.task()['title'],'Renew permit');self.assertEqual(self.task()['due'],0)
        self.assertEqual(self.db.execute('SELECT status FROM reply_job').fetchone()[0],'error')
        self.assertEqual(self.db.execute('SELECT count(*) FROM notification_reply').fetchone()[0],0)

    def test_named_year_and_quoted_month_title(self):
        self.assertEqual(replies.local_intent('move it to January 2027',self.now)['remind_at'],datetime(2027,1,1,9).astimezone().isoformat())
        intent=replies.local_intent('move it to 2 January and call it "March planning"',self.now)
        self.assertEqual(intent['title'],'March planning')
        with self.assertRaises(ValueError):replies.local_intent('move it to 31 February',self.now)
