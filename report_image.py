"""Deterministic report images; model never chooses statistics or output paths."""
import hashlib
import json
from pathlib import Path
import re

from integrations import Invalid

ROOT=Path(__file__).resolve().parent


def weekly_content(text):
    try:
        raw=text.strip()
        if raw.startswith('```json') and raw.endswith('```'):
            raw=raw[7:-3].strip()
        def unique(pairs):
            d={}
            for k,v in pairs:
                if k in d:raise ValueError()
                d[k]=v
            return d
        d=json.loads(raw,object_pairs_hook=unique)
        if not isinstance(d,dict) or set(d)!={'title','summary','topics','actions','questions'}:raise ValueError()
        def value(v,limit):
            if not isinstance(v,str) or not v.strip() or len(v)>limit:raise ValueError()
            return v.strip()
        d['title']=value(d['title'],80);d['summary']=value(d['summary'],400)
        if not isinstance(d['topics'],list) or not 1<=len(d['topics'])<=7:raise ValueError()
        for item in d['topics']:
            if not isinstance(item,dict):raise ValueError()
            keys=set(item)
            if keys not in ({'title','summary'},{'title','summary','participants'}):raise ValueError()
            item['title']=value(item['title'],50);item['summary']=value(item['summary'],250)
            if 'participants' in item:
                parts=item['participants']
                if not isinstance(parts,list) or len(parts)>8:raise ValueError()
                cleaned=[]
                for p in parts:
                    name=value(p,64)
                    if name not in cleaned:cleaned.append(name)
                item['participants']=cleaned
        for k in ('actions','questions'):
            if not isinstance(d[k],list) or len(d[k])>4:raise ValueError()
            d[k]=[value(v,140) for v in d[k]]
        # A finite total bound also keeps the image comfortably below 8192 px.
        if sum(len(t['summary'])+len(t['title']) for t in d['topics'])+len(d['summary'])+sum(map(len,d['actions']+d['questions']))>2600:raise ValueError()
        return d
    except (ValueError,TypeError):raise Invalid('图片报告需返回 title、summary、topics、actions、questions 的受限 JSON；格式错误不会发送') from None


def report_content(text,kind):
    if kind not in ('report_daily','report_weekly'):raise Invalid('图片报告类型无效')
    if kind=='report_weekly' or text.lstrip().startswith(('{','[','```json')):
        return weekly_content(text)
    # Existing Routines may still return their former plain daily summary.
    # Preserve every character in image cards, without another Bot call or a text send.
    if not text.strip() or len(text)>1800:raise Invalid('旧格式日报正文最多 1800 字')
    return {'title':'群聊日报','summary':text[:300],
            'topics':[{'title':'讨论摘录 '+str(i//250+1),'summary':text[300+i:550+i]}
                      for i in range(0,max(0,len(text)-300),250)] or [{'title':'今日记录','summary':'本日整理内容见上方摘要。'}],
            'actions':[],'questions':[]}


def collect_avatars(bridge,group_id,content,stats):
    """Best-effort fetch of real WeChat avatars for group members & bot."""
    avatars={}
    bot_name=''
    bot_avatar=None
    adapter=getattr(getattr(bridge,'wechat',None),'adapter',None)
    if not adapter or not callable(getattr(adapter,'member_avatar',None)):
        return avatars,bot_name,bot_avatar
    profile={}
    try:profile=bridge.wechat.profile() or {}
    except Exception:pass
    wxid=profile.get('wxid','')
    name_to_id=dict((stats or {}).get('member_map') or {})
    if group_id and callable(getattr(adapter,'group_members',None)):
        try:
            for m in adapter.group_members(group_id):
                uid=m.get('id','');mname=m.get('mention_name','')
                if uid and mname:
                    name_to_id.setdefault(mname,uid)
                    if uid==wxid and not bot_name:bot_name=mname
        except Exception:pass
    wanted=[]
    seen_uids=set()
    def add_target(label,uid=''):
        uid=uid or name_to_id.get(label,'')
        if not uid or uid in seen_uids or len(seen_uids)>=30:return
        seen_uids.add(uid);wanted.append((label,uid))
    for item in ((stats or {}).get('leaderboard') or [])[:10]:
        add_target(str(item.get('label',item.get('name',''))),str(item.get('id','')))
    for topic in (content or {}).get('topics',[]):
        for p in topic.get('participants') or []:
            add_target(str(p))
    def fetch_avatar(uid):
        try:return adapter.member_avatar(uid,room_id=group_id)
        except TypeError:
            try:return adapter.member_avatar(uid)
            except Exception:return None
        except Exception:return None
    for label,uid in wanted:
        raw=fetch_avatar(uid)
        if raw:
            avatars[uid]=raw
            if label:avatars[label]=raw
    if wxid:
        bot_avatar=fetch_avatar(wxid)
    return avatars,bot_name,bot_avatar


def render_image(directory,identity,content,stats,period,coverage,synthetic=False,kind='report_weekly',group_name='',*,avatars=None,bot_name='',bot_avatar=None):
    if not re.fullmatch(r'[a-f0-9-]{36}',identity):raise Invalid('图片任务 ID 无效')
    if kind not in ('report_daily','report_weekly'):raise Invalid('图片报告类型无效')
    directory=Path(directory).resolve()/'report-images';directory.mkdir(parents=True,exist_ok=True)
    path=directory/(identity+'.jpg');source=directory/(identity+'.json')
    data=dict(content,period=period,coverage=coverage,kind=kind,group_name=group_name,
              bot_name=bot_name,synthetic=bool(synthetic),
              message_count=stats['messages'],topic_count=len(content['topics']),
              member_count=stats['members'],leaderboard=stats['leaderboard'],
              footer='合成样例 · 非真实群统计' if synthetic else ('由 '+bot_name+' · 微桥整理生成' if bot_name else '由你的 Cheng Bot 整理 · 微桥本地生成'))
    source.write_text(json.dumps(data,ensure_ascii=False),encoding='utf-8')
    try:
        from report_image_pillow import render
        dimensions=render(data,path,avatars=avatars,bot_avatar=bot_avatar)
        blob=path.read_bytes()
        if not blob.startswith(b'\xff\xd8') or len(blob)>10*1024*1024 or dimensions['height']>8192:raise ValueError()
    except (ValueError,OSError,KeyError,ImportError):raise Invalid('报告长图渲染失败；没有发送图片') from None
    return {'name':path.name,'sha256':hashlib.sha256(blob).hexdigest(),'size':len(blob),**dimensions}
