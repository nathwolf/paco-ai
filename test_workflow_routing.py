import json
import sqlite3
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import Mock, patch
from datetime import datetime
from zoneinfo import ZoneInfo

import models, jev, replies, workflow_usage as usage


class Routing(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.addCleanup(setattr,usage,'ledger',usage.ledger)
        usage.configure(Path(tmp.name)/'usage.db')
        self.config={'provider':'codex_cli','allowed_sources':['chat']}

    def test_budget_serializes_reservations_and_direct_requests_still_work(self):
        usage.save(dict(cap=2,zdr=False,routes=usage.DEFAULT['routes']),None)
        def call(_):
            try:
                usage.start('completion','codex_cli','')
                return True
            except usage.BudgetReached:
                return False
        with ThreadPoolExecutor(8) as pool:self.assertEqual(sum(pool.map(call,range(10))),2)
        self.assertIsNotNone(usage.start('direct message','codex_cli',''))

    def test_usage_survives_malformed_model_answer_and_counts_unknown(self):
        with patch('shutil.which',return_value='/bin/codex'):
            with self.assertRaises(ValueError):
                models.complete(self.config,'s',{},'chat',runner=lambda *a:('oops','/missing',{'input_tokens':32}))
            models.complete(self.config,'s',{},'chat',runner=lambda *a:('{}','/missing'))
        row=usage.report(7)['rows'][0]
        self.assertEqual((row['calls'],row['inputs'],row['unmetered'],row['errors']),(2,32,1,1))
        self.assertIsNone(row['estimate'])

    def test_jev_cache_and_shadow_preserve_baseline(self):
        with patch('models.secret',return_value='test-key'):
            usage.save(dict(cap=10,zdr=True,routes={**usage.DEFAULT['routes'],'gmail':'shadow'}),None)
        response=Mock()
        response.__enter__=Mock(return_value=response)
        response.__exit__=Mock(return_value=False)
        response.read.return_value=json.dumps({'model':jev.MODEL,'usage':{'input_tokens':100},
            'answers':{'decision':{'choice':'information','confidence':.99,'probabilities':{'information':.99}}}}).encode()
        extract=Mock(return_value={'actions':[{'kind':'add'}]})
        with patch('models.secret',return_value='test-key'),patch('urllib.request.urlopen',return_value=response) as request:
            for _ in range(2):
                self.assertEqual(jev.triage('gmail',[{'text':'A short note'}],extract),extract.return_value)
            request.assert_called_once()
            self.assertEqual(extract.call_count,2)
        self.assertEqual(usage.report(7)['comparisons'][0]['agreements'],0)
        self.assertAlmostEqual(usage.report(7)['rows'][0]['estimate'],.0000042)

    def test_unavailable_jev_or_truncated_text_reaches_full_extractor(self):
        result={'actions':[{'kind':'add'}]}
        with patch('jev.route',return_value='live'),patch('jev.choose',return_value=None):
            self.assertEqual(jev.triage('gmail',[{'text':'a'}],lambda:result),result)
        with patch('jev.route',return_value='live'),patch('jev.choose',return_value=('live','hash','information',1)):
            self.assertEqual(jev.triage('gmail',[{'text':'a'*510}],lambda:result),result)
            self.assertEqual(jev.triage('gmail',[{'text':'a'}],lambda:result,protected=True),result)

    def test_live_verification_preserves_uncertainty_and_retries_outages(self):
        with patch('jev.route',return_value='live'),patch('jev.choose',return_value=('live','hash','step',.999)):
            self.assertFalse(jev.verify_pair({'title':'Research backend'},{'title':'Deliver backend'},'duplicate'))
        with patch('jev.route',return_value='live'),patch('jev.choose',return_value=None):
            with self.assertRaisesRegex(ValueError,'unavailable'):
                jev.completion_comparison({'title':'Send forms'},{},True)

    def test_cannot_promote_without_comparisons(self):
        with patch('models.secret',return_value='key'):
            usage.save(dict(cap=10,zdr=True,routes={**usage.DEFAULT['routes'],'completion':'shadow'}),None)
            with patch('jev.choose',side_effect=[('shadow','key','pending',1),('shadow','key','completed',1)]):
                with self.assertRaisesRegex(ValueError,'comparisons'):
                    usage.save(dict(cap=10,zdr=True,routes={**usage.DEFAULT['routes'],'completion':'live'}),None)
        self.assertEqual(usage.settings()['routes']['completion'],'shadow')

    def test_monday_reply_uses_submission_zone_across_dateline(self):
        zone=ZoneInfo('Pacific/Auckland')
        now=datetime(2026,11,30,0,10,tzinfo=zone).timestamp()
        result=replies.local_intent('leave this for next week',now,zone)
        target=datetime.fromisoformat(result['remind_at']).astimezone(zone)
        self.assertEqual((target.month,target.day,target.hour),(12,7,9))
