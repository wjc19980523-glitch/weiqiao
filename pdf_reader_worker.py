"""One bounded child process per PDF. No viewers, scripts, links, attachments or OCR."""
import ctypes
from ctypes import wintypes
import hashlib
import io
import json
import logging
import os
from pathlib import Path
import sys

WHEEL=Path(__file__).resolve().parent/'vendor/pypdf-7.1.0-py3-none-any.whl'
SHA256='47cca6b24bdcf4c4d65b5f7b8b972535c61710a061261e737688777cfd9a7bfb'
LIMIT=512*1024*1024

def memory_limit():
    if sys.platform=='darwin':
        # The parent deliberately starts this worker with -I.
        sys.path.insert(0,str(Path(__file__).resolve().parent))
        from macos_process import limit_pdf_memory
        limit_pdf_memory(LIMIT);return None
    if os.name!='nt':
        import resource
        resource.setrlimit(resource.RLIMIT_AS,(LIMIT,LIMIT));return None
    class BASIC(ctypes.Structure):
        _fields_=[('process_time',ctypes.c_int64),('job_time',ctypes.c_int64),('flags',wintypes.DWORD),('min_working',ctypes.c_size_t),('max_working',ctypes.c_size_t),('active',wintypes.DWORD),('affinity',ctypes.c_size_t),('priority',wintypes.DWORD),('scheduling',wintypes.DWORD)]
    class IO(ctypes.Structure):_fields_=[('v'+str(i),ctypes.c_uint64) for i in range(6)]
    class EXT(ctypes.Structure):_fields_=[('basic',BASIC),('io',IO),('process_memory',ctypes.c_size_t),('job_memory',ctypes.c_size_t),('peak_process',ctypes.c_size_t),('peak_job',ctypes.c_size_t)]
    kernel=ctypes.WinDLL('kernel32',use_last_error=True)
    kernel.CreateJobObjectW.argtypes=[ctypes.c_void_p,wintypes.LPCWSTR];kernel.CreateJobObjectW.restype=wintypes.HANDLE
    kernel.SetInformationJobObject.argtypes=[wintypes.HANDLE,ctypes.c_int,ctypes.c_void_p,wintypes.DWORD];kernel.SetInformationJobObject.restype=wintypes.BOOL
    kernel.AssignProcessToJobObject.argtypes=[wintypes.HANDLE,wintypes.HANDLE];kernel.AssignProcessToJobObject.restype=wintypes.BOOL
    kernel.GetCurrentProcess.restype=wintypes.HANDLE
    job=kernel.CreateJobObjectW(None,None);limits=EXT();limits.basic.flags=0x100;limits.process_memory=LIMIT
    if not job or not kernel.SetInformationJobObject(job,9,ctypes.byref(limits),ctypes.sizeof(limits)) or not kernel.AssignProcessToJobObject(job,kernel.GetCurrentProcess()):raise RuntimeError('PDF 内存隔离未就绪')
    return job # Deliberately held until this short-lived process exits.

def read_pdf(data):
    if not data.startswith(b'%PDF-'):raise ValueError('不是有效 PDF 文件')
    if not WHEEL.exists() or hashlib.sha256(WHEEL.read_bytes()).hexdigest()!=SHA256:raise ValueError('缺少或损坏项目内的 PDF 读取依赖，请恢复 vendor 文件')
    sys.path.insert(0,str(WHEEL));logging.disable(logging.CRITICAL)
    from pypdf import PdfReader
    reader=PdfReader(io.BytesIO(data),strict=True)
    if reader.is_encrypted:raise ValueError('加密 PDF 无法读取，请先另存为未加密文件')
    total=len(reader.pages);parts=[];chars=0;missing=[];partial=total>50;read_pages=0
    for index in range(min(total,50)):
        page=reader.pages[index];stream=page.get_contents()
        if stream is not None and len(stream.get_data())>2*1024*1024:missing.append(index+1);partial=True;continue
        body=page.extract_text() or '';read_pages+=1
        if not body.strip():missing.append(index+1);partial=True;continue
        text=f'第{index+1}页\n'+body.strip()
        room=16000-chars
        if len(text)>room:parts.append(text[:room]);chars=16000;partial=True;break
        parts.append(text);chars+=len(text)+1
    if not parts:raise ValueError('PDF 没有可读取文字层，可能是扫描件或图片；本版不支持 OCR')
    if read_pages<total:partial=True
    notes=['仅提取 PDF 文字层，最多50页；不执行 JavaScript、不打开链接、不读取嵌入附件，表格顺序可能与版面不同']
    if missing:notes.append('以下页面未取得可读文字：'+','.join(map(str,missing)))
    return {'text':'\n'.join(parts),'partial':partial,'notes':notes,'characters':chars,'pages':total,'read_pages':read_pages}

if __name__=='__main__':
    try:
        handle=memory_limit();data=sys.stdin.buffer.read(10*1024*1024+1)
        if len(data)>10*1024*1024:raise ValueError('PDF 超过10 MiB上限')
        result=read_pdf(data)
    except (ValueError,RuntimeError) as error:result={'error':str(error)[:200]}
    except BaseException:result={'error':'PDF 内容损坏或超过解析资源上限，未读取'}
    sys.stdout.buffer.write(json.dumps(result,ensure_ascii=False).encode('utf-8'))
