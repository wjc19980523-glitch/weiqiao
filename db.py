"""Local SQLite store. All business mutations use BEGIN IMMEDIATE."""
import json
import os
import sqlite3
import threading
from contextlib import contextmanager
from pathlib import Path
from datetime import datetime, timezone


def now():
    return datetime.now(timezone.utc).isoformat(timespec='seconds')


DEFAULTS = {'auto_chat': False, 'scheduler': False, 'real_send': False,
            'bot_mode': 'mock', 'webhook_url': '', 'timeout': 10, 'max_attempts': 3,
            'text_field': 'text', 'correlation_field': 'correlation_id',
            'response_field': 'text'}


class ClosingConnection(sqlite3.Connection):
    def __exit__(self, *args):
        try:
            return super().__exit__(*args)
        finally:
            self.close()


class Store:
    def __init__(self, path, *, demo=False):
        self.path = str(path)
        self.demo = demo
        self._local = threading.local()
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        with self.connect() as c:
            c.executescript('''
            PRAGMA journal_mode=WAL;
            CREATE TABLE IF NOT EXISTS admin(id INTEGER PRIMARY KEY CHECK(id=1), username TEXT, salt TEXT, password TEXT);
            CREATE TABLE IF NOT EXISTS sessions(token TEXT PRIMARY KEY, csrf TEXT, expires REAL);
            CREATE TABLE IF NOT EXISTS auth_limits(ip TEXT PRIMARY KEY, failures INTEGER, until REAL);
            CREATE TABLE IF NOT EXISTS settings(id INTEGER PRIMARY KEY CHECK(id=1), value TEXT);
            CREATE TABLE IF NOT EXISTS accounts(id TEXT PRIMARY KEY, name TEXT, adapter TEXT, status TEXT, self_id TEXT);
            CREATE TABLE IF NOT EXISTS groups(id TEXT PRIMARY KEY, account_id TEXT REFERENCES accounts(id), name TEXT, simulated INTEGER, enabled INTEGER, allow_reply INTEGER, daily INTEGER);
            CREATE TABLE IF NOT EXISTS rules(id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT, group_id TEXT REFERENCES groups(id), enabled INTEGER, mention_only INTEGER, keyword TEXT, cooldown INTEGER, last_trigger REAL DEFAULT 0);
            CREATE TABLE IF NOT EXISTS messages(id INTEGER PRIMARY KEY AUTOINCREMENT, external_id TEXT, account_id TEXT REFERENCES accounts(id), group_id TEXT REFERENCES groups(id), sender_id TEXT, type TEXT, text TEXT, mentioned INTEGER, is_self INTEGER, origin TEXT, direction TEXT, status TEXT, timestamp TEXT, received_at TEXT, correlation_id TEXT, UNIQUE(account_id,external_id));
            CREATE INDEX IF NOT EXISTS messages_filter ON messages(account_id,group_id,timestamp);
            CREATE TABLE IF NOT EXISTS jobs(id TEXT PRIMARY KEY, message_id INTEGER UNIQUE REFERENCES messages(id), state TEXT, attempts INTEGER DEFAULT 0, next_at REAL DEFAULT 0, deadline REAL DEFAULT 0, request TEXT, response TEXT, error TEXT, created_at TEXT);
            CREATE TABLE IF NOT EXISTS tasks(id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT, group_id TEXT REFERENCES groups(id), enabled INTEGER, time TEXT, timezone TEXT, prompt TEXT);
            CREATE TABLE IF NOT EXISTS reports(id INTEGER PRIMARY KEY AUTOINCREMENT, task_id INTEGER REFERENCES tasks(id), date TEXT, text TEXT, mode TEXT, created_at TEXT, UNIQUE(task_id,date));
            CREATE TABLE IF NOT EXISTS logs(id INTEGER PRIMARY KEY AUTOINCREMENT, time TEXT, level TEXT, event TEXT, detail TEXT);
            CREATE TABLE IF NOT EXISTS connection_profile(id INTEGER PRIMARY KEY CHECK(id=1), name TEXT, callback_url TEXT);
            CREATE TABLE IF NOT EXISTS connection_tests(id TEXT PRIMARY KEY, fingerprint TEXT, state TEXT, detail TEXT, result TEXT, callback_hash TEXT, created_at TEXT, updated_at TEXT, deadline REAL);
            ''')
            c.execute('INSERT OR IGNORE INTO settings VALUES(1,?)', (json.dumps(DEFAULTS),))
            c.execute("INSERT OR IGNORE INTO connection_profile VALUES(1,'微信机器人（Cheng）','')")
            if demo:
                c.execute("INSERT OR IGNORE INTO accounts VALUES('sim-account','本地演示账号','simulator','模拟模式','sim-self')")
            c.execute("INSERT OR IGNORE INTO accounts VALUES('wechat-pending','待接入微信小号','unconfigured','未连接','')")
            if demo:
                c.execute("INSERT OR IGNORE INTO groups VALUES('sim-group','sim-account','机器人试验群',1,1,1,1)")
                if not c.execute('SELECT 1 FROM rules').fetchone():
                    c.execute("INSERT INTO rules(name,group_id,enabled,mention_only,keyword,cooldown) VALUES('仅 @ 我的演示规则','sim-group',1,1,'',10)")
                if not c.execute('SELECT 1 FROM tasks').fetchone():
                    c.execute("INSERT INTO tasks(name,group_id,enabled,time,timezone,prompt) VALUES('试验群日报','sim-group',0,'21:00','Asia/Shanghai','总结主要话题、待办和未解决的问题。')")
        if not demo:
            self.remove_demo_data()

    def remove_demo_data(self):
        """Migrate by adapter/provenance, never by a real group's display name."""
        if not self.rows("SELECT id FROM accounts WHERE adapter='simulator'") and not self.rows('SELECT id FROM groups WHERE simulated=1'):
            return
        import uuid
        backup = Path(self.path).parent/'backups'/('before-demo-cleanup-'+uuid.uuid4().hex+'.sqlite3')
        backup.parent.mkdir(exist_ok=True)
        with self.connect() as source, sqlite3.connect(backup) as target:
            source.backup(target)
        with self.tx() as c:
            c.execute("CREATE TEMP TABLE demo_groups AS SELECT id FROM groups WHERE simulated=1 OR account_id IN (SELECT id FROM accounts WHERE adapter='simulator')")
            c.execute("CREATE TEMP TABLE demo_messages AS SELECT id FROM messages WHERE group_id IN (SELECT id FROM demo_groups) OR account_id IN (SELECT id FROM accounts WHERE adapter='simulator')")
            c.execute("DELETE FROM jobs WHERE message_id IN (SELECT id FROM demo_messages)")
            c.execute("DELETE FROM messages WHERE id IN (SELECT id FROM demo_messages)")
            c.execute("DELETE FROM reports WHERE task_id IN (SELECT id FROM tasks WHERE group_id IN (SELECT id FROM demo_groups))")
            c.execute("DELETE FROM tasks WHERE group_id IN (SELECT id FROM demo_groups)")
            c.execute("DELETE FROM rules WHERE group_id IN (SELECT id FROM demo_groups)")
            c.execute("DELETE FROM groups WHERE id IN (SELECT id FROM demo_groups)")
            c.execute("DELETE FROM accounts WHERE adapter='simulator'")
            c.execute("DELETE FROM logs WHERE (event='message.received' AND detail LIKE '%simulated=1%') OR (event='rule.evaluated' AND detail GLOB 'message=[0-9]*' AND CAST(substr(detail,9,instr(detail,';')-9) AS INTEGER) IN (SELECT id FROM demo_messages))")
            settings=json.loads(c.execute('SELECT value FROM settings WHERE id=1').fetchone()[0])
            settings.update(auto_chat=False,scheduler=False)
            c.execute('UPDATE settings SET value=? WHERE id=1',(json.dumps(settings),))
            log(c,'platform.cleaned','已移除旧演示数据；真实账号记录保留')

    def connect(self):
        c = sqlite3.connect(self.path, timeout=15, factory=ClosingConnection)
        c.row_factory = sqlite3.Row
        c.execute('PRAGMA foreign_keys=ON')
        return c

    @contextmanager
    def tx(self):
        c = self.connect()
        try:
            c.execute('BEGIN IMMEDIATE')
            yield c
            c.commit()
        except BaseException:
            c.rollback()
            raise
        finally:
            c.close()

    def rows(self, sql, args=()):
        if os.name != 'nt':
            c = getattr(self._local, 'reader', None)
            if c is None:
                c = sqlite3.connect(self.path, timeout=15, isolation_level=None)
                c.row_factory = sqlite3.Row
                c.execute('PRAGMA query_only=ON')
                self._local.reader = c
            cur = c.execute(sql, args)
            try:
                return [dict(x) for x in cur.fetchall()]
            finally:
                cur.close()
        with self.connect() as c:
            return [dict(x) for x in c.execute(sql, args)]

    def settings(self, c=None):
        if c is not None:
            return json.loads(c.execute('SELECT value FROM settings WHERE id=1').fetchone()[0])
        return json.loads(self.rows('SELECT value FROM settings WHERE id=1')[0]['value'])


def log(c, event, detail='', level='INFO'):
    # Only developer-controlled reason codes, IDs and counts belong here. Never secrets or payloads.
    c.execute('INSERT INTO logs(time,level,event,detail) VALUES(?,?,?,?)', (now(), level, event, detail))
