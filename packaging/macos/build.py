"""Build an Apple Silicon .app ZIP on Windows or macOS, preserving POSIX modes.

Only explicit runtime sources and SHA-pinned dependencies enter the archive.
No access to the project's account data is needed by this builder.
"""
import argparse
import ast
import hashlib
import io
import json
from pathlib import Path, PurePosixPath
import plistlib
import posixpath
import stat
import struct
import tarfile
import urllib.request
import zipfile

ROOT=Path(__file__).resolve().parents[2]
HERE=Path(__file__).resolve().parent
APP='微桥.app/Contents/'
RES=APP+'Resources/'
CODE=RES+'platform/'
PYTHON=RES+'python/'
SOURCES='''agent_wechat app bot_preferences bridge_timing callback_auth callback_gateway
callback_runtime chat_context chat_delivery chat_documents chat_media connection_setup
connections core_features db document_reader external_relay feedback grok_input grok_scheduler grok_tools
group_welcome group_workspaces integrations launch local_credentials macos_keychain macos_launcher
macos_process media_bytes media_delivery media_samples native_connection native_runtime
owned_process pdf_reader_worker personal_reports private_todos prepare_callback real_bridge reminder_dispatcher
reminders report_delivery report_image report_image_pillow reporting runtime_platform
schedule_parser service share_review share_review_image wechat wechat_runtime'''.split()
STATIC='''app.js connections.js core.js groups.js index.html media.js memory.js personal.js
setup.js style.css wechat.js workspace.css workspace.js'''.split()
PDF_SHA='47cca6b24bdcf4c4d65b5f7b8b972535c61710a061261e737688777cfd9a7bfb'


def clean_path(name):
    p=PurePosixPath(name)
    if p.is_absolute() or '..' in p.parts or '\\' in name or '\x00' in name or ':' in name:
        raise ValueError('Unsafe archive path: '+name)
    return str(p)


def macho(data):
    if data[:4]!=b'\xcf\xfa\xed\xfe':return None
    _,cpu,subtype,kind,count,command_bytes,flags,reserved=struct.unpack_from('<8I',data)
    if cpu!=0x100000c:raise ValueError('Non-ARM64 Mach-O found')
    cursor=32;minimum=(0,0,0);libraries=[];rpaths=[]
    for _ in range(count):
        cmd,size=struct.unpack_from('<II',data,cursor)
        if size<8 or cursor+size>32+command_bytes:raise ValueError('Invalid Mach-O load command')
        if cmd in (0x24,0x32):
            packed=struct.unpack_from('<I',data,cursor+(12 if cmd==0x32 else 8))[0]
            minimum=max(minimum,(packed>>16,(packed>>8)&255,packed&255))
        if cmd in (0xc,0x80000018,0x8000001f,0x8000001c):
            start=struct.unpack_from('<I',data,cursor+8)[0]
            name=data[cursor+start:cursor+size].split(b'\0')[0].decode('utf-8')
            (rpaths if cmd==0x8000001c else libraries).append(name)
        cursor+=size
    return {'arch':'arm64','minimum_macos':list(minimum),'libraries':libraries,'rpaths':rpaths}


