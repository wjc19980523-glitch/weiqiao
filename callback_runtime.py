"""Explicitly started portable Cloudflare Quick Tunnel for result-only gateway."""
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import threading
import time
import uuid
import urllib.request
from callback_gateway import CallbackServer
from integrations import Invalid
from runtime_platform import CF_NAME, CF_SHA256, MAC

ROOT=Path(__file__).resolve().parent
EXE=ROOT/'tools/cloudflared-2026.11.0'/CF_NAME
SHA256=CF_SHA256


def tunnel_environment():
    env={k:v for k,v in os.environ.items() if not k.upper().startswith(('TUNNEL_','CLOUDFLARE_','CF_'))}
    # Go's HTTP client does not read the Windows system proxy used by the browser.
    # Honor that existing route for tunnel registration, without changing OS settings.
    if os.name=='nt':
        proxies=urllib.request.getproxies()
        for scheme in ('http','https'):
            name=scheme.upper()+'_PROXY'
            if not any(k.upper()==name for k in env) and proxies.get(scheme):env[name]=proxies[scheme]
    return env


class CallbackRuntime:
    def __init__(self,data_dir,upstream_port):
        self.data_dir=Path(data_dir);self.upstream_port=upstream_port
        self.lock=threading.RLock();self.process=None;self.gateway=None;self.worker=None
        self.logpath=None;self.handle=None;self.detail='临时回传未启动';self.url=''
        self.invalid_tunnel=False;self.log_signature=None
        self.callback_events=[]
        try:
            events=json.loads((self.data_dir/'callback-runtime'/'receipts.json').read_text(encoding='utf-8'))
            self.callback_events=[{k:e[k] for k in ('time','route','status','reason')} for e in events[-20:]
                                  if isinstance(e,dict) and set(e)=={'time','route','status','reason'}
                                  and type(e['time']) in (int,float) and 0<e['time']<1e12
                                  and type(e['status']) is int and 100<=e['status']<600
                                  and e['route'] in ('/api/connection/result','/api/bridge/result','media')
                                  and isinstance(e['reason'],str) and re.fullmatch('[a-z_]{1,64}',e['reason'])]
        except (OSError,ValueError,TypeError):pass

    def record_callback(self,route,status,reason):
        with self.lock:
            current=time.time()
            event={'time':current,'route':route,'status':status,'reason':reason}
            if self.callback_events:
                last=self.callback_events[-1]
                if all(last[k]==event[k] for k in ('route','status','reason')) and current-last['time']<5:return
            self.callback_events=(self.callback_events+[event])[-20:]
            path=self.data_dir/'callback-runtime'/'receipts.json';path.parent.mkdir(parents=True,exist_ok=True)
            temp=path.with_suffix('.tmp');temp.write_text(json.dumps(self.callback_events),encoding='utf-8');temp.replace(path)

    def callback_history(self):
        with self.lock:return [dict(e) for e in reversed(self.callback_events)]

    def snapshot(self):
        with self.lock:
            running=bool(self.process and self.process.poll() is None)
            if running and self.logpath:
                try:
                    stat=self.logpath.stat();signature=(str(self.logpath),stat.st_size,stat.st_mtime_ns)
                    if signature!=self.log_signature:
                        with self.logpath.open('rb') as log:
                            log.seek(max(0,stat.st_size-65536));text=log.read(65536).decode('utf-8',errors='replace')
                        # A deleted Quick Tunnel can keep retrying forever with a live PID.
                        # Only a later successful registration clears this terminal failure.
                        events=list(re.finditer(r'Unauthorized: Tunnel not found|Registered tunnel connection',text,re.I))
                        if events:self.invalid_tunnel=events[-1].group(0).lower().startswith('unauthorized:')
                        if not self.url:
                            match=re.search(r'https://[a-z0-9-]+\.trycloudflare\.com',text)
                            if match:self.url=match.group(0);self.remember()
                        self.log_signature=signature
                except OSError:pass
            usable=running and not self.invalid_tunnel
            detail=('临时回传地址已失效，请点击“准备或恢复连接”重建，再更新 Grok 配置并验证'
                    if running and self.invalid_tunnel else
                    ('临时入口已生成；仍需 Bot 回传验证' if self.url else '正在申请临时 HTTPS 入口') if running else self.detail)
            return {'running':running,'url':self.url if running else '',
                    'callback_url':self.url+'/api/connection/result' if usable and self.url else '',
                    'needs_restart':bool(running and self.invalid_tunnel),'detail':detail}

    def remember(self):
        """Store ownership only; this file grants no new sending permission."""
        if (os.name!='nt' and not MAC) or not self.process or not self.url:return
        from owned_process import OwnedProcess
        child=OwnedProcess(self.process.pid,EXE)
        try:
            record={'pid':child.pid,'created':child.created,'url':self.url,
                    'log':str(self.logpath.resolve()),'upstream_port':self.upstream_port}
            path=self.data_dir/'callback-runtime'/'owner.json'
            temp=path.with_suffix('.tmp');temp.write_text(json.dumps(record),encoding='utf-8');temp.replace(path)
        finally:child.close()

    def recover(self,callback_url):
        """Reattach only the exact surviving tunnel; no new external request."""
        child=None
        try:
            record=json.loads((self.data_dir/'callback-runtime'/'owner.json').read_text(encoding='utf-8'))
            if record.get('upstream_port')!=self.upstream_port or not re.fullmatch(r'https://[a-z0-9-]+\.trycloudflare\.com',record['url']):return False
            if record['url']+'/api/connection/result'!=callback_url:return False
            directory=(self.data_dir/'callback-runtime').resolve();logpath=Path(record['log']).resolve()
            if logpath.parent!=directory or logpath.suffix!='.log':return False
            if record['url'] not in logpath.read_text(encoding='utf-8',errors='replace'):return False
            if hashlib.sha256(EXE.read_bytes()).hexdigest()!=SHA256:return False
            from owned_process import OwnedProcess
            child=OwnedProcess(record['pid'],EXE,record['created'])
            # Windows holds an OS handle; macOS rechecks path, UID and creation time.
            gateway=CallbackServer(18769,self.upstream_port,on_result=self.record_callback)
            self.process=child;self.gateway=gateway;self.logpath=logpath;self.url=record['url']
            self.worker=threading.Thread(target=gateway.serve_forever,daemon=True);self.worker.start()
            return not self.snapshot()['needs_restart']
        except (OSError,ValueError,KeyError,TypeError):
            if child:child.close()
            return False

    def start(self,data):
        if set(data)!={'confirmed'} or data['confirmed'] is not True:raise Invalid('启动第三方回传通道需要明确确认')
        with self.lock:
            current=self.snapshot()
            if current['running'] and not current['needs_restart']:return current
            if not EXE.exists() or hashlib.sha256(EXE.read_bytes()).hexdigest()!=SHA256:
                raise Invalid('缺少已校验的 cloudflared；请按启动说明准备独立程序')
            self._stop()
            directory=self.data_dir/'callback-runtime';directory.mkdir(parents=True,exist_ok=True)
            config=directory/'isolated.yml';config.write_text('{}\n',encoding='utf-8')
            self.logpath=directory/(uuid.uuid4().hex+'.log');self.handle=self.logpath.open('wb')
            self.gateway=CallbackServer(18769,self.upstream_port,on_result=self.record_callback)
            self.worker=threading.Thread(target=self.gateway.serve_forever,daemon=True);self.worker.start()
            env=tunnel_environment()
            args=[str(EXE),'tunnel','--config',str(config),'--no-autoupdate',
                  '--url','http://127.0.0.1:18769','--metrics','127.0.0.1:0','--loglevel','info',
                  '--management-diagnostics=false','--grace-period','3s']
            try:
                self.process=subprocess.Popen(args,cwd=directory,env=env,stdin=subprocess.DEVNULL,
                    stdout=self.handle,stderr=subprocess.STDOUT,creationflags=getattr(subprocess,'CREATE_NO_WINDOW',0))
            except OSError:
                self._stop();raise Invalid('临时通道未能启动') from None
            self.detail='临时通道已停止或启动失败；可检查项目内 callback-runtime 日志'
            return self.snapshot()

    def start_receiver(self):
        """Local result gateway for an already configured fixed HTTPS relay."""
        with self.lock:
            if self.gateway:return
            self.gateway=CallbackServer(18769,self.upstream_port,on_result=self.record_callback)
            self.worker=threading.Thread(target=self.gateway.serve_forever,daemon=True)
            self.worker.start()

    def _stop(self):
        if self.process and self.process.poll() is None:
            self.process.terminate()
            try:self.process.wait(timeout=6)
            except subprocess.TimeoutExpired:self.process.kill();self.process.wait(timeout=3)
        self.process=None;self.url='';self.invalid_tunnel=False;self.log_signature=None
        if self.gateway:
            self.gateway.shutdown();self.gateway.server_close();self.gateway=None
        if self.worker:self.worker.join(timeout=2);self.worker=None
        if self.handle:self.handle.close();self.handle=None

    def stop(self):
        with self.lock:
            self._stop();self.detail='临时回传已停止；原临时地址不再可用'
        return self.snapshot()
