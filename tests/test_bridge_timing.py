"""Batched latency history keeps stage meanings and bounded query cost."""
from datetime import datetime,timezone
from pathlib import Path
import secrets
import unittest
from unittest.mock import patch
from db import Store
from bridge_timing import timing_history


class TimingTests(unittest.TestCase):
    def setUp(self):
        root=Path(__file__).resolve().parents[1]/'.test-artifacts'/('timing-'+secrets.token_hex(6))
        self.db=Store(root/'test.sqlite3')
        with self.db.tx() as c:
            c.executescript('''CREATE TABLE real_bot_jobs(id TEXT PRIMARY KEY,kind TEXT,state TEXT,created_at TEXT,created_epoch REAL);
                CREATE TABLE wechat_drafts(id TEXT PRIMARY KEY,state TEXT,updated_at TEXT);
                CREATE TABLE chat_reply_parts(job_id TEXT,draft_id TEXT);''')
            for i in range(40):
                c.execute('INSERT INTO real_bot_jobs VALUES(?,?,?,?,?)',(str(i),'chat','sent' if i<39 else 'waiting',self.stamp(1000+i),1000+i))
                for event,offset in [('bridge.submitting',1),('bridge.accepted',2)]+([('bridge.result_received',6)] if i<39 else []):
                    c.execute('INSERT INTO logs(time,level,event,detail) VALUES(?,?,?,?)',(self.stamp(1000+i+offset),'INFO',event,'job='+str(i)))
            for draft,offset in [('part-a',7),('part-b',9)]:
                c.execute('INSERT INTO wechat_drafts VALUES(?,?,?)',(draft,'sent',self.stamp(1000+38+offset)))
                c.execute('INSERT INTO chat_reply_parts VALUES(?,?)',('38',draft))
            c.execute('INSERT INTO logs(time,level,event,detail) VALUES(?,?,?,?)',(self.stamp(1100),'INFO','bridge.submitting','job=38'))

    @staticmethod
    def stamp(n):return datetime.fromtimestamp(n,timezone.utc).isoformat()

    def test_batch_preserves_first_submission_last_part_and_waiting(self):
        with patch('bridge_timing.time.time',return_value=1060),patch.object(self.db,'rows',wraps=self.db.rows) as queries:
            data=timing_history(self.db,40)
        self.assertEqual(queries.call_count,3);self.assertEqual(len(data),40)
        sent=next(x for x in data if x['id']=='38');waiting=data[0]
        self.assertEqual((sent['queue_seconds'],sent['submit_seconds'],sent['bot_roundtrip_seconds'],sent['delivery_seconds']),(1,1,5,3))
        self.assertIsNone(sent['waiting_seconds']);self.assertIsNone(waiting['bot_roundtrip_seconds'])
        self.assertEqual(waiting['waiting_seconds'],20)
        self.assertNotIn('response',sent);self.assertNotIn('detail',sent)

    def test_empty_history_does_not_build_invalid_in_clause(self):
        self.assertEqual(timing_history(self.db,0),[])


if __name__=='__main__':unittest.main()
