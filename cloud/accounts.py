"""Portal accounts only. No chat, WeChat login or Grok key in this database."""
from contextlib import contextmanager
import hashlib
import hmac
import re
import secrets
import sqlite3
import time
from pathlib import Path
from cloud.http_common import Error


def username(value):
    if not isinstance(value, str) or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.-]{2,31}', value):
        raise Error(400, '用户名需为 3–32 位字母、数字、点、横线或下划线')
    return value.lower()


def password(value):
    if not isinstance(value, str) or not 12 <= len(value) <= 128 or not value.strip():
        raise Error(400, '密码需要 12–128 个字符')
    return value


def digest(value):
    return hashlib.sha256(value.encode()).hexdigest()


def password_hash(value, salt):
    return hashlib.scrypt(value.encode(), salt=bytes.fromhex(salt), n=32768, r=8, p=1, maxmem=64*1024*1024).hex()


class Accounts:
    def __init__(self, path, slots):
        self.path, self.slots = Path(path), slots
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.tx() as c:
            c.executescript('''
                PRAGMA journal_mode=WAL;
                CREATE TABLE IF NOT EXISTS users(
                    id TEXT PRIMARY KEY, username TEXT UNIQUE NOT NULL, salt TEXT NOT NULL,
                    password TEXT NOT NULL, role TEXT NOT NULL CHECK(role IN ('admin','member')),
                    slot TEXT UNIQUE, enabled INTEGER NOT NULL DEFAULT 1,
                    must_change INTEGER NOT NULL DEFAULT 1, created REAL NOT NULL);
                CREATE TABLE IF NOT EXISTS sessions(
                    hash TEXT PRIMARY KEY, user_id TEXT NOT NULL REFERENCES users(id),
                    csrf TEXT NOT NULL, expires REAL NOT NULL);
                CREATE TABLE IF NOT EXISTS limits(key TEXT PRIMARY KEY, failures INTEGER, until REAL, last REAL);
                CREATE TABLE IF NOT EXISTS audit(id INTEGER PRIMARY KEY, time REAL, actor TEXT, action TEXT, target TEXT);
            ''')
        self.dummy_salt = '00'*16
        self.dummy_hash = password_hash(secrets.token_urlsafe(32), self.dummy_salt)

    @contextmanager
    def tx(self):
        c = sqlite3.connect(self.path, timeout=15)
        c.row_factory = sqlite3.Row
        c.execute('PRAGMA foreign_keys=ON')
        c.execute('BEGIN IMMEDIATE')
        try:
            yield c
            c.commit()
        except Exception:
            c.rollback()
            raise
        finally:
            c.close()

    @staticmethod
    def audit(c, actor, action, target):
        c.execute('INSERT INTO audit(time,actor,action,target) VALUES(?,?,?,?)', (time.time(), actor, action, target))

    def bootstrap(self, name, secret):
        name, secret = username(name), password(secret)
        salt = secrets.token_hex(16)
        hashed = password_hash(secret, salt)
        with self.tx() as c:
            if c.execute("SELECT 1 FROM users WHERE role='admin'").fetchone():
                raise Error(409, '管理员已存在，初始化不会覆盖原账号')
            identity = secrets.token_hex(16)
            c.execute('INSERT INTO users VALUES(?,?,?,?,?,?,1,0,?)', (identity, name, salt, hashed, 'admin', None, time.time()))
            self.audit(c, identity, 'bootstrap', identity)

    @staticmethod
    def mint(c, identity):
        token, csrf = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
        c.execute('DELETE FROM sessions WHERE expires < ?', (time.time(),))
        c.execute('INSERT INTO sessions VALUES(?,?,?,?)', (digest(token), identity, csrf, time.time()+43200))
        return token, csrf

    def login(self, name, secret, ip):
        if not isinstance(name, str) or not isinstance(secret, str) or len(name) > 128 or len(secret) > 128:
            raise Error(403, '用户名或密码错误')
        name = name.lower()
        keys = ['ip:'+digest(ip), 'name:'+digest(name)]
        now = time.time()
        # Limit by both account and address; persist across process restarts.
        with self.tx() as c:
            for key in keys:
                row = c.execute('SELECT * FROM limits WHERE key=?', (key,)).fetchone()
                if row and row['until'] > now:
                    raise Error(429, '登录尝试过多，请 5 分钟后再试')
            user = c.execute('SELECT * FROM users WHERE username=?', (name,)).fetchone()
            actual = password_hash(secret, user['salt'] if user else self.dummy_salt)
            valid = hmac.compare_digest(actual, user['password'] if user else self.dummy_hash) and user and user['enabled']
            if not valid:
                for key in keys:
                    row = c.execute('SELECT * FROM limits WHERE key=?', (key,)).fetchone()
                    failures = (row['failures'] if row and row['last'] > now-300 else 0)+1
                    c.execute('INSERT OR REPLACE INTO limits VALUES(?,?,?,?)', (key, failures, now+300 if failures>=5 else 0, now))
                c.execute('DELETE FROM limits WHERE last < ?', (now-86400,))
                result = None
            else:
                for key in keys:
                    c.execute('DELETE FROM limits WHERE key=?', (key,))
                result = self.mint(c, user['id'])
                self.audit(c, user['id'], 'login', user['id'])
        if result is None:
            raise Error(403, '用户名或密码错误')
        return result

    def session(self, token):
        if not isinstance(token, str) or not re.fullmatch('[A-Za-z0-9_-]{43}', token):
            return None
        with self.tx() as c:
            row = c.execute('''SELECT u.*,s.csrf,s.hash FROM users u JOIN sessions s ON s.user_id=u.id
                WHERE s.hash=? AND s.expires>? AND u.enabled=1''', (digest(token), time.time())).fetchone()
            return dict(row) if row else None

    def logout(self, token):
        with self.tx() as c:
            c.execute('DELETE FROM sessions WHERE hash=?', (digest(token),))

    def require_admin(self, c, actor):
        if not c.execute("SELECT 1 FROM users WHERE id=? AND role='admin' AND enabled=1", (actor,)).fetchone():
            raise Error(403, '仅管理员可以操作')

    def create(self, actor, name, secret):
        name, secret = username(name), password(secret)
        salt = secrets.token_hex(16)
        hashed = password_hash(secret, salt)
        with self.tx() as c:
            self.require_admin(c, actor)
            used = {r[0] for r in c.execute('SELECT slot FROM users WHERE slot IS NOT NULL')}
            slot = next((s for s in self.slots if s not in used), None)
            if slot is None:
                raise Error(409, '试用名额已满；停用账号会保留其数据和名额')
            if c.execute('SELECT 1 FROM users WHERE username=?', (name,)).fetchone():
                raise Error(409, '用户名已存在')
            identity = secrets.token_hex(16)
            c.execute('INSERT INTO users VALUES(?,?,?,?,?,?,1,1,?)', (identity, name, salt, hashed, 'member', slot, time.time()))
            self.audit(c, actor, 'create', identity)
            return identity

    def set_enabled(self, actor, identity, enabled):
        if type(enabled) is not bool:
            raise Error(400, '账号状态无效')
        with self.tx() as c:
            self.require_admin(c, actor)
            user = c.execute("SELECT * FROM users WHERE id=? AND role='member'", (identity,)).fetchone()
            if not user:
                raise Error(404, '使用账号不存在')
            c.execute('UPDATE users SET enabled=? WHERE id=?', (int(enabled), identity))
            c.execute('DELETE FROM sessions WHERE user_id=?', (identity,))
            self.audit(c, actor, 'enable' if enabled else 'disable', identity)
            return user['slot']

    def reset(self, actor, identity, secret):
        secret = password(secret)
        salt = secrets.token_hex(16)
        hashed = password_hash(secret, salt)
        with self.tx() as c:
            self.require_admin(c, actor)
            if not c.execute("SELECT 1 FROM users WHERE id=? AND role='member'", (identity,)).fetchone():
                raise Error(404, '使用账号不存在')
            c.execute('UPDATE users SET salt=?, password=?, must_change=1 WHERE id=?', (salt, hashed, identity))
            c.execute('DELETE FROM sessions WHERE user_id=?', (identity,))
            self.audit(c, actor, 'reset_password', identity)

    def change_password(self, identity, old, new):
        new = password(new)
        if new == old:
            raise Error(400, '新密码不能与原密码相同')
        if not isinstance(old, str) or len(old)>128:
            raise Error(400, '原密码无效')
        salt = secrets.token_hex(16)
        hashed = password_hash(new, salt)
        with self.tx() as c:
            user = c.execute('SELECT * FROM users WHERE id=? AND enabled=1', (identity,)).fetchone()
            if not user or not hmac.compare_digest(password_hash(old, user['salt']), user['password']):
                raise Error(403, '原密码错误')
            c.execute('UPDATE users SET salt=?,password=?,must_change=0 WHERE id=?', (salt, hashed, identity))
            c.execute('DELETE FROM sessions WHERE user_id=?', (identity,))
            self.audit(c, identity, 'change_password', identity)
            return self.mint(c, identity)

    def members(self):
        with self.tx() as c:
            return [dict(r) for r in c.execute("SELECT id,username,slot,enabled,must_change,created FROM users WHERE role='member' ORDER BY created")]

    def active(self, slot):
        with self.tx() as c:
            return bool(c.execute("SELECT 1 FROM users WHERE slot=? AND role='member' AND enabled=1 AND must_change=0", (slot,)).fetchone())
