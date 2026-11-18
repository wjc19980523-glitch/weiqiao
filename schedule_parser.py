"""Deterministic scheduling intent and Beijing-time recurrence, without a cloud call."""
import math
import re
import unicodedata
from datetime import datetime,timedelta,timezone
from integrations import Invalid

TZ=timezone(timedelta(hours=8))
NUM=r'(?:\d+(?:\.\d+)?|[零〇一二两三四五六七八九十百半]+)'
PERIOD=r'(?:早上|早晨|上午|中午|下午|晚上|凌晨)'
CLOCK=rf'(?:{PERIOD}\s*)?{NUM}(?::\d{{1,2}}|点(?:(?:半)|(?:{NUM})(?:分)?)?)(?:整)?'
ABS=rf'(?:(?:今天|明天|后天|\d{{4}}-\d{{2}}-\d{{2}})\s*)?{CLOCK}'
PART=rf'{NUM}(?:个半|个)?(?:天|小时|钟头|分钟|分|秒钟|秒)(?:半)?'
REL=rf'(?:{PART}\s*)+(?:以后|之后|后)'
WHEN=rf'(?:{REL}|{ABS})'
HELP=('可以说：30分钟后提醒我休息；明天8点提醒大家带外套；每天晚上10点提醒大家睡觉；'
      '接下来5分钟每分钟发一句“你好”；明天8点查湖州天气发到群里。'
      '以平台回复的 R 编号和北京时间为准。查看：我的任务；取消：取消任务 R编号。')
AI_ACTION=re.compile(r'^(?:帮我|帮忙|请|你)?\s*(?:查|搜|检索|总结|汇总|分析|整理|生成|写|画|计算|统计|翻译|做|制作|执行|运行|调研|播报)')

def number(raw):
    if re.fullmatch(r'\d+(?:\.\d+)?',raw):
        value=float(raw)
        if not math.isfinite(value):raise Invalid('时间数字过大')
        return value
    if raw=='半':return .5
    digits={'零':0,'〇':0,'一':1,'二':2,'两':2,'三':3,'四':4,'五':5,'六':6,'七':7,'八':8,'九':9}
    value=part=0
    for char in raw:
        if char in digits:part=digits[char]
        elif char in '十百':value+=(part or 1)*{'十':10,'百':100}[char];part=0
        else:raise Invalid('时间数字无法识别')
    return value+part

def duration(raw):
    raw=raw.replace(' ','').replace('个','')
    raw=re.sub('('+NUM+r')半小时',r'\1小时30分钟',raw).replace('小时半','小时30分钟')
    parts=list(re.finditer('('+NUM+r')(天|小时|钟头|分钟|分|秒钟|秒)',raw))
    if not parts or ''.join(m[0] for m in parts)!=raw:raise Invalid('没有识别出时间长度。'+HELP)
    seconds=sum(number(m[1])*{'天':86400,'小时':3600,'钟头':3600,'分钟':60,'分':60,'秒钟':1,'秒':1}[m[2]] for m in parts)
    if not math.isfinite(seconds) or not 0<seconds<=30*86400:raise Invalid('时间长度须在30天以内')
    return seconds

def clock(raw):
    m=re.fullmatch(r'(早上|早晨|上午|中午|下午|晚上|凌晨)?\s*('+NUM+r')(?::(\d{1,2})|点(?:(半)|('+NUM+r')(?:分)?)?)(?:整)?',raw.strip())
    if not m:raise Invalid('没有识别出具体时间。'+HELP)
    period,hour,minute,half,cnminute=m.groups();h=number(hour);minute=30 if half else number(minute or cnminute or '0')
    if h%1 or minute%1 or not 0<=h<=23 or not 0<=minute<=59:raise Invalid('钟点需要为0–23时、0–59分')
    if period in ('下午','晚上'):
        if not 1<=h<=12:raise Invalid('下午或晚上请使用1–12点')
        if h<12:h+=12
    elif period=='中午' and h<11:h+=12
    elif period=='凌晨' and h==12:h=0
    return int(h),int(minute)

