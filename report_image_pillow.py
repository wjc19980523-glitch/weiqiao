"""Portable deterministic report renderer. Uses the bundled OFL Chinese font."""
from pathlib import Path

FONT=Path(__file__).resolve().parent/'vendor/NotoSansCJKsc-Regular.otf'


def render(data,path,*,font_path=None):
    from PIL import Image, ImageDraw, ImageFont
    font_path=font_path or FONT
    fonts={size:ImageFont.truetype(str(font_path),size) for size in (22,26,30,36,48,60)}
    # The validated content has a 2,200-character total ceiling. Plan text first;
    # reject an oversized layout before allocating the full image.
    measure=ImageDraw.Draw(Image.new('RGB',(1,1)))
    commands=[];y=62;left=68;right=1132
    def rect(box,color,radius=18):commands.append(('box',box,color,radius))
    def line(text,x,at,size,color):commands.append(('text',(x,at),str(text),size,color))
    def wrap(text,size,width):
        result=[]
        for paragraph in str(text).split('\n'):
            current=''
            for char in paragraph:
                if current and measure.textlength(current+char,font=fonts[size])>width:
                    result.append(current);current=char
                else:current+=char
            result.append(current)
        return result
    def paragraph(text,size=30,color='#253a34',x=left,width=1064):
        nonlocal y
        for row in wrap(text,size,width):
            line(row,x,y,size,color);y+=int(size*1.6)
        y+=12
    label='群聊日报' if data['kind']=='report_daily' else '群聊周报'
    line('微桥  /  '+label,left,y,26,'#21745b');y+=58
    paragraph(data['title'],48,'#133e30');
    paragraph(data.get('group_name',''),26,'#526c61')
    paragraph(data['period'],26,'#526c61');y+=16
    for i,(name,value) in enumerate((('消息',data['message_count']),('参与成员',data['member_count']),('话题',data['topic_count']))):
        x=left+i*360;rect((x,y,x+344,y+142),'#e6f2e9')
        line(str(value),x+24,y+10,60,'#174d38');line(name,x+24,y+91,26,'#526c61')
    y+=174
    paragraph(data['coverage'],22,'#61766c');y+=12
    paragraph('内容摘要',36,'#174d38');paragraph(data['summary'])
    for i,topic in enumerate(data['topics'],1):
        y+=18;paragraph(str(i).zfill(2)+'  '+topic['title'],36,'#174d38');paragraph(topic['summary'])
    for key,title in (('actions','待办与行动'),('questions','待确认问题')):
        if data[key]:
            y+=24;paragraph(title,36,'#174d38')
            for item in data[key]:paragraph('• '+item)
    leaders=data.get('leaderboard',[])[:10]
    if leaders:
        y+=24;paragraph('群聊活跃情况',36,'#174d38')
        for i,item in enumerate(leaders,1):
            # Statistics are generated locally; the Bot cannot alter these values.
            name=item.get('label',item.get('name','成员'))
            count=item.get('count',item.get('messages',item.get('n',0)))
            paragraph(f'{i:02d}  {str(name)[:64]}  ·  {count} 条',26)
    y+=30;paragraph(data['footer'],22,'#61766c');height=y+48
    if height>8192:raise ValueError('Report image exceeds height limit')
    image=Image.new('RGB',(1200,height),'#fcfdf9');draw=ImageDraw.Draw(image)
    for command in commands:
        if command[0]=='box':draw.rounded_rectangle(command[1],radius=command[3],fill=command[2])
        else:draw.text(command[1],command[2],font=fonts[command[3]],fill=command[4],anchor='lt')
    image.save(path,format='JPEG',quality=90,optimize=True)
    return {'width':1200,'height':height}
