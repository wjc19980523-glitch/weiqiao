"""Deterministic report images; model never chooses statistics or output paths."""
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess

from integrations import Invalid

ROOT=Path(__file__).resolve().parent


def weekly_content(text):
    try:
        def unique(pairs):
            d={}
            for k,v in pairs:
                if k in d:raise ValueError()
                d[k]=v
            return d
        d=json.loads(text,object_pairs_hook=unique)
        if not isinstance(d,dict) or set(d)!={'title','summary','topics','actions','questions'}:raise ValueError()
        def value(v,limit):
            if not isinstance(v,str) or not v.strip() or len(v)>limit:raise ValueError()
            return v.strip()
        d['title']=value(d['title'],80);d['summary']=value(d['summary'],400)
        if not isinstance(d['topics'],list) or not 1<=len(d['topics'])<=6:raise ValueError()
        for item in d['topics']:
            if not isinstance(item,dict) or set(item)!={'title','summary'}:raise ValueError()
            item['title']=value(item['title'],50);item['summary']=value(item['summary'],250)
        for k in ('actions','questions'):
            if not isinstance(d[k],list) or len(d[k])>4:raise ValueError()
            d[k]=[value(v,140) for v in d[k]]
        # A finite total bound also keeps the image comfortably below 8192 px.
        if sum(len(t['summary'])+len(t['title']) for t in d['topics'])+len(d['summary'])+sum(map(len,d['actions']+d['questions']))>2200:raise ValueError()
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


def render_image(directory,identity,content,stats,period,coverage,synthetic=False,kind='report_weekly',group_name=''):
    if not re.fullmatch(r'[a-f0-9-]{36}',identity):raise Invalid('图片任务 ID 无效')
    if kind not in ('report_daily','report_weekly'):raise Invalid('图片报告类型无效')
    directory=Path(directory).resolve()/'report-images';directory.mkdir(parents=True,exist_ok=True)
    path=directory/(identity+'.jpg');source=directory/(identity+'.json')
    data=dict(content,period=period,coverage=coverage,kind=kind,group_name=group_name,
              message_count=stats['messages'],topic_count=len(content['topics']),
              member_count=stats['members'],leaderboard=stats['leaderboard'],
              footer='合成样例 · 非真实群统计' if synthetic else '由你的 Cheng Bot 整理 · 微桥本地生成')
    source.write_text(json.dumps(data,ensure_ascii=False),encoding='utf-8')
    ps=Path(os.environ.get('SystemRoot','C:/Windows'))/'System32/WindowsPowerShell/v1.0/powershell.exe'
    try:
        if os.name=='nt':
            run=subprocess.run([str(ps),'-NoProfile','-NonInteractive','-ExecutionPolicy','Bypass','-File',str(ROOT/'render_report.ps1'),
                                '-InputPath',str(source),'-OutputPath',str(path)],capture_output=True,timeout=30,
                               creationflags=getattr(subprocess,'CREATE_NO_WINDOW',0))
            if run.returncode:raise ValueError()
            dimensions=json.loads(run.stdout.decode('utf-8-sig'))
        else:
            from report_image_pillow import render
            dimensions=render(data,path)
        data=path.read_bytes()
        if not data.startswith(b'\xff\xd8') or len(data)>10*1024*1024 or dimensions['height']>8192:raise ValueError()
    except (ValueError,OSError,subprocess.SubprocessError,KeyError,ImportError):raise Invalid('报告长图渲染失败；没有发送图片') from None
    return {'name':path.name,'sha256':hashlib.sha256(data).hexdigest(),'size':len(data),**dimensions}
