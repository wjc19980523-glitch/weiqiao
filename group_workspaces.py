"""Independent per-group business stores sharing one existing native account/Bot.

Each group owns its cursors, rules, context, schedules, drafts and idempotency
records. No account credentials or admin sessions are copied to a group store.
"""
from pathlib import Path
import threading
import time
import uuid

from db import Store, log, now
from integrations import Invalid
from native_connection import NativeWeChatConnection
from real_bridge import RealBotBridge
from service import Service, string
from wechat import ACCOUNT, valid_id


class GroupStore(Store):
    def __init__(self,path,root):
        self.root=root
        super().__init__(path, demo=root.demo)

    def settings(self,c=None):
        # Bot transport is account-wide. Simulator scheduling stays off here.
        return dict(self.root.settings(),auto_chat=False,scheduler=False,real_send=False)


class WorkspaceView:
    def __init__(self,root,store,service,wechat,bridge):
        self.root=root;self.store=store;self.service=service;self.wechat=wechat;self.bridge=bridge

    def __getattr__(self,name):return getattr(self.root,name)


class GroupWorkspaces:
    def __init__(self,server,receiver_restored=False):
        self.root=server;self.db=server.store;self.lock=threading.RLock();self.views={}
        self.receiver_restored=receiver_restored
        with self.db.tx() as c:
            c.execute('''CREATE TABLE IF NOT EXISTS group_workspaces(
                id TEXT PRIMARY KEY,group_id TEXT UNIQUE,wxid TEXT,name TEXT,status TEXT,created_at TEXT)''')
            c.execute('''CREATE TABLE IF NOT EXISTS direct_workspaces(
                id TEXT PRIMARY KEY,group_id TEXT UNIQUE,wxid TEXT,name TEXT,status TEXT,created_at TEXT)''')
        for row in self.registered():
            if row['status']!='ready':continue
            try:self.views[row['id']]=self._open(row)
            except Exception:
                with self.db.tx() as c:log(c,'groups.restore_failed','workspace='+row['id'],'ERROR')

    def items(self):
        with self.lock:return tuple(self.views.items())

    def registered(self):
        return [dict(r,kind=kind) for table,kind in [('group_workspaces','group'),('direct_workspaces','direct')]
                for r in self.db.rows('SELECT * FROM '+table)]

    def _open(self,row,new=False):
        identity=str(uuid.UUID(row['id']))
        direct=row.get('kind')=='direct'
        if not valid_id(row['group_id'],group=not direct) or not valid_id(row['wxid']) or direct and row['group_id']==row['wxid']:raise Invalid('会话绑定记录无效')
        path=Path(self.db.path).parent/(('direct-' if direct else 'group-')+identity+'.sqlite3')
        if not new and not path.is_file():raise Invalid('群数据库缺失；不会创建空库冒充恢复')
        store=GroupStore(path,self.db);service=Service(store)
        wx=NativeWeChatConnection(store,service,self.root.wechat.adapter)
        if new:
            primary=self.root.wechat.profile()
            room={'id':row['group_id'],'local_id':'wechat:'+row['group_id'],'name':row['name']}
            wx.update(wxid=row['wxid'],nickname=primary['nickname'],target=row['group_id'],expected_group=row['name'],
                receive_enabled=False,receive_since=time.time(),rooms=[room],native_cursor=primary.get('native_cursor','0'))
            with store.tx() as c:
                c.execute('INSERT OR IGNORE INTO groups VALUES(?,?,?,?,0,0,0)',(room['local_id'],ACCOUNT,row['name'],0))
            if direct:wx.update(target_kind='direct',direct_enabled=False)
        p=wx.profile()
        if p['wxid']!=row['wxid'] or p['target']!=row['group_id'] or (p.get('target_kind')=='direct')!=direct:raise Invalid('会话数据库绑定不一致')
        # Mirror only the public callback URL for existing restart fail-closed logic.
        with store.tx() as c:
            c.execute('UPDATE connection_profile SET callback_url=? WHERE id=1',(self.root.connections.profile()['callback_url'],))
        bridge=RealBotBridge(store,self.root.connections,wx,receiver_restored=self.receiver_restored,
            async_submit=self.root.bridge.submit_pool is not None)
        bridge.personal.policy_db=self.root.store
        bridge.personal.workspace_id=identity
        if direct:
            from private_todos import PrivateTodos
            bridge.private_todos = PrivateTodos(bridge, self)
        service.real_bridge=bridge
        if getattr(self.root.bridge, 'core_features', None):
            from core_features import CoreFeatures
            CoreFeatures(bridge, self.root.callback_runtime)
        return WorkspaceView(self.root,store,service,wx,bridge)

    def selected(self,identity):
        if not identity or identity=='primary':return self.root
        with self.lock:view=self.views.get(identity)
        if view is None:raise Invalid('群工作区不存在或未恢复；请检查群管理')
        if view.wechat.profile()['wxid']!=self.root.wechat.profile()['wxid']:raise Invalid('当前账号与群工作区不一致')
        return view

    def for_job(self,identity):
        try:identity=str(uuid.UUID(identity))
        except (ValueError,TypeError,AttributeError):raise PermissionError('任务鉴权失败') from None
        found=[view for view in (self.root,*(v for _,v in self.items()))
            if view.store.rows('SELECT id FROM real_bot_jobs WHERE id=?',(identity,))]
        if len(found)!=1:raise PermissionError('任务鉴权失败')
        if found[0] is not self.root and found[0].wechat.profile()['wxid']!=self.root.wechat.profile()['wxid']:
            raise PermissionError('任务账号已改变')
        return found[0].bridge

    def snapshot(self):
        primary=self.root.wechat.profile();registered={r['id']:r for r in self.registered()}
        entries=[]
        for identity,view in (('primary',self.root),*self.items()):
            w=view.wechat.profile();b=view.bridge
            rows=view.store.rows('SELECT enabled,allow_reply,daily FROM groups WHERE id=?',('wechat:'+w['target'],))
            flags=rows[0] if rows else {'enabled':False,'allow_reply':False,'daily':False}
            entries.append({'id':identity,'group_id':w['target'],'name':w['expected_group'] or '尚未选群',
                'kind':w.get('target_kind','group'),
                'receive_enabled':bool(w['receive_enabled'] and flags['enabled']),'online':view.wechat.snapshot()['connected'],
                'chat':b.profile()['mode'] if flags['enabled'] and flags['allow_reply'] else 'off','feedback':b.feedback.profile()['mode'] if flags['enabled'] and flags['allow_reply'] else 'off',
                'reports':b.reports.profile()['mode'] if flags['enabled'] and flags['daily'] else 'off','reminders':bool(b.reminders.profile()['enabled'] and flags['enabled'] and flags['allow_reply']),
                'context':b.context.profile()['enabled'],'documents':b.context.profile()['documents'],
                'media':b.media.profile()['enabled'],'status':'ready',
                'core':b.core_features.snapshot() if hasattr(b,'core_features') else None})
        for identity,row in registered.items():
            if identity not in self.views:entries.append({'id':identity,'group_id':row['group_id'],'name':row['name'],'kind':row['kind'],'status':'paused' if row['status']=='paused' else 'unavailable'})
        known={e['group_id'] for e in entries if e['status']=='ready'}|{r['group_id'] for r in registered.values() if r['status']=='ready'}
        from reporting import DEFAULTS as REPORTS
        report_profile=self.root.bridge.reports.profile()
        return {'items':entries,'available':[r for r in primary['rooms'] if r['id'] not in known],
            'connected':self.root.wechat.snapshot()['connected'],'adapter':self.root.wechat.adapter_kind,'direct_supported':True,
            'feedback_defaults':self.root.bridge.feedback.snapshot(),'report_defaults':{k:report_profile[k] for k in REPORTS}}

    def add(self,d):
        if set(d)!={'group_id','name','features','confirmed'} or d['confirmed'] is not True:raise Invalid('请核对群名称、群 ID 和功能范围')
        gid=string(d,'group_id',128);name=string(d,'name',80);features=string(d,'features',20)
        if not valid_id(gid,group=True) or features not in ('all','chat'):raise Invalid('群 ID 或功能范围无效')
        root=self.root
        with self.lock:
            if root.wechat.adapter_kind!='agent-wechat' or not root.wechat.snapshot()['connected']:raise Invalid('请先连接现有微信小号')
            p=root.wechat.profile()
            if gid==p['target']:return {'id':'primary','duplicate':True}
            existing=self.db.rows('SELECT * FROM group_workspaces WHERE group_id=?',(gid,))
            if existing:
                if existing[0]['id'] in self.views:return {'id':existing[0]['id'],'duplicate':True}
                if existing[0]['status']=='ready':raise Invalid('群数据库未恢复，请检查运行日志；未创建替代空库')
                if existing[0]['wxid']!=p['wxid']:raise Invalid('此前群绑定的账号不一致')
            room=next((r for r in p['rooms'] if r['id']==gid and r['name']==name),None)
            if not room:raise Invalid('请先同步群列表，并核对真实群名称和 ID')
            # Fresh published metadata lookup; not an invitation or history read.
            root.wechat.identity(p['wxid'])
            if not any(r['id']==gid and r['name']==name for r in root.wechat.adapter.groups()):raise Invalid('该群不在小号当前可用群列表，请重新同步')
            managed=bool(getattr(root.bridge,'core_features',None))
            if not managed and (not root.connections.snapshot()['return_verified'] or not root.connections.check()['ready']):raise Invalid('先恢复已有 Cheng 回传连接')
            identity=existing[0]['id'] if existing else str(uuid.uuid4());row=dict(id=identity,group_id=gid,wxid=p['wxid'],name=name)
            with self.db.tx() as c:
                c.execute('INSERT INTO group_workspaces VALUES(?,?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET status=excluded.status,name=excluded.name',(identity,gid,p['wxid'],name,'preparing',now()))
            view=None
            try:
                view=self._open(row,new=True);wx=view.wechat;b=view.bridge
                wx.check();wx.select_group({'group_id':gid,'confirmed':True})
                if managed:
                    b.core_features.reconcile(force=True)
                else:
                    b.configure({'mode':'auto','group_id':gid,'confirmed':True})
                with view.store.tx() as c:
                    c.execute('UPDATE rules SET cooldown=0 WHERE group_id=?',('wechat:'+gid,))
                if not managed:
                    b.context.configure({'enabled':True,'documents':True,'group_id':gid,'confirmed':True})
                    b.media.configure({'enabled':True,'group_id':gid,'confirmed':True})
                b.reminders.configure({'enabled':features=='all','group_id':gid,'confirmed':True})
                if features=='all':
                    from feedback import DEFAULTS as FEEDBACK
                    from reporting import DEFAULTS as REPORTS
                    b.feedback.configure(dict({k:root.bridge.feedback.profile()[k] for k in FEEDBACK},mode='auto',group_id=gid,confirmed=True))
                    b.reports.configure(dict({k:root.bridge.reports.profile()[k] for k in REPORTS},mode='auto',daily_enabled=True,weekly_enabled=True,group_id=gid,confirmed=True))
                with self.db.tx() as c:
                    c.execute("UPDATE group_workspaces SET status='ready' WHERE id=?",(identity,))
                    log(c,'groups.added','workspace='+identity+'; features='+features)
                self.views[identity]=view
            except Exception:
                if view:
                    view.wechat.pause()
                    if view.bridge.submit_pool:view.bridge.submit_pool.shutdown(wait=False,cancel_futures=True)
                with self.db.tx() as c:
                    c.execute("UPDATE group_workspaces SET status='failed' WHERE id=?",(identity,));log(c,'groups.add_failed','workspace='+identity,'ERROR')
                raise Invalid('新群尚未启用；原群保持不变，请检查群工作区日志') from None
            return {'id':identity,'duplicate':False}

    def add_direct(self,d):
        if set(d)!={'contact_id','confirmed'} or d['confirmed'] is not True:raise Invalid('请确认私聊联系人')
        peer=string(d,'contact_id',150)
        if not valid_id(peer):raise Invalid('请选择个人微信联系人')
        root=self.root
        with self.lock:
            wx=root.wechat;p=wx.profile()
            if wx.adapter_kind!='agent-wechat' or not wx.snapshot()['connected']:raise Invalid('请先连接微信')
            wx.identity(p['wxid'])
            if peer==p['wxid']:raise Invalid('请选择另一个微信账号')
            contact=wx.adapter.contact(peer)
            if contact['id']!=peer:raise Invalid('联系人身份不匹配')
            existing=self.db.rows('SELECT * FROM direct_workspaces WHERE group_id=?',(peer,))
            if existing and existing[0]['wxid']!=p['wxid']:raise Invalid('原私聊绑定属于另一个微信账号')
            if existing and existing[0]['id'] in self.views:return {'id':existing[0]['id'],'duplicate':True}
            if existing and existing[0]['status']!='paused':raise Invalid('私聊记录尚未恢复，请查看运行记录')
            identity=existing[0]['id'] if existing else str(uuid.uuid4())
            row=dict(id=identity,group_id=peer,wxid=p['wxid'],name=contact['name'][:80],kind='direct')
            view=None
            try:
                view=self._open(row,new=not existing);b=view.bridge;target=view.wechat
                target.check()
                if not target.snapshot()['connected']:raise Invalid('微信连接已变化，请重试')
                target.update(direct_enabled=True,receive_enabled=True,receive_since=int(time.time()),expected_group=row['name'],
                    rooms=[dict(id=peer,local_id='wechat:'+peer,name=row['name'])])
                with view.store.tx() as c:
                    c.execute('UPDATE groups SET enabled=1,allow_reply=1,daily=0,name=? WHERE id=?',(row['name'],'wechat:'+peer))
                b.core_features.reconcile(force=True)
                b.reminders.configure({'enabled':True,'group_id':peer,'confirmed':True})
                with self.db.tx() as c:
                    c.execute('INSERT INTO direct_workspaces VALUES(?,?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET status=excluded.status,name=excluded.name',
                              (identity,peer,p['wxid'],row['name'],'ready',now()))
                    log(c,'direct.added','workspace='+identity)
                self.views[identity]=view
            except Exception:
                if view:
                    view.wechat.update(direct_enabled=False)
                    view.wechat.pause()
                    if view.bridge.submit_pool:view.bridge.submit_pool.shutdown(wait=False,cancel_futures=True)
                raise
            return {'id':identity,'duplicate':False}

    def stop_direct(self,d):
        if set(d)!={'id','confirmed'} or d['confirmed'] is not True:raise Invalid('请确认停止这条私聊的回复')
        identity=string(d,'id',40)
        with self.lock:
            rows=self.db.rows('SELECT * FROM direct_workspaces WHERE id=?',(identity,))
            if not rows:raise Invalid('私聊不存在')
            if rows[0]['wxid']!=self.root.wechat.profile()['wxid']:raise Invalid('私聊账号已改变')
            view=self.views.get(identity)
            if view:
                with view.bridge.lock,self.root.connections.lock,view.wechat.lock:
                    view.bridge.configure({'mode':'off','group_id':rows[0]['group_id'],'confirmed':True})
                    view.bridge.reminders.configure({'enabled':False,'group_id':rows[0]['group_id'],'confirmed':True})
                    view.wechat.update(direct_enabled=False)
                    view.wechat.pause()
                    with view.store.tx() as c:
                        c.execute("UPDATE real_bot_jobs SET state='cancelled',callback_hash='',detail='私聊已停止，旧结果不再接收或发送' WHERE state IN ('queued','submitting','waiting','uncertain','received','delivering','media_pending')")
                    self.views.pop(identity)
            with self.db.tx() as c:
                c.execute("UPDATE direct_workspaces SET status='paused' WHERE id=?",(identity,))
                log(c,'direct.paused','workspace='+identity+'; records retained')
            if view and view.bridge.submit_pool:view.bridge.submit_pool.shutdown(wait=False,cancel_futures=True)
            return {'ok':True}

    def tick(self,kind):
        for identity,view in self.items():
            try:
                if view.wechat.profile()['wxid']!=self.root.wechat.profile()['wxid']:continue
                if kind=='wechat':
                    if hasattr(view.bridge,'core_features'):view.bridge.core_features.prepare_receive()
                    view.wechat.tick()
                elif kind=='bridge':view.bridge.tick()
                elif kind=='reminders':view.bridge.reminders.tick()
                elif kind=='media':view.bridge.media.worker_tick()
            except Exception:
                with view.store.tx() as c:log(c,'groups.worker_error','worker='+kind,'ERROR')

    def close(self):
        for _,view in self.items():
            if view.bridge.submit_pool:view.bridge.submit_pool.shutdown(wait=False,cancel_futures=True)