def once(when,base):
    when=when.strip(' ,，:：').removeprefix('在')
    relative=re.fullmatch(r'(.+?)(?:以后|之后|后)',when)
    if relative:
        seconds=duration(relative[1])
        if seconds<10:raise Invalid('任务至少需要延后10秒')
        due=base+seconds
    else:
        m=re.fullmatch(r'(今天|明天|后天|\d{4}-\d{2}-\d{2})?\s*(.+)',when)
        day,raw=m.groups();h,minute=clock(raw);local=datetime.fromtimestamp(base,TZ)
        try:
            target=datetime.strptime(day,'%Y-%m-%d').date() if day and '-' in day else local.date()+timedelta(days={None:0,'今天':0,'明天':1,'后天':2}[day])
            due=datetime.combine(target,datetime.min.time(),TZ).replace(hour=h,minute=minute).timestamp()
        except (ValueError,KeyError):raise Invalid('日期无效') from None
    if due<=base:raise Invalid('这个时间已过去或上午下午不明确。请写完整时间，例如“今晚10点提醒我睡觉”或“明天早上10点提醒我睡觉”。')
    if due-base>30*86400:raise Invalid('首次执行时间须在30天以内')
    return due

def next_due(spec,previous,after):
    if not spec:return None,0
    if spec['type']=='interval':
        step=spec['seconds'];n=max(1,math.floor((after-previous)/step)+1);due=previous+n*step;skipped=n-1
    else:
        base=datetime.fromtimestamp(previous,TZ);due=None;skipped=0
        for day in range(0,367):
            date=(base+timedelta(days=day)).replace(hour=spec['hour'],minute=spec['minute'],second=0,microsecond=0)
            epoch=date.timestamp()
            if epoch<=previous or date.weekday() not in spec['weekdays']:continue
            if epoch>after:due=epoch;break
            skipped+=1
        if due is None:raise Invalid('无法计算下次执行时间')
    if spec.get('end') and due>spec['end']+.001:return None,skipped
    return due,skipped

def schedule_label(spec):
    if not spec:return '单次'
    if spec['type']=='interval':
        seconds=spec['seconds'];label='每'+(str(int(seconds/60))+'分钟' if seconds%60==0 else str(seconds)+'秒')
    else:
        weekdays=spec['weekdays'];label=('每天' if len(weekdays)==7 else '每周'+''.join('一二三四五六日'[x] for x in weekdays))+f' {spec["hour"]:02}:{spec["minute"]:02}'
    if spec.get('end'):label+='，至'+datetime.fromtimestamp(spec['end'],TZ).strftime('%m-%d %H:%M')
    return label

def structured_schedule(content,task_type,schedule,base):
    """Validate Grok's explicit schedule without reparsing the task's prose.

    start_at is the first planned occurrence, not an observation of wall time.
    Persist the existing recurrence format so restarts keep that exact phase.
    """
    if not isinstance(content,str) or not 1<=len(content.strip())<=500 or any(ord(c)<32 and c not in '\n\t' for c in content):
        raise Invalid('任务内容需要1至500字')
    if task_type not in ('message','bot'):raise Invalid('task_type 只能是 message 或 bot')
    if not isinstance(schedule,dict):raise Invalid('schedule 必须是时间安排对象')
    kind=schedule.get('type')
    fields={'once':{'type','start_at'},'interval':{'type','start_at','seconds'},'calendar':{'type','start_at','weekdays'}}
    if not isinstance(kind,str) or kind not in fields:raise Invalid('schedule.type 只能是 once、interval 或 calendar')
    allowed=fields[kind]|({'end_at'} if kind!='once' else set())
    if not fields[kind]<=set(schedule) or not set(schedule)<=allowed:raise Invalid('时间安排字段不完整或含有不支持的规则；未创建任务')

    def timestamp(value):
        if not isinstance(value,str) or not re.fullmatch(r'\d{4}-\d{2}-\d{2}T\d{2}:\d{2}(?::\d{2})?(?:Z|[+-]\d{2}:\d{2})',value):
            raise Invalid('时间须为含时区的 ISO 8601，例如 2026-11-18T23:00:00+08:00')
        if value[-1]!='Z' and (int(value[-5:-3])>23 or int(value[-2:])>59):raise Invalid('时间或时区无效')
        try:return datetime.fromisoformat(value).timestamp()
        except (ValueError,OverflowError,OSError):raise Invalid('时间或时区无效') from None

    due=timestamp(schedule['start_at'])
    if not 10<=due-base<=30*86400:raise Invalid('首次执行时间须在请求时间之后10秒至30天内；请提供未来的 start_at')
    spec={}
    if kind=='interval':
        seconds=schedule['seconds']
        if type(seconds) is not int or not 60<=seconds<=30*86400:raise Invalid('循环间隔 seconds 须为60至2592000的整数')
        if task_type=='bot' and seconds<300:raise Invalid('需要 Grok 处理的重复任务至少间隔5分钟；固定提醒可每分钟发送')
        spec={'type':'interval','seconds':seconds}
    elif kind=='calendar':
        weekdays=schedule['weekdays'];local=datetime.fromtimestamp(due,TZ)
        if (not isinstance(weekdays,list) or not 1<=len(weekdays)<=7
                or any(type(d) is not int or not 0<=d<=6 for d in weekdays)
                or len(set(weekdays))!=len(weekdays)):
            raise Invalid('weekdays 须为不重复的0至6整数列表，0代表周一')
        if local.weekday() not in weekdays or local.second:
            raise Invalid('日历任务的首次时间须符合 weekdays，且秒数为0')
        spec={'type':'calendar','weekdays':sorted(weekdays),'hour':local.hour,'minute':local.minute}
    if 'end_at' in schedule:
        end=timestamp(schedule['end_at'])
        if end<due or end-base>30*86400:raise Invalid('end_at 须不早于首次执行，且在请求时间后30天以内')
        spec['end']=end
    return {'action':'create','due':due,'content':content.strip(),'task_type':task_type,'schedule':spec}


