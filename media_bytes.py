"""Bounded, non-executable media storage. No URLs or caller-selected paths."""
import hashlib
import io
from pathlib import Path
import struct
import wave
import threading
from integrations import Invalid

MAX_MEDIA_BYTES = 10*1024*1024
TYPES = {'image/png':('image','png'), 'image/jpeg':('image','jpg'),
         'audio/wav':('voice','wav'), 'audio/mpeg':('voice','mp3')}

def jpeg_extent(data):
    """Locate the real EOI via segment lengths and scan markers, never rfind.

    APP/EXIF segments can contain embedded JPEGs. Entropy-coded scan data uses
    FF00 escaping and restart markers; progressive images contain several scans.
    This checks the bounded container, not the decoded pixels.
    """
    if not data.startswith(b'\xff\xd8'):raise Invalid('JPEG 格式无效')
    pos=2;dimensions=None;scan=False;scans=0
    while pos<len(data):
        if scan:
            pos=data.find(b'\xff',pos)
            if pos<0:raise Invalid('JPEG 数据不完整')
        if data[pos]!=255:raise Invalid('JPEG 标记无效')
        while pos<len(data) and data[pos]==255:pos+=1
        if pos>=len(data):raise Invalid('JPEG 数据不完整')
        marker=data[pos];pos+=1
        if scan and (marker in (0,1) or 208<=marker<=215):continue
        scan=False
        if marker==217:
            if dimensions is None or not scans:raise Invalid('JPEG 缺少图像帧或扫描数据')
            return pos,*dimensions
        if marker in (0,216) or 208<=marker<=215:raise Invalid('JPEG 标记无效')
        if marker==1:continue
        if pos+2>len(data):raise Invalid('JPEG 数据不完整')
        length=int.from_bytes(data[pos:pos+2],'big')
        if length<2 or pos+length>len(data):raise Invalid('JPEG 数据不完整')
        if marker in (192,193,194):
            if dimensions is not None or length<8 or length!=8+3*data[pos+7]:raise Invalid('JPEG 尺寸缺失')
            height,width=struct.unpack('>HH',data[pos+3:pos+7])
            if not 0<width<=8192 or not 0<height<=8192 or width*height>16777216:raise Invalid('JPEG 尺寸无效或过大')
            dimensions=(width,height)
        elif marker==218:
            if dimensions is None or length<6 or not data[pos+2] or length!=6+2*data[pos+2]:raise Invalid('JPEG 扫描头无效')
            scan=True;scans+=1
        pos+=length
    raise Invalid('JPEG 数据不完整')


def normalize_incoming_media(data,mime,kind):
    """Remove only JPEG trailers after the native size/SHA check succeeds.

    WeChat and cameras append auxiliary metadata. Retain every byte through the
    actual EOI, including EXIF and all scans, without recompression or resizing.
    The native cached original remains untouched.
    """
    if not isinstance(data,bytes) or not 0<len(data)<=MAX_MEDIA_BYTES:raise Invalid('图片或音频须为 1 字节至 10 MiB')
    if kind=='image' and mime=='image/jpeg':
        end,_,_=jpeg_extent(data)
        data=data[:end]
    inspect_media(data,mime,kind)
    return data


def mp3_duration(data):
    """Validate complete Layer III frame boundaries, including VBR files."""
    pos=0;duration=0;frames=0
    if data.startswith(b'ID3'):
        if len(data)<10 or data[3] not in (2,3,4) or any(b&128 for b in data[6:10]):raise Invalid('MP3 标签无效')
        size=0
        for b in data[6:10]:size=(size<<7)|b
        pos=10+size+(10 if data[3]==4 and data[5]&16 else 0)
    end=len(data)-128 if len(data)>=128 and data[-128:-125]==b'TAG' else len(data)
    while pos+4<=end:
        h=int.from_bytes(data[pos:pos+4],'big');version=(h>>19)&3;layer=(h>>17)&3;index=(h>>12)&15;rate=(h>>10)&3
        if h>>21!=2047 or version==1 or layer!=1 or index in (0,15) or rate==3:raise Invalid('MP3 帧无效或格式不支持')
        bitrate=([0,32,40,48,56,64,80,96,112,128,160,192,224,256,320] if version==3 else [0,8,16,24,32,40,48,56,64,80,96,112,128,144,160])[index]
        sample_rate=[44100,48000,32000][rate]//(1 if version==3 else 2 if version==2 else 4)
        length=(144000 if version==3 else 72000)*bitrate//sample_rate+((h>>9)&1)
        if pos+length>end:raise Invalid('MP3 数据不完整')
        duration+=(1152 if version==3 else 576)/sample_rate;pos+=length;frames+=1
        if duration>60:raise Invalid('MP3 语音不能超过60秒')
    if not frames or pos!=end:raise Invalid('MP3 数据不完整')
    return duration

