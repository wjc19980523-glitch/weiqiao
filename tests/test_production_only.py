"""Remove demo provenance only; retain real accounts even with test-like names."""
import json
from pathlib import Path
import secrets
import threading
import unittest

from app import ConsoleServer
from db import Store, now
import test_platform as helpers


class ProductionOnlyTests(unittest.TestCase):
    request=helpers.PlatformTests.request
    login=helpers.PlatformTests.login

    def setUp(self):
        self.directory=helpers.ARTIFACTS/('production-'+secrets.token_hex(6))
        self.directory.mkdir(parents=True)

    def server(self):
        self.server=ConsoleServer(0,self.directory)
        self.db=self.server.store
        self.thread=threading.Thread(target=self.server.serve_forever,daemon=True);self.thread.start()
        self.cookie='';self.csrf='';self.password=secrets.token_urlsafe(24)
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)

    def test_new_install_and_restart_do_not_seed_demo(self):
        path=self.directory/'console.sqlite3'
        for _ in range(2):
            db=Store(path)
            self.assertEqual(db.rows("SELECT * FROM accounts WHERE adapter='simulator'"),[])
            self.assertEqual(db.rows('SELECT * FROM groups'),[])
            self.assertEqual(db.rows('SELECT * FROM tasks'),[])

    def test_migration_backs_up_demo_and_preserves_real_records_and_names(self):
        path=self.directory/'console.sqlite3';db=Store(path,demo=True)
        with db.tx() as c:
            c.execute("INSERT INTO accounts VALUES('real','真实账号','agent-wechat','online','wxid_real')")
            c.execute("INSERT INTO groups VALUES('real-group','real','AI机器人测试群',0,1,1,1)")
            for mid,account,group in [(1,'sim-account','sim-group'),(2,'real','real-group')]:
                c.execute('INSERT INTO messages(id,account_id,group_id,external_id,text,timestamp) VALUES(?,?,?,?,?,?)',
                          (mid,account,group,str(mid),'内容含测试并不代表模拟数据',now()))
            c.execute("INSERT INTO jobs(id,message_id,state) VALUES('demo-job',1,'completed')")
            c.execute("INSERT INTO reports(task_id,date,text) VALUES(1,'2026-11-16','演示报告')")
            c.execute("INSERT INTO tasks(name,group_id) VALUES('真实任务','real-group')")
            c.execute("INSERT INTO rules(name,group_id) VALUES('真实规则','real-group')")
            c.execute("INSERT INTO logs(time,event,detail) VALUES(?,?,?)",(now(),'rule.evaluated','message=1; reason=matched_mock'))
            c.execute("INSERT INTO logs(time,event,detail) VALUES(?,?,?)",(now(),'rule.evaluated','message=2; reason=queued_real_bot'))
        before=db.rows("SELECT * FROM messages WHERE account_id='real'")
        db=Store(path)
        self.assertEqual(db.rows('SELECT * FROM messages'),before)
        self.assertEqual(db.rows('SELECT name FROM groups'),[{'name':'AI机器人测试群'}])
        self.assertEqual(db.rows('SELECT name FROM tasks'),[{'name':'真实任务'}])
        self.assertEqual(db.rows('SELECT name FROM rules'),[{'name':'真实规则'}])
        self.assertEqual(db.rows('SELECT * FROM reports'),[])
        self.assertEqual(db.rows('SELECT * FROM jobs'),[])
        self.assertEqual(db.rows('PRAGMA foreign_key_check'),[])
        self.assertEqual(db.rows("SELECT detail FROM logs WHERE event='rule.evaluated'"),[{'detail':'message=2; reason=queued_real_bot'}])
        backups=list((self.directory/'backups').glob('before-demo-cleanup-*.sqlite3'))
        self.assertEqual(len(backups),1)
        Store(path)
        self.assertEqual(len(list((self.directory/'backups').glob('*.sqlite3'))),1)

    def test_production_api_has_no_simulator_or_synthetic_workbench(self):
        self.server();self.login()
        state=self.request('/api/state')[1]
        self.assertTrue(state['production'])
        self.assertEqual(state['accounts'],[])
        self.assertEqual(state['groups'],[])
        for path in ('/api/simulate','/api/mock-bot','/api/inbound','/api/bot/callback',
                     '/api/tasks','/api/reports/preview','/api/rules','/api/bridge/capability-test',
                     '/api/media/test','/api/real-reports/sample'):
            self.assertEqual(self.request(path,{})[0],404,path)
        self.assertEqual(self.request('/api/settings',{'scheduler':True})[0],400)
        self.assertEqual(self.request('/api/connection/config',{'mode':'mock'})[0],400)
        self.assertEqual(self.request('/api/connection/check',{})[0],200)
        self.assertEqual(self.request('/core.js')[0],200)


if __name__=='__main__':unittest.main()