def action(body):
    body=body.strip(' ,，:：。').strip()
    body=re.sub(r'^(?:你|请你|请|帮我|帮忙)\s*','',body)
    if re.match(r'提醒|叫我',body):
        content=re.sub(r'^(?:提醒一下|提醒|叫)(?:我)?\s*','',body)
        if not content:raise Invalid('请写明提醒内容。'+HELP)
        return 'message',content
    fixed=re.match(r'^(?:(?:在|往|向)(?:本群|群里|群内|群中|群)|给(?:大家|我))?\s*(?:发送|发|说)(?:给(?:大家|我)|到(?:本群|群里|群内|群中|群))?\s*(?:一句|一条|消息|文字)?\s*[:：]?\s*(.+)',body)
    if fixed:
        content=fixed[1].strip()
        if AI_ACTION.match(content):return 'bot',content
        return 'message',content.strip('“”"「」『』')
    if AI_ACTION.match(body):return 'bot',body
    raise Invalid('请写明要做什么：提醒我…、发一句“…”，或查/总结/生成…；不会在未保存任务时承诺执行。')

def parse_command(text,base):
    text=unicodedata.normalize('NFKC',text).strip()
    text=re.sub(r'^@[^\s@]{1,80}\s+','',text).strip(' ,，:：。')
    text=re.sub(r'^(?:(?:请你|请|麻烦你|麻烦|帮我|能不能|可以|帮忙)\s*)+','',text).strip(' ,，:：')
    if re.fullmatch(r'(?:查看|查询)?(?:我的)?(?:定时)?(?:提醒|任务)(?:列表|任务)?[。?？]?',text):return {'action':'list'}
    if re.fullmatch(r'取消(?:我的)?(?:全部|所有)(?:提醒|任务)[。!！]?',text):return {'action':'cancel_all'}
    m=re.fullmatch(r'取消(?:提醒|任务)?\s*([Rr][0-9a-fA-F]{8})[。!！]?',text)
    if m:return {'action':'cancel','code':m[1].upper()}
    if re.search(r'(?:为什么|怎么|为何).{0,10}(?:没|不|延迟)|(?:提醒|任务).{0,6}(?:没执行|没发|没提醒|迟到)',text) and re.search('提醒|任务',text):return {'action':'status'}
    if re.match(r'^(?:解释|介绍|怎么实现|如何实现|什么是)',text):return None
    text=text.replace('今晚','今天晚上').replace('明早','明天早上').replace('明晚','明天晚上')
    text=re.sub(r'^(?:设置(?:一个)?(?:定时任务|提醒|任务)[:：,，]?|在|你(?=每|接下来))','',text).strip()
    spec={};due=None;body='';end=None;count=None
    count_match=re.search(r'[,，\s]*(?:一共|总共|共|连续)\s*('+NUM+r')次[。!！]?$',text)
    if count_match:
        count=number(count_match[1]);text=text[:count_match.start()]
        if count%1 or not 1<=count<=100:raise Invalid('重复次数须为1–100次')
    span=re.match(r'^(?:接下来|未来|在接下来)\s*(.+?)\s*(?:内)?[,，\s]*(?:你)?(?=每)',text)
    if span:end=base+duration(span[1]);text=text[span.end():]
    interval=re.match(r'^每(?:隔)?\s*(?:('+NUM+r')\s*(?:个)?)?(分钟|小时|天|秒)(.+)',text)
    if interval and not re.match(r'^每天\s*'+CLOCK,text):
        seconds=number(interval[1] or '1')*{'分钟':60,'小时':3600,'天':86400,'秒':1}[interval[2]]
        if not 60<=seconds<=30*86400:raise Invalid('重复任务的间隔须为1分钟至30天')
        due=base+seconds;body=interval[3];spec={'type':'interval','seconds':seconds}
    else:
        calendar=re.match(r'^(每天|每晚|每早|每个工作日|工作日|每周[一二三四五六日天、,到至和\s周]+)\s*('+CLOCK+r')(.+)',text)
        if calendar:
            days,raw,body=calendar.groups()
            if days=='每晚' and not re.match(PERIOD,raw):raw='晚上'+raw
            if days=='每早' and not re.match(PERIOD,raw):raw='早上'+raw
            h,minute=clock(raw)
            if days in ('每天','每晚','每早'):weekdays=list(range(7))
            elif days in ('工作日','每个工作日'):weekdays=list(range(5))
            else:
                chars='一二三四五六日';rawdays=days[2:].replace('周','').replace('天','日').replace(' ','')
                match=re.fullmatch('([一二三四五六日])[到至]([一二三四五六日])',rawdays)
                if match:
                    start,stop=chars.index(match[1]),chars.index(match[2]);weekdays=[(start+i)%7 for i in range((stop-start)%7+1)]
                elif re.fullmatch('[一二三四五六日、,和]+',rawdays):weekdays=sorted({chars.index(x) for x in rawdays if x in chars})
                else:raise Invalid('每周日期不明确，请说“每周三到周日20点…”')
            spec={'type':'calendar','weekdays':weekdays,'hour':h,'minute':minute}
            due,_=next_due(spec,base-1,base)
        else:
            first=re.match(r'^('+WHEN+r')[,，\s]*(.+)',text)
            if first:due=once(first[1],base);body=first[2]
            else:
                # Recipient-first forms keep the person's name as message text.
                remind=re.match(r'^(?:提醒|叫)(.+?)\s*('+WHEN+r')\s*(.+)',text)
                if remind:
                    who,when,content=remind.groups();due=once(when,base);body='提醒'+('' if who.strip()=='我' else who.strip()+'：')+content
                else:
                    if re.search(r'提醒我|提醒一下|提醒@|叫我|定时(?:发|回|提|查|搜|任务)|设置.{0,4}提醒',text) or re.match(r'^(?:每天|每周|每隔|每分钟|接下来)',text):raise Invalid('还没有识别出明确的时间和任务内容。'+HELP)
                    return None
    task_type,content=action(body)
    if not content or len(content)>500 or any(ord(c)<32 and c not in '\n\t' for c in content):raise Invalid('任务内容需要1至500字')
    if task_type=='bot' and spec.get('type')=='interval' and spec['seconds']<300:raise Invalid('需要 Grok 处理的重复任务至少间隔5分钟；固定提醒可每分钟发送')
    if (count or end) and not spec:raise Invalid('请明确重复间隔或每周日期')
    if count:
        last=due
        for _ in range(int(count)-1):last,_=next_due(spec,last,last)
        end=min(end or last,last)
    if end:
        if due>end:raise Invalid('任务持续时间短于重复间隔')
        if end-base>30*86400:raise Invalid('指定次数或持续时间的任务最多安排30天')
        spec['end']=end
    return {'action':'create','due':due,'content':content,'task_type':task_type,'schedule':spec}
