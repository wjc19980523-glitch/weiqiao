"""Bounded text extraction; stdlib Office/text readers and an isolated PDF worker."""
import csv
from datetime import datetime,timedelta
import io
import json
from pathlib import Path,PurePosixPath
import re
import subprocess
import sys
import zipfile
import xml.etree.ElementTree as ET
from integrations import Invalid

MAX_BYTES=10*1024*1024
MAX_TEXT=16000
SUPPORTED=('.docx','.xlsx','.csv','.md','.pptx','.pdf','.txt')
W='{http://schemas.openxmlformats.org/wordprocessingml/2006/main}'
S='{http://schemas.openxmlformats.org/spreadsheetml/2006/main}'
R='{http://schemas.openxmlformats.org/officeDocument/2006/relationships}'

def xml(data):
    if b'<!DOCTYPE' in data.upper() or b'<!ENTITY' in data.upper():raise Invalid('文件包含不允许的 XML 声明')
    try:return ET.fromstring(data)
    except ET.ParseError:raise Invalid('Office 文件结构损坏，无法解析') from None

def extract(data,filename):
    if not isinstance(data,bytes) or len(data)>MAX_BYTES:raise Invalid('文件超过 10 MiB 读取上限')
    suffix=PurePosixPath(filename.lower()).suffix
    if suffix not in SUPPORTED:raise Invalid('支持 .docx、.xlsx、.csv、.md、.pptx、.pdf、.txt；旧版 .doc/.xls 或加密文件请另存为新格式后重发')
    if suffix=='.pdf':
        try:
            result=subprocess.run([sys.executable,'-I',str(Path(__file__).with_name('pdf_reader_worker.py'))],input=data,
                stdout=subprocess.PIPE,stderr=subprocess.DEVNULL,timeout=20,creationflags=getattr(subprocess,'CREATE_NO_WINDOW',0))
            if result.returncode or len(result.stdout)>150000:raise Invalid('PDF 解析进程超过资源限制或异常退出')
            parsed=json.loads(result.stdout.decode('utf-8'))
            if 'error' in parsed:raise Invalid(parsed['error'])
            return parsed
        except Invalid:raise
        except subprocess.TimeoutExpired:raise Invalid('PDF 解析超过20秒，未完成读取，请拆分文件') from None
        except (OSError,ValueError):raise Invalid('PDF 读取组件不可用，请检查项目内依赖') from None
    lines=[];chars=0;partial=False;details=[]
    def add(text):
        nonlocal chars,partial
        text=str(text).replace('\x00','').strip()
        if not text:return True
        if chars+len(text)+1>MAX_TEXT:
            remaining=MAX_TEXT-chars
            if remaining>0:lines.append(text[:remaining]);chars=MAX_TEXT
            partial=True;return False
        lines.append(text);chars+=len(text)+1;return True
    if suffix in ('.csv','.txt','.md'):
        content=None
        encodings=('utf-16',) if data.startswith((b'\xff\xfe',b'\xfe\xff')) else ('utf-8-sig','gb18030')
        for encoding in encodings:
            try:content=data.decode(encoding);break
            except UnicodeError:pass
        if content is None or any(ord(c)<32 and c not in '\t\r\n' for c in content):raise Invalid('文本编码无法识别或包含二进制数据，请另存为 UTF-8')
        if suffix in ('.md','.txt'):
            add(content)
            if not lines:raise Invalid('文本文件为空')
            return {'text':'\n'.join(lines),'partial':partial,'notes':['按纯文本读取；Markdown 链接、图片和代码块不会被访问或执行'],'characters':chars}
        csv.field_size_limit(MAX_BYTES)
        try:
            for n,row in enumerate(csv.reader(io.StringIO(content)),1):
                if n>2000:partial=True;break
                if len(row)>100:partial=True
                if not add(f'第{n}行 | '+' | '.join(row[:100])):break
        except csv.Error:raise Invalid('CSV 结构无法解析') from None
        details=['按原始单元格文本读取；不执行公式']
    else:
        try:z=zipfile.ZipFile(io.BytesIO(data))
        except zipfile.BadZipFile:raise Invalid('不是有效的未加密 Office 文件；请另存为 .docx/.xlsx/.pptx') from None
        with z:
            entries=z.infolist();names={i.filename for i in entries}
            if len(entries)>1024 or len(names)!=len(entries) or sum(i.file_size for i in entries)>32*1024*1024:raise Invalid('Office 压缩包超过安全读取上限')
            for i in entries:
                path=PurePosixPath(i.filename)
                if i.flag_bits&1 or path.is_absolute() or '..' in path.parts or '\\' in i.filename or i.file_size>16*1024*1024:raise Invalid('Office 文件包含不支持的加密或异常内容')
                if i.file_size>1024*1024 and i.file_size>max(1,i.compress_size)*1000:raise Invalid('Office 压缩比异常')
            def read(name):
                if name not in names:raise Invalid('Office 文件缺少必要结构')
                try:return xml(z.read(name))
                except (zipfile.BadZipFile,RuntimeError,NotImplementedError):raise Invalid('Office 内容无法解压') from None
            if suffix=='.docx':
                doc=read('word/document.xml');body=doc.find(W+'body')
                if body is None:raise Invalid('Word 文件没有可读取正文')
                for node in body:
                    if node.tag==W+'p':
                        text=''.join(t.text or '' if t.tag==W+'t' else '\t' if t.tag==W+'tab' else '\n' if t.tag==W+'br' else '' for t in node.iter())
                        if not add(text):break
                    elif node.tag==W+'tbl':
                        for row in node.findall(W+'tr'):
                            if not add(' | '.join(''.join(t.text or '' for t in cell.iter(W+'t')) for cell in row.findall(W+'tc'))):break
                        if partial:break
                details=['读取正文和表格；不读取图片、批注、嵌入对象或页眉页脚，不执行宏']
            elif suffix=='.pptx':
                P='{http://schemas.openxmlformats.org/presentationml/2006/main}';A='{http://schemas.openxmlformats.org/drawingml/2006/main}'
                deck=read('ppt/presentation.xml');rels=read('ppt/_rels/presentation.xml.rels')
                links={x.attrib.get('Id'):x.attrib.get('Target') for x in rels if x.attrib.get('TargetMode')!='External'}
                slides=deck.findall('.//'+P+'sldId');readable=0
                for n,slide in enumerate(slides,1):
                    if n>50:partial=True;break
                    target=links.get(slide.attrib.get(R+'id'),'');path=target.lstrip('/') if target.startswith('/') else 'ppt/'+target
                    if '..' in PurePosixPath(path).parts or not path.startswith('ppt/slides/') or path not in names:raise Invalid('PPT 工作页引用不在文件内部允许范围')
                    body=read(path)
                    if body.attrib.get('show','1') in ('0','false'):partial=True;details.append('跳过隐藏幻灯片');continue
                    texts=[''.join(t.text or '' for t in para.iter(A+'t')) for para in body.iter(A+'p')]
                    content='\n'.join(t for t in texts if t.strip())
                    if not content:partial=True;details.append('第'+str(n)+'页没有可读取文字');continue
                    readable+=1
                    if not add(f'第{n}页\n'+content):break
                if not readable:raise Invalid('PPT 没有可读取文字；图片型幻灯片暂不支持 OCR')
                details.append('按幻灯片顺序提取正文与表格文字，最多50页；不读取备注、图片、图表数据或嵌入对象')
            else:
                wb=read('xl/workbook.xml');rels=read('xl/_rels/workbook.xml.rels')
                links={x.attrib.get('Id'):x.attrib.get('Target') for x in rels if x.attrib.get('TargetMode')!='External'}
                shared=[]
                if 'xl/sharedStrings.xml' in names:
                    ss=read('xl/sharedStrings.xml')
                    if len(ss)>50000:raise Invalid('共享文本表过大，请拆分 Excel 文件')
                    shared=[''.join(t.text or '' for t in x.iter(S+'t')) for x in ss]
                date_styles=set()
                if 'xl/styles.xml' in names:
                    styles=read('xl/styles.xml');formats={int(n.attrib['numFmtId']):n.attrib.get('formatCode','') for n in styles.findall('.//'+S+'numFmt')}
                    xfs=styles.find(S+'cellXfs')
                    for index,xf in enumerate(xfs if xfs is not None else []):
                        num=int(xf.attrib.get('numFmtId','0'));fmt=re.sub(r'"[^"]*"|\[[^]]*\]|\\.','',formats.get(num,''))
                        if num in {*range(14,23),*range(45,48)} or re.search('[ydhs]',fmt,re.I):date_styles.add(index)
                props=wb.find(S+'workbookPr');epoch=datetime(1904,1,1) if props is not None and props.attrib.get('date1904') in ('1','true') else datetime(1899,12,30)
                count=0;sheets=wb.findall('.//'+S+'sheet')
                for sheet_index,sheet in enumerate(sheets):
                    if sheet_index>=10:partial=True;details.append('超过 10 张工作表，后续未读取');break
                    if sheet.attrib.get('state','visible')!='visible':partial=True;details.append('跳过隐藏工作表');continue
                    target=links.get(sheet.attrib.get(R+'id'),'')
                    path=target.lstrip('/') if target.startswith('/') else 'xl/'+target
                    if '..' in PurePosixPath(path).parts or not path.startswith('xl/worksheets/') or path not in names:raise Invalid('工作表引用不在文件内部允许范围')
                    if not add('工作表：'+sheet.attrib.get('name','未命名')):break
                    for row in read(path).iter(S+'row'):
                        if count>=2000:partial=True;break
                        count+=1;cells=[]
                        for col,c in enumerate(row.findall(S+'c')):
                            if col>=100:partial=True;break
                            value=c.findtext(S+'v','');kind=c.attrib.get('t','n')
                            if kind=='s':
                                try:value=shared[int(value)] if int(value)>=0 else '[无效共享文本]'
                                except (ValueError,IndexError):value='[无效共享文本]'
                            elif kind=='inlineStr':value=''.join(t.text or '' for t in c.iter(S+'t'))
                            elif kind=='b':value='TRUE' if value=='1' else 'FALSE'
                            elif kind=='e':value='[单元格错误 '+value+']'
                            elif kind=='n' and int(c.attrib.get('s','0')) in date_styles and value:
                                try:value=(epoch+timedelta(days=float(value))).isoformat(sep=' ')
                                except (ValueError,OverflowError):pass
                            if c.find(S+'f') is not None:value=value+' [公式缓存值，未重算]' if value else '[公式没有缓存值，未计算]'
                            if value:cells.append(c.attrib.get('r','?')+'='+value)
                        if not add(' | '.join(cells)):break
                    if chars>=MAX_TEXT:break
                details.append('最多 10 张可见表、2000 行、每行100个单元格；公式只取缓存值，不执行或联网刷新')
    if not lines:raise Invalid('文件没有可读取文字或单元格；图片扫描件暂不支持 OCR')
    return {'text':'\n'.join(lines),'partial':partial,'notes':list(dict.fromkeys(details)),'characters':chars}