class Bundle:
    def __init__(self):self.entries={};self.binaries={}

    def add(self,name,data,mode=0o644,*,link=False):
        name=clean_path(name)
        if name in self.entries:raise ValueError('Duplicate archive member: '+name)
        if link:
            target=data.decode('utf-8')
            if target.startswith('/') or '\\' in target:raise ValueError('Unsafe symlink')
            resolved=posixpath.normpath(posixpath.join(posixpath.dirname(name),target))
            if not resolved.startswith(RES):raise ValueError('Escaping symlink')
        else:
            binary=macho(data)
            if binary:
                if tuple(binary['minimum_macos'])>(15,0,0):raise ValueError('Unexpected OS requirement: '+name)
                self.binaries[name]=binary
        self.entries[name]=(data,mode,link)

    def validate(self):
        for name,(data,_,link) in self.entries.items():
            if name.endswith(('.exe','.dll','.dpapi','.sqlite3')):
                raise ValueError('Non-Mac or private file in package: '+name)
            if link:
                target=posixpath.normpath(posixpath.join(posixpath.dirname(name),data.decode()))
                if target not in self.entries:raise ValueError('Dangling symlink: '+name)
            if name.startswith(CODE):
                relative=PurePosixPath(name[len(CODE):])
                if any(p in ('data','.test-artifacts','tests','fixtures','__pycache__') for p in relative.parts):
                    raise ValueError('Private/development directory in package')
                if relative.suffix in ('.sqlite3','.db','.dpapi','.exe','.log','.pem'):
                    raise ValueError('Unexpected runtime file: '+name)
        # All local Python imports must be carried along, including lazy imports.
        modules=set(SOURCES)
        for module in SOURCES:
            tree=ast.parse(self.entries[CODE+module+'.py'][0])
            for node in ast.walk(tree):
                names=[node.module] if isinstance(node,ast.ImportFrom) else [n.name for n in node.names] if isinstance(node,ast.Import) else []
                for imported in names:
                    top=(imported or '').split('.')[0]
                    if (ROOT/(top+'.py')).exists() and top not in modules:raise ValueError('Missing local module: '+top)
        # Check non-system dylibs are present. Main Python's rpath covers extensions.
        for name,info in self.binaries.items():
            for lib in info['libraries']:
                if lib.startswith(('/System/Library/','/usr/lib/')):continue
                if lib.startswith('@loader_path/'):
                    resolved=posixpath.normpath(posixpath.join(posixpath.dirname(name),lib[len('@loader_path/'):]))
                elif lib.startswith('@executable_path/'):
                    resolved=posixpath.normpath(posixpath.join(PYTHON+'bin',lib[len('@executable_path/'):]))
                elif lib.startswith('@rpath/'):
                    resolved=PYTHON+'lib/'+lib[len('@rpath/'):]
                else:raise ValueError('External dynamic library: '+lib)
                if resolved not in self.entries:raise ValueError('Missing dynamic library '+lib+' for '+name)

    def write(self,path):
        self.validate()
        manifest={name:{'sha256':hashlib.sha256(data).hexdigest(),'size':len(data),'mode':oct(mode),'symlink':link}
                  for name,(data,mode,link) in sorted(self.entries.items())}
        self.add(RES+'manifest.json',json.dumps({'files':manifest,'binaries':self.binaries},ensure_ascii=False,indent=2).encode('utf-8'))
        path.parent.mkdir(parents=True,exist_ok=True)
        temporary=path.with_suffix('.building.zip')
        with zipfile.ZipFile(temporary,'w',compression=zipfile.ZIP_DEFLATED,compresslevel=6) as archive:
            directories={str(parent)+'/' for name in self.entries for parent in PurePosixPath(name).parents if str(parent)!='.'}
            for name in sorted(directories):
                info=zipfile.ZipInfo(name,date_time=(2026,11,18,0,0,0));info.create_system=3
                info.external_attr=((stat.S_IFDIR|0o755)<<16)|0x10;archive.writestr(info,b'')
            for name,(data,mode,link) in sorted(self.entries.items()):
                info=zipfile.ZipInfo(name,date_time=(2026,11,18,0,0,0));info.create_system=3
                info.external_attr=((stat.S_IFLNK if link else stat.S_IFREG)|mode)<<16
                info.compress_type=zipfile.ZIP_DEFLATED;archive.writestr(info,data)
        with zipfile.ZipFile(temporary) as archive:
            if archive.testzip() is not None:raise ValueError('ZIP CRC check failed')
            for name,record in manifest.items():
                if hashlib.sha256(archive.read(name)).hexdigest()!=record['sha256']:raise ValueError('ZIP content mismatch')
        temporary.replace(path)
        digest=hashlib.sha256(path.read_bytes()).hexdigest()
        path.with_suffix('.zip.sha256').write_text(digest+'  '+path.name+'\n',encoding='utf-8')
        return {'path':str(path),'size':path.stat().st_size,'sha256':digest,'files':len(self.entries),'arm64_binaries':len(self.binaries),'minimum_macos':'15.0'}


def dependency_files(cache):
    cache.mkdir(parents=True,exist_ok=True)
    dependencies=json.loads((HERE/'dependencies.json').read_text(encoding='utf-8'))
    result=[]
    for entry in dependencies:
        if 'win_amd64' in entry['name']:continue # Used only for local rendering QA.
        path=cache/entry['name']
        if not path.exists():
            request=urllib.request.Request(entry['url'],headers={'User-Agent':'Weiqiao-macOS-builder/1'})
            with urllib.request.urlopen(request,timeout=120) as response:data=response.read(entry['size']+1)
            if len(data)!=entry['size'] or hashlib.sha256(data).hexdigest()!=entry['sha256']:
                raise ValueError('Dependency download mismatch: '+entry['name'])
            path.write_bytes(data)
        if hashlib.sha256(path.read_bytes()).hexdigest()!=entry['sha256']:raise ValueError('Dependency digest mismatch: '+entry['name'])
        result.append(entry)
    return result