def enable_on_start(server,group_id,name,features='chat'):
    """Explicit local-owner CLI action, before workers start; no web auth changes."""
    if server.wechat.adapter_kind!='agent-wechat':raise Invalid('当前接入不支持多群')
    if not valid_id(group_id,group=True):raise Invalid('群 ID 无效')
    server.wechat.check()
    deadline=time.monotonic()+30
    while True:
        server.wechat.sync_groups()
        if not server.wechat.metadata_operation:break
        if time.monotonic()>=deadline:raise Invalid('群同步尚未完成；新群未启用，请稍后从群管理重试')
        time.sleep(.4)
    return server.workspaces.add(dict(group_id=group_id,name=name,features=features,confirmed=True))


def set_daily_send_group(server,group_id):
    """Owner-requested send restriction; leave collection, weekly and chat intact."""
    views=[server,*[view for _,view in server.workspaces.items()]]
    if not valid_id(group_id,group=True) or not any(v.wechat.profile()['target']==group_id for v in views):
        raise Invalid('日报目标不是已接入的群；未修改任何群配置')
    for view in views:
        b=view.bridge
        with b.lock,b.connections.lock,b.wechat.lock,view.store.tx() as c:
            p=b.reports.profile(c);p['daily_send']=view.wechat.profile()['target']==group_id
            b.reports.save(c,p)
            log(c,'reports.daily_send_configured','daily_send='+str(p['daily_send']))