def inspect_media(data, mime, kind):
    if not isinstance(data,bytes) or not 0 < len(data) <= MAX_MEDIA_BYTES:
        raise Invalid('图片或音频须为 1 字节至 10 MiB')
    if mime not in TYPES or TYPES[mime][0]!=kind:
        raise Invalid('支持 PNG/JPEG 图片与 WAV/MP3 语音；不接受网址或其他文件')
    if mime=='image/png':
        if len(data)<45 or data[:8]!=b'\x89PNG\r\n\x1a\n' or data[12:16]!=b'IHDR':raise Invalid('PNG 格式无效')
        width,height=struct.unpack('>II',data[16:24])
        if not 0<width<=8192 or not 0<height<=8192 or width*height>16777216:raise Invalid('图片尺寸过大')
    elif mime=='image/jpeg':
        end,width,height=jpeg_extent(data)
        if end!=len(data):raise Invalid('JPEG 含有未规范化的尾部数据')
    elif mime=='audio/wav':
        try:
            with wave.open(io.BytesIO(data),'rb') as audio:
                duration=audio.getnframes()/audio.getframerate()
                if audio.getcomptype()!='NONE' or audio.getnchannels() not in (1,2) or audio.getsampwidth() not in (1,2,3,4) or not 0<duration<=60:raise ValueError()
                expected=audio.getnframes()*audio.getnchannels()*audio.getsampwidth()
                if len(audio.readframes(audio.getnframes()))!=expected:raise ValueError()
        except (wave.Error,EOFError,ValueError,ZeroDivisionError):raise Invalid('WAV 须为完整 PCM 音频，长度不超过 60 秒') from None
    else:
        mp3_duration(data)
    return {'kind':kind,'mime':mime,'size':len(data),'sha256':hashlib.sha256(data).hexdigest(),'extension':TYPES[mime][1]}


class MediaBytes:
    def __init__(self,data_dir):
        self.directory=Path(data_dir)/'chat-media';self.directory.mkdir(exist_ok=True)
        self.lock=threading.RLock()
    def put(self,data,mime,kind):
        with self.lock:return self._put(data,mime,kind)
    def _put(self,data,mime,kind):
        info=inspect_media(data,mime,kind);info['name']=info['sha256']+'.'+info['extension']
        path=self.directory/info['name']
        if not path.exists():
            # Exclusive creation prevents a concurrent request replacing another blob.
            try:
                with path.open('xb') as file:file.write(data)
            except FileExistsError:pass
        if hashlib.sha256(path.read_bytes()).hexdigest()!=info['sha256']:raise Invalid('媒体缓存完整性校验失败')
        return info
    def read(self,row):
        import re
        if not re.fullmatch(r'[0-9a-f]{64}\.(png|jpg|wav|mp3)',row['name']):raise Invalid('媒体缓存编号无效')
        path=self.directory/row['name']
        try:
            if path.stat().st_size>MAX_MEDIA_BYTES:raise ValueError()
            data=path.read_bytes()
            if len(data)!=row['size'] or hashlib.sha256(data).hexdigest()!=row['sha256']:raise ValueError()
            return data
        except (OSError,ValueError):raise Invalid('媒体缓存丢失或已变化') from None