def build(cache,output):
    deps=dependency_files(cache);bundle=Bundle()
    info={'CFBundleDevelopmentRegion':'zh_CN','CFBundleDisplayName':'微桥','CFBundleName':'微桥',
          'CFBundleExecutable':'Weiqiao','CFBundleIdentifier':'local.weiqiao.console',
          'CFBundleInfoDictionaryVersion':'6.0','CFBundlePackageType':'APPL',
          'CFBundleShortVersionString':'1.0.3','CFBundleVersion':'20261118.3',
          'LSMinimumSystemVersion':'15.0','LSArchitecturePriority':['arm64'],'LSUIElement':True,
          'NSHighResolutionCapable':True}
    bundle.add(APP+'Info.plist',plistlib.dumps(info));bundle.add(APP+'PkgInfo',b'APPL????')
    for name,dest in [('Weiqiao',APP+'MacOS/Weiqiao'),('停止微桥.command','停止微桥.command'),('使用说明.txt','使用说明.txt')]:
        bundle.add(dest,(HERE/name).read_text(encoding='utf-8').encode('utf-8'),0o644 if name.endswith('.txt') else 0o755)
    for name in SOURCES:bundle.add(CODE+name+'.py',(ROOT/(name+'.py')).read_text(encoding='utf-8').encode('utf-8'))
    for name in STATIC:bundle.add(CODE+'static/'+name,(ROOT/'static'/name).read_bytes())
    pdf=(ROOT/'vendor/pypdf-7.1.0-py3-none-any.whl').read_bytes()
    if hashlib.sha256(pdf).hexdigest()!=PDF_SHA:raise ValueError('PDF wheel mismatch')
    bundle.add(CODE+'vendor/pypdf-7.1.0-py3-none-any.whl',pdf)
    with tarfile.open(cache/'python.tar.gz') as archive:
        for member in archive:
            name=clean_path(member.name)
            if not name.startswith('python/'):raise ValueError('Unexpected Python archive root')
            # The app never installs packages. Exclude pip, including its bundled
            # Windows launcher executables; dependencies are supplied explicitly.
            if name.startswith(('python/lib/python3.12/site-packages/pip/','python/lib/python3.12/site-packages/pip-','python/bin/pip')):continue
            if member.isdir():continue
            if member.issym():bundle.add(RES+name,member.linkname.encode(),0o777,link=True)
            elif member.isfile():bundle.add(RES+name,archive.extractfile(member).read(),member.mode&0o777)
            else:raise ValueError('Unsupported Python archive member')
    for entry in deps:
        name=entry['name']
        if name.startswith('python-LICENSE') or name=='python-python-licenses.rst':
            bundle.add(RES+'licenses/python/'+name[len('python-'):],(cache/name).read_bytes())
        if name.endswith('.whl'):
            with zipfile.ZipFile(cache/name) as wheel:
                for item in wheel.infolist():
                    if item.is_dir():continue
                    member=clean_path(item.filename)
                    bundle.add(PYTHON+'lib/python3.12/site-packages/'+member,wheel.read(item),0o755 if member.endswith(('.so','.dylib')) else 0o644)
    with tarfile.open(cache/'cloudflared.tgz') as archive:
        members=[m for m in archive if m.isfile() and m.name in ('cloudflared','./cloudflared')]
        if len(members)!=1:raise ValueError('Unexpected cloudflared archive')
        payload=archive.extractfile(members[0]).read()
        if hashlib.sha256(payload).hexdigest()!='97e24268d9704a570fab276293028f3580ae2c7d5d2678621a4809e90f776a5e':raise ValueError('Tunnel binary mismatch')
        bundle.add(CODE+'tools/cloudflared-2026.11.0/cloudflared',payload,0o755)
    for name,dest,mode in [
        ('wx','tools/agent-wechat-2.5.0/wx',0o755),
        ('wx-NOTICES.txt','tools/agent-wechat-2.5.0/THIRD-PARTY-NOTICES.txt',0o644),
        ('wx-LICENSE','tools/agent-wechat-2.5.0/LICENSE',0o644),
        ('cloudflared-LICENSE','tools/cloudflared-2026.11.0/LICENSE',0o644),
        ('NotoSansCJKsc-Regular.otf','vendor/NotoSansCJKsc-Regular.otf',0o644),
        ('Noto-OFL.txt','vendor/Noto-OFL.txt',0o644),
    ]:bundle.add(CODE+dest,(cache/name).read_bytes(),mode)
    bundle.add(RES+'dependencies.json',json.dumps(deps,indent=2).encode())
    return bundle.write(output)


if __name__=='__main__':
    parser=argparse.ArgumentParser()
    parser.add_argument('--cache',type=Path,default=ROOT/'.test-artifacts/macos-cache')
    parser.add_argument('--output',type=Path,default=ROOT/'dist/微桥-macOS-AppleSilicon-20261118-循环任务修复版.zip')
    args=parser.parse_args();print(json.dumps(build(args.cache,args.output),ensure_ascii=False,indent=2))
