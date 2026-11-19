"""User-scoped DPAPI / macOS Keychain storage. No credentials in SQLite."""
import ctypes
from ctypes import wintypes
import json
import os
import sys
from pathlib import Path


def _dpapi(value, decrypt=False):
    if os.name != 'nt':
        raise ValueError('本地加密密钥仅支持 Windows；其他系统请使用进程环境变量')
    class Blob(ctypes.Structure):
        _fields_ = [('size', wintypes.DWORD), ('data', ctypes.POINTER(ctypes.c_ubyte))]
    crypt = ctypes.WinDLL('crypt32', use_last_error=True)
    kernel = ctypes.WinDLL('kernel32', use_last_error=True)
    pointer = ctypes.POINTER(Blob)
    fn = crypt.CryptUnprotectData if decrypt else crypt.CryptProtectData
    fn.argtypes = [pointer, ctypes.c_void_p, pointer, ctypes.c_void_p, ctypes.c_void_p, wintypes.DWORD, pointer]
    fn.restype = wintypes.BOOL
    kernel.LocalFree.argtypes = [ctypes.c_void_p]
    kernel.LocalFree.restype = ctypes.c_void_p
    buffer = (ctypes.c_ubyte * len(value)).from_buffer_copy(value)
    incoming = Blob(len(value), buffer)
    outgoing = Blob()
    try:
        # UI_FORBIDDEN only: do not enable LOCAL_MACHINE (which broadens decryption access).
        if not fn(ctypes.byref(incoming), None, None, None, None, 1, ctypes.byref(outgoing)):
            raise ValueError('Windows 密钥加密或解密失败，请使用原 Windows 账号重新配置')
        return ctypes.string_at(outgoing.data, outgoing.size)
    finally:
        ctypes.memset(buffer, 0, len(value))
        if outgoing.data:
            ctypes.memset(outgoing.data, 0, outgoing.size)
            kernel.LocalFree(ctypes.cast(outgoing.data, ctypes.c_void_p))


def save_bot_token(directory, token):
    if not isinstance(token,str) or not token or len(token)>8192 or not token.isascii() or any(ord(c)<33 or ord(c)==127 for c in token):
        raise ValueError('请输入 key 原值，不要包含空格或换行')
    if token.lower().startswith(('authorization:', 'bearer')):
        raise ValueError('请输入 key，不要输入完整 header')
    if sys.platform == 'linux' and os.environ.get('WQ_CLOUD') == '1':
        from cloud.secret_store import save
        save(directory, token)
        return
    if sys.platform=='darwin':
        from macos_keychain import token as keychain_token
        keychain_token(directory,token)
        return
    encrypted = _dpapi(token.encode('utf-8'))
    destination = Path(directory) / 'bot-webhook-token.dpapi'
    destination.parent.mkdir(parents=True,exist_ok=True)
    pending = destination.with_suffix('.pending')
    pending.write_bytes(encrypted)
    os.replace(pending,destination)


def bot_token(directory=None):
    if directory is None:
        return os.environ.get('BOT_WEBHOOK_TOKEN','')
    if sys.platform == 'linux' and os.environ.get('WQ_CLOUD') == '1':
        from cloud.secret_store import read
        return read(directory)
    if sys.platform=='darwin':
        from macos_keychain import token as keychain_token
        try:
            saved=keychain_token(directory)
            return os.environ.get('BOT_WEBHOOK_TOKEN','') if saved is None else saved
        except (OSError,ValueError):return ''
    path = Path(directory) / 'bot-webhook-token.dpapi'
    try:
        if not path.is_file():
            return os.environ.get('BOT_WEBHOOK_TOKEN','')
        if path.stat().st_size>65536:
            return ''
        return _dpapi(path.read_bytes(),decrypt=True).decode('utf-8')
    except (OSError,ValueError):
        return ''  # Fail closed, never reveal encryption error contents or ciphertext.


def approve_host(directory, host):
    path = Path(directory) / 'webhook-hosts.json'
    hosts = sorted(allowed_hosts(directory) | {host})
    pending = path.with_suffix('.pending')
    pending.write_text(json.dumps(hosts),encoding='utf-8')
    os.replace(pending,path)


def allowed_hosts(directory=None):
    hosts = {x.strip().lower() for x in os.environ.get('BOT_ALLOWED_WEBHOOK_HOSTS','').split(',') if x.strip()}
    if directory is not None:
        path = Path(directory) / 'webhook-hosts.json'
        try:
            if path.is_file() and path.stat().st_size<=4096:
                local = json.loads(path.read_text(encoding='utf-8'))
                if isinstance(local,list) and all(isinstance(h,str) and 0<len(h)<=253 for h in local):
                    hosts.update(h.lower() for h in local)
        except (OSError,ValueError):
            pass
    return hosts
