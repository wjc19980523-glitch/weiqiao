"""Self-service connection jobs. No chat messages or cloud tests run on page reads."""
import json
from pathlib import Path
import threading
import time
import uuid
from urllib.parse import urlsplit

from db import log
from integrations import Invalid
from runtime_platform import UnsupportedPlatform
from service import string


class ConnectionSetup:
    def __init__(self,server):
        self.s=server
        self.lock=threading.RLock()
        self.jobs={}
        self.threads=[]
        self.awaiting_groups=False
        self.path=Path(server.store.path).parent/'connection-setup.json'

    def receiver_ready(self):
        url=self.s.connections.profile()['callback_url']
        if not url:return False
        if (urlsplit(url).hostname or '').endswith('.trycloudflare.com'):
            r=self.s.callback_runtime.snapshot()
            return bool(r['running'] and r['callback_url']==url)
        return self.s.callback_runtime.gateway is not None

    def snapshot(self):
        with self.lock:jobs={k:dict(v) for k,v in self.jobs.items()}
        c=self.s.connections.snapshot();w=self.s.wechat.snapshot();ready=self.receiver_ready()
        runtime=self.s.callback_runtime.snapshot()
        return {'jobs':jobs,'wechat':w,'connection':c,'receiver_ready':ready,
                'receiver_detail':runtime.get('detail','') if not ready else '',
                'bot_ready':bool(c['return_verified'] and ready),'temporary':(urlsplit(c['callback_url']).hostname or '').endswith('.trycloudflare.com'),
                'flow':self.message_flow(),'callback_history':getattr(self.s.callback_runtime,'callback_history',lambda:[])()}

    def message_flow(self):
        groups=[];pending=0;failed=0;oldest=0;last_result=''
        for _identity,view in (('primary',self.s),*self.s.workspaces.items()):
            rows=view.store.rows("SELECT state,created_at,created_epoch FROM real_bot_jobs WHERE kind='chat' ORDER BY created_epoch DESC LIMIT 3")
            count=view.store.rows("SELECT count(*) AS n,min(created_epoch) AS oldest FROM real_bot_jobs WHERE state IN ('queued','submitting','waiting','uncertain','received','delivering','media_pending')")[0]
            pending+=count['n']
            if count['oldest']:oldest=min(oldest or count['oldest'],count['oldest'])
            received=view.store.rows("SELECT max(time) AS latest FROM logs WHERE event='bridge.result_received'")[0]['latest'] or ''
            last_result=max(last_result,received)
            success_epoch=max((r['created_epoch'] or 0 for r in rows if r['state'] in ('sent','draft','received','delivering')),default=0)
            failed+=sum(r['state'] in ('failed','expired') and (r['created_epoch'] or 0)>=success_epoch for r in rows)
            groups.append({'name':view.wechat.profile()['expected_group'],'pending':count['n'],'recent':rows})
        return {'pending':pending,'failed':failed,'oldest_seconds':max(0,round(time.time()-oldest)) if oldest else 0,'last_result':last_result,'groups':groups}

    def progress(self,kind,detail):
        with self.lock:self.jobs[kind]['detail']=detail

    def run(self,kind,action):
        with self.lock:
            if self.jobs.get(kind,{}).get('state')=='running':return {'started':False}
            self.jobs[kind]={'state':'running','detail':'正在准备，请稍候'}
            def work():
                try:
                    action()
                    with self.lock:self.jobs[kind]['state']='done'
                except Exception as error:
                    if isinstance(error,UnsupportedPlatform):
                        detail=('当前系统不支持自动准备临时回传。服务器部署请配置固定 HTTPS 回传地址，并检查回传接口的反向代理；本地版尚未完成 Ubuntu / Linux 适配'
                                if kind=='bot' else str(error))
                    else:
                        detail=str(error) if isinstance(error,Invalid) else '连接准备未完成，请检查网络和本机服务后重试；原账号及配置已保留'
                    with self.lock:self.jobs[kind]={'state':'failed','detail':detail}
                    with self.s.store.tx() as c:log(c,'setup.failed','step='+kind,'WARN')
            thread=threading.Thread(target=work,daemon=True,name='connection-'+kind)
            self.threads=[t for t in self.threads if t.is_alive()]+[thread]
            thread.start()
        return {'started':True}

    @staticmethod
    def confirmed(d,extra=()):
        if set(d)-{'confirmed',*extra} or d.get('confirmed') is not True:raise Invalid('请确认本次连接操作')

    def wechat_start(self,d):
        self.confirmed(d)
        if self.s.wechat.adapter_kind!='agent-wechat':raise Invalid('当前账号使用旧接入方式，不能自动替换已绑定账号')
        def connect():
            wx=self.s.wechat
            self.progress('wechat','正在检查微信连接')
            wx.check()
            if not wx.snapshot()['runtime_ready']:
                self.progress('wechat','正在准备并启动微信组件，首次下载可能需要一两分钟')
                from native_runtime import prepare
                prepare()
                if self.s.halt.is_set():return
                wx.start_service()
            # Resolve actual account state. A healthy existing login is reused.
            account=wx.adapter.ensure_account()
            p=wx.profile()
            if account['authenticated'] and account['connection']=='online':
                identity=wx.identity(p['wxid'])
                if not p['wxid']:wx.update(wxid=identity,nickname=identity)
                wx.check()
            elif not wx.pending_login:
                self.progress('wechat','正在生成登录二维码')
                wx.start_login({'confirmed':True},reconnect=bool(p['wxid']))
            self.awaiting_groups=True
            self.progress('wechat','微信已连接，正在读取群列表' if wx.snapshot()['connected'] else '请用手机微信扫码，并在手机上确认登录')
        return self.run('wechat',connect)

    def sync(self,d):
        self.confirmed(d)
        def synchronize():
            wx=self.s.wechat
            self.progress('groups','正在同步微信群')
            deadline=time.monotonic()+45
            while True:
                wx.sync_groups()
                if not wx.metadata_operation:break
                if time.monotonic()>deadline:raise Invalid('群列表尚未同步完成，请稍后点击“刷新群列表”')
                if self.s.halt.wait(.5):return
            self.progress('groups','群列表已更新，请选择要接入的群')
        return self.run('groups',synchronize)

    def select_group(self,d):
        self.confirmed(d,('group_id',))
        with self.s.workspaces.lock:return self._select_group(d)

    def _select_group(self,d):
        gid=string(d,'group_id',128);wx=self.s.wechat
        if not wx.snapshot()['connected']:raise Invalid('请先完成微信登录')
        p=wx.profile();room=next((r for r in p['rooms'] if r['id']==gid),None)
        if not room:raise Invalid('请从当前群列表选择目标群')
        if p['target']:
            return self.s.workspaces.add(dict(group_id=gid,name=room['name'],features='chat',confirmed=True))
        wx.identity(p['wxid'])
        if not any(r['id']==gid and r['name']==room['name'] for r in wx.adapter.groups()):raise Invalid('该群已变化，请刷新群列表')
        wx.configure({'expected_group':room['name']})
        wx.select_group({'group_id':gid,'confirmed':True})
        core=getattr(self.s.bridge,'core_features',None)
        if core:core.reconcile(force=True)
        return {'id':'primary','duplicate':False}

    def bot_prepare(self,d):
        self.confirmed(d,('callback_url',))
        requested=string(d,'callback_url',2000,'').strip()
        if requested:self.s.connections._public_url(requested,self.s.connections.data_dir)
        def prepare():
            runtime=self.s.callback_runtime
            current=requested or self.s.connections.profile()['callback_url']
            if current and not (urlsplit(current).hostname or '').endswith('.trycloudflare.com'):
                self.progress('bot','正在启动回传接收器')
                runtime.start_receiver()
                self.s.connections.set_callback(current)
                self.path.write_text(json.dumps({'fixed_callback':current}),encoding='utf-8')
            else:
                self.progress('bot','正在准备回传连接，首次下载可能需要一两分钟')
                from prepare_callback import prepare as prepare_client
                prepare_client()
                if self.s.halt.is_set():return
                runtime.start({'confirmed':True})
                deadline=time.monotonic()+60
                address_error=None
                while True:
                    r=runtime.snapshot()
                    if r.get('needs_restart'):raise Invalid(r['detail'])
                    if r['callback_url']:
                        try:
                            self.s.connections.set_callback(r['callback_url'])
                            break
                        except Invalid as error:
                            if str(error)!='Webhook 地址或 DNS 无效':raise
                            address_error=error
                            self.progress('bot','回传地址已生成，正在等待域名解析生效')
                    if not r['running'] or time.monotonic()>deadline:
                        raise Invalid('回传域名尚未解析成功，请稍后点击“准备或恢复连接”' if address_error else '回传地址尚未生成，请检查网络后点击“准备或恢复连接”')
                    if self.s.halt.wait(.5):return
            self.progress('bot','回传已准备好。请复制配置说明到 Grok Bot，完成后返回验证连接')
        return self.run('bot',prepare)

    def bot_connect(self,d):
        self.confirmed(d,('name','url','key','request_id'))
        try:identity=str(uuid.UUID(d.get('request_id','')))
        except (ValueError,TypeError,AttributeError):raise Invalid('连接验证编号无效') from None
        with self.s.connections.lock:
            if self.s.store.rows('SELECT id FROM connection_tests WHERE id=?',(identity,)):
                return {'id':identity,'duplicate':True}
            if self.s.store.rows("SELECT id FROM connection_tests WHERE state IN ('queued','sending','accepted','uncertain') AND deadline>?",(time.time(),)):
                raise Invalid('已有连接验证正在等待结果，请先查看结果或结束等待，再重新提交')
            if not self.receiver_ready():raise Invalid('请先完成第 1 步，准备回传连接')
            current=self.s.connections.snapshot()
            self.s.connections.configure({'name':string(d,'name',80,current['name']),
                'mode':'grok_routine','url':string(d,'url',2000,current['url']),
                'key':string(d,'key',8192,''),'callback_url':current['callback_url']})
            return self.s.connections.start_test({'confirmed':True,'request_id':identity})

    def tick(self):
        if self.awaiting_groups and self.s.wechat.snapshot()['connected']:
            self.awaiting_groups=False
            self.sync({'confirmed':True})

    def restore_fixed_receiver(self):
        try:record=json.loads(self.path.read_text(encoding='utf-8'))
        except (OSError,ValueError):return False
        url=self.s.connections.profile()['callback_url']
        if url and record.get('fixed_callback')==url and not (urlsplit(url).hostname or '').endswith('.trycloudflare.com'):
            self.s.callback_runtime.start_receiver()
            return True
        return False
