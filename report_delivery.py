"""Durable image outbox: one upload/send attempt, resumable read-only receipts."""
import hashlib
import json
from pathlib import Path
import re
import time

from db import now, log
from integrations import Invalid
from service import boolean, string
from wechat import ACCOUNT
from report_image import collect_avatars, render_image, report_content


class ReportImages:
    def __init__(self, bridge):
        self.b = bridge; self.db = bridge.db
        with self.db.tx() as c:
            c.execute('''CREATE TABLE IF NOT EXISTS wechat_image_drafts(
                id TEXT PRIMARY KEY,wxid TEXT,group_id TEXT,name TEXT,sha256 TEXT,state TEXT,
                source_id TEXT,native_job TEXT,external_id TEXT,detail TEXT,created_at TEXT,deadline REAL)''')
            rows=c.execute("SELECT id FROM wechat_image_drafts WHERE state IN ('uploading','submitting')").fetchall()
            for r in rows:self._state(c,r['id'],'uncertain','图片提交期间重启；不会自动重发')

    def _state(self,c,identity,state,detail):
        c.execute('UPDATE wechat_image_drafts SET state=?,detail=? WHERE id=?',(state,detail,identity))
        c.execute('UPDATE real_bot_jobs SET state=?,detail=? WHERE id=?',(state,detail,identity))
        c.execute('UPDATE share_review_items SET state=?,detail=? WHERE job_id=?',(state,detail,identity))
        log(c,'report.image','job='+identity+'; state='+state)

    def prepare_share(self,job):
        if self.db.rows('SELECT id FROM wechat_image_drafts WHERE id=?',(job['id'],)):return
        from share_review_image import build_share_card, render_share_image
        items=self.db.rows('SELECT * FROM share_review_items WHERE job_id=?',(job['id'],))
        if items:
            item_meta=dict(items[0])
        else:
            ctx=json.loads(job['context'] or '{}')
            raw_item=ctx.get('item') or {}
            item_meta={
                'kind':ctx.get('share_type','article'),
                'title':raw_item.get('title',''),
                'source_name':raw_item.get('source_name',''),
                'created_at':job['created_at'],
            }
        media_frames=[]
        for row in self.db.rows('SELECT blob,notice FROM chat_media_inputs WHERE job_id=? ORDER BY slot',(job['id'],)):
            try:
                blob_info=json.loads(row['blob'])
                if blob_info.get('kind')!='image':continue
                raw_bytes=self.b.media.bytes.read(blob_info)
                m=re.search(r'\[(\d{2}:\d{2})\]',row['notice'] or '')
                ts_label=m.group(1) if m else (f'FRAME 0{len(media_frames)+1}' if item_meta.get('kind')=='video' else '')
                media_frames.append((ts_label,raw_bytes))
            except Exception:
                continue
        try:
            parsed=self.b.shares.parse_result(job['response'])
            card_doc=build_share_card(parsed,item_meta,media_frames=media_frames)
            info=render_share_image(self.b.data_dir,job['id'],card_doc)
        except Exception:
            with self.db.tx() as c:
                fail_msg='解读长图生成失败，未上传或发送；不退回文字发送'
                c.execute("UPDATE real_bot_jobs SET state='failed',detail=? WHERE id=?",(fail_msg,job['id']))
                c.execute("UPDATE share_review_items SET state='failed',detail=? WHERE job_id=?",(fail_msg,job['id']))
                log(c,'share_review.render_failed','job='+job['id'],'ERROR')
            return
        with self.db.tx() as c:
            c.execute('INSERT INTO wechat_image_drafts VALUES(?,?,?,?,?,?,?,?,?,?,?,?)',
                (job['id'],job['wxid'],job['group_id'],info['name'],info['sha256'],'image_draft','','','',
                 '解读长图草稿，尚未发送',now(),time.time()+1800))
            self._state(c,job['id'],'image_draft','解读长图已生成，可预览原图')
        if job['mode']=='auto':
            self.send({'id':job['id'],'confirmed':True})

    def prepare(self,job):
        if job['kind']=='share_review':
            return self.prepare_share(job)
        if self.db.rows('SELECT id FROM wechat_image_drafts WHERE id=?',(job['id'],)):return
        r=self.db.rows('SELECT * FROM real_report_runs WHERE id=?',(job['id'],))[0]
        meta=json.loads(job['context'])['coverage']
        synthetic=r['outcome']=='synthetic'
        daily=job['kind']=='report_daily';label='日报' if daily else '周报'
        coverage=(f'摘要纳入文字 {r["included_count"]}/{r["source_count"]} 条；' if daily else f'已完成日报 {r["included_count"]}/7；')
        coverage+='统计仅覆盖启用后已接收的成员文字。成员编号仅用于本期排行。'
        if r['partial']:coverage+=' 内容范围不完整。'
        missing=json.loads(r['missing_days'])
        if missing:coverage+=' 缺少日报：'+'、'.join(missing)
        if synthetic:coverage='合成联调样例 · 所有内容和统计均为测试数据，不是真实群日报。'
        try:
            content=report_content(job['response'],job['kind'])
            if synthetic:content['title']='【合成样例】'+content['title']
            stats=meta.get('statistics')
            if stats is None and daily:
                # Pending pre-upgrade daily jobs only have their chosen messages.
                from collections import Counter
                counts=Counter(m['member'] for m in json.loads(job['context'])['messages'])
                stats={'messages':sum(counts.values()),'members':len(counts),
                       'leaderboard':[{'label':k,'count':v} for k,v in counts.most_common(10)]}
                coverage+=' 旧任务统计仅限本次纳入摘要的文字。'
            avatars,bot_name,bot_avatar=({} , '', None) if synthetic else collect_avatars(self.b,job['group_id'],content,stats)
            info=render_image(self.b.data_dir,job['id'],content,stats,
                              r['period'] if synthetic or daily else r['period']+' 起的一周',coverage,
                              synthetic=synthetic,kind=job['kind'],group_name=self.b.wechat.profile()['expected_group'],
                              avatars=avatars,bot_name=bot_name,bot_avatar=bot_avatar)
        except Exception:
            with self.db.tx() as c:
                c.execute("UPDATE real_bot_jobs SET state='failed',detail='报告长图生成失败，未上传或发送；正文保留，不退回文字发送' WHERE id=?",(job['id'],))
                log(c,'report.render_failed','job='+job['id'],'ERROR')
            return
        with self.db.tx() as c:
            c.execute('INSERT INTO wechat_image_drafts VALUES(?,?,?,?,?,?,?,?,?,?,?,?)',
                (job['id'],job['wxid'],job['group_id'],info['name'],info['sha256'],'image_draft','','','',
                 '图片草稿，尚未发送',now(),time.time()+1800))
            self._state(c,job['id'],'image_draft',label+'长图已生成，可预览原图')
        if job['mode']=='auto' and (not daily or self.b.reports.profile()['daily_send']):self.send({'id':job['id'],'confirmed':True})

    def content(self,identity):
        if not re.fullmatch(r'[a-f0-9-]{36}',identity):raise Invalid('图片任务不存在')
        rows=self.db.rows('SELECT name,sha256 FROM wechat_image_drafts WHERE id=?',(identity,))
        if not rows or rows[0]['name']!=identity+'.jpg':raise Invalid('图片不存在')
        directory=(Path(self.b.data_dir)/'report-images').resolve();path=(directory/rows[0]['name']).resolve()
        if path.parent!=directory:raise Invalid('图片路径无效')
        try:
            if path.stat().st_size>10*1024*1024:raise ValueError()
            data=path.read_bytes()
            if not data.startswith(b'\xff\xd8') or hashlib.sha256(data).hexdigest()!=rows[0]['sha256']:raise ValueError()
        except (ValueError,OSError):raise Invalid('图片内容已变化或丢失；未发送') from None
        return data

    def send(self,d):
        if set(d)!={'id','confirmed'} or not boolean(d,'confirmed'):raise Invalid('请确认图片内容和目标群')
        identity=string(d,'id',40);b=self.b
        with b.lock,b.connections.lock,b.wechat.lock:
            rows=self.db.rows('SELECT * FROM wechat_image_drafts WHERE id=?',(identity,))
            if not rows:raise Invalid('图片草稿不存在')
            image=rows[0]
            if image['state']!='image_draft':return {'duplicate':True,'state':image['state']}
            job=self.db.rows('SELECT * FROM real_bot_jobs WHERE id=?',(identity,))[0]
            is_share=job['kind']=='share_review'
            if job['kind']=='report_daily' and not b.reports.profile()['daily_send']:
                raise Invalid('本群日报发送已关闭；仅保留本地图片供预览和周报汇总')
            group=self.db.rows('SELECT enabled,allow_reply,daily FROM groups WHERE id=?',('wechat:'+image['group_id'],))
            if is_share:
                authorized=(b.shares.valid(job) and b.wechat.snapshot()['connected']
                            and group and group[0]['enabled'] and group[0]['allow_reply'])
                if not authorized:
                    raise Invalid('账号、群或文章视频点评授权已变化；图片未发送')
            else:
                if (not b.reports.valid(job) or not b.wechat.snapshot()['connected'] or not group
                        or not group[0]['enabled'] or not group[0]['daily']):raise Invalid('账号、群或报告授权已变化；图片未发送')
            if image['deadline']<time.time():raise Invalid('图片草稿超过 30 分钟；保留供下载，不自动重发')
            if not all(callable(getattr(b.wechat.adapter,k,None)) for k in ('upload_image','start_image','image_job')):
                raise Invalid('当前微信适配器尚不支持图片上传与核验发送')
            data=self.content(identity)
            with self.db.tx() as c:self._state(c,identity,'uploading','正在上传本地生成的解读长图' if is_share else '正在上传本地生成的报告图片')
            try:
                source=b.wechat.adapter.upload_image(data)
                with self.db.tx() as c:
                    c.execute('UPDATE wechat_image_drafts SET source_id=? WHERE id=?',(source,identity))
                    self._state(c,identity,'submitting','正在向所属已确认群提交原图，最多一次')
                key_prefix='share-' if is_share else 'report-'
                receipt=b.wechat.adapter.start_image(image['wxid'],image['group_id'],source,key_prefix+identity)
                with self.db.tx() as c:
                    c.execute('UPDATE wechat_image_drafts SET native_job=? WHERE id=?',(receipt['id'],identity))
                    self._state(c,identity,'image_sending','图片任务已提交；等待微信核验回执')
                self.finish(identity,receipt)
            except Exception:
                with self.db.tx() as c:self._state(c,identity,'uncertain','图片操作回执未确认；不会重新上传或重新发送')
            return {'duplicate':False,'state':self.db.rows('SELECT state FROM wechat_image_drafts WHERE id=?',(identity,))[0]['state']}

    def finish(self,identity,receipt):
        with self.db.tx() as c:
            image=c.execute('SELECT * FROM wechat_image_drafts WHERE id=?',(identity,)).fetchone()
            if image['state']!='image_sending':return
            if receipt['state']=='accepted':
                # Validation is repeated at this persistence boundary even for injected adapters.
                from agent_wechat import AgentWeChatAdapter
                AgentWeChatAdapter.validate_image_job(receipt,image['source_id'],image['group_id'],image['native_job'])
                c.execute('UPDATE wechat_image_drafts SET external_id=? WHERE id=?',(receipt['serverMessageId'],identity))
                kind=c.execute('SELECT kind FROM real_bot_jobs WHERE id=?',(identity,)).fetchone()[0]
                sent_detail=('解读长图已发送，微信上传核验通过；不代表群成员已阅读'
                             if kind=='share_review'
                             else '微信已接受原图，上传核验通过；不代表群成员已阅读')
                self._state(c,identity,'sent',sent_detail)
                msg_placeholder={'report_daily':'[日报图片]','report_weekly':'[周报图片]','share_review':'[解读长图]'}.get(kind,'[报告图片]')
                c.execute('''INSERT OR IGNORE INTO messages(external_id,account_id,group_id,sender_id,type,text,
                    mentioned,is_self,origin,direction,status,timestamp,received_at,correlation_id) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)''',
                    (receipt['serverMessageId'],ACCOUNT,'wechat:'+image['group_id'],image['wxid'],'image',
                     msg_placeholder,0,1,'bot','out','sent',now(),now(),identity))
            elif receipt['state'] in ('failed','unsupported','cancelled','expired','needs_review'):
                self._state(c,identity,'uncertain' if receipt['state']=='needs_review' else 'failed','图片任务未确认成功；不会自动重新发送')

    def tick(self):
        for image in self.db.rows("SELECT * FROM wechat_image_drafts WHERE state='image_sending'"):
            if image['deadline']<time.time():
                with self.db.tx() as c:self._state(c,image['id'],'uncertain','图片回执等待超时；不会重发')
                continue
            # A submitted job can only be observed, even if settings have since changed.
            try:self.finish(image['id'],self.b.wechat.adapter.image_job(image['native_job'],image['source_id'],image['group_id']))
            except Exception:pass
