"""Durable long chat replies, one acknowledged WeChat segment per worker tick."""
import uuid
from db import log,now
from wechat import ACCOUNT
from agent_wechat import _decimal,_string

MAX_REPLY=60000
SEGMENT=1900

def segments(text):
    if len(text)<=2000:return [text]
    chunks=[text[i:i+SEGMENT] for i in range(0,len(text),SEGMENT)]
    return [f'〔{i+1}/{len(chunks)}〕\n'+chunk for i,chunk in enumerate(chunks)]

class ChatDelivery:
    def __init__(self,bridge):
        self.b=bridge;self.db=bridge.db
        with self.db.tx() as c:
            c.execute('CREATE TABLE IF NOT EXISTS chat_reply_parts(job_id TEXT,part INTEGER,draft_id TEXT UNIQUE,PRIMARY KEY(job_id,part))')
            c.execute('''CREATE TABLE IF NOT EXISTS wechat_draft_quotes(
                draft_id TEXT PRIMARY KEY,message_id INTEGER,native_id TEXT,server_id TEXT,wxid TEXT,group_id TEXT)''')

    def source(self,c,job):
        """The triggering request, never the latest message or a Bot-selected ID."""
        mid=job['message_id']
        if mid is None and job['kind']=='schedule_reply':
            row=c.execute('SELECT message_id FROM grok_schedule_requests WHERE reply_job=?',(job['id'],)).fetchone()
            mid=row[0] if row else None
        if mid is None and job['kind']=='chat':
            row=c.execute('''SELECT r.message_id FROM reminder_runs x JOIN reminders r ON r.id=x.reminder_id
                WHERE x.job_id=? AND r.wxid=? AND r.group_id=?''',(job['id'],job['wxid'],job['group_id'])).fetchone()
            mid=row[0] if row else None
        if mid is None:return None
        row=c.execute('''SELECT m.id,n.native_id,m.external_id FROM messages m
            JOIN native_message_refs n ON n.message_id=m.id WHERE m.id=? AND m.account_id=?
            AND m.group_id=? AND m.direction='in' AND m.origin='user' AND m.is_self=0''',
            (mid,ACCOUNT,'wechat:'+job['group_id'])).fetchone()
        if not row or not _string(row['native_id']) or not _decimal(row['external_id']):return None
        return row

    def deliver(self,job,reply):
        with self.db.tx() as c:
            if not c.execute('SELECT 1 FROM chat_reply_parts WHERE job_id=?',(job['id'],)).fetchone():
                chunks=segments(reply)
                source=self.source(c,job)
                for index,text in enumerate(chunks):
                    draft=job['id'] if len(chunks)==1 else str(uuid.uuid5(uuid.NAMESPACE_URL,job['id']+':'+str(index)))
                    c.execute('INSERT INTO chat_reply_parts VALUES(?,?,?)',(job['id'],index,draft))
                    c.execute('INSERT OR IGNORE INTO wechat_drafts VALUES(?,?,?,?,?,?,?,?,?)',
                        (draft,job['wxid'],job['group_id'],text,'draft','','Cheng 回复分段，尚未发送',now(),now()))
                    if source:
                        c.execute('INSERT INTO wechat_draft_quotes VALUES(?,?,?,?,?,?)',
                            (draft,source['id'],source['native_id'],source['external_id'],job['wxid'],job['group_id']))
            if job['mode']=='draft':
                c.execute("UPDATE real_bot_jobs SET state='draft',detail='完整回复已生成文字草稿，长文按序分段' WHERE id=?",(job['id'],));return
        parts=self.db.rows('SELECT d.*,p.part FROM chat_reply_parts p JOIN wechat_drafts d ON p.draft_id=d.id WHERE p.job_id=? ORDER BY p.part',(job['id'],))
        pending=[p for p in parts if p['state']!='sent']
        if not pending:
            with self.db.tx() as c:c.execute("UPDATE real_bot_jobs SET state='sent',detail='全部文字分段已取得微信回执' WHERE id=?",(job['id'],))
            return
        part=pending[0]
        if part['state']!='draft':
            with self.db.tx() as c:c.execute("UPDATE real_bot_jobs SET state='uncertain',detail='分段回执不确定；停止后续发送且不自动重发' WHERE id=?",(job['id'],))
            return
        with self.db.tx() as c:c.execute("UPDATE real_bot_jobs SET state='delivering',detail=? WHERE id=?",(f'正在发送第 {part["part"]+1}/{len(parts)} 段',job['id']))
        try:state=self.b.wechat.send_draft({'id':part['id'],'confirmed':True})['state']
        except Exception:state='uncertain'
        if state=='sent':
            state='sent' if len(pending)==1 else 'received'
            detail=f'已取得 {len(parts)-len(pending)+1}/{len(parts)} 段微信发送回执'
        else:state='uncertain';detail='分段发送未取得回执；未重发，后续分段已停止'
        with self.db.tx() as c:
            c.execute('UPDATE real_bot_jobs SET state=?,detail=? WHERE id=?',(state,detail,job['id']))
            log(c,'bridge.delivery','job='+job['id']+'; part='+str(part['part'])+'; state='+state)
