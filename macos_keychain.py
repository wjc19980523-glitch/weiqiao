"""Login Keychain generic password access, without secrets in argv or disk files."""
import ctypes as C
import hashlib
from pathlib import Path

SERVICE=b'local.weiqiao.console.bot-token'
NOT_FOUND=-25300


def token(directory, value=None):
    account=hashlib.sha256(str(Path(directory).resolve()).encode('utf-8')).hexdigest().encode('ascii')
    sec=C.CDLL('/System/Library/Frameworks/Security.framework/Security')
    cf=C.CDLL('/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation')
    pointer=C.c_void_p; length=C.c_uint32; ref=C.POINTER(pointer)
    declarations={
        'SecKeychainFindGenericPassword':[pointer,length,C.c_char_p,length,C.c_char_p,C.POINTER(length),ref,ref],
        'SecKeychainAddGenericPassword':[pointer,length,C.c_char_p,length,C.c_char_p,length,pointer,ref],
        'SecKeychainItemModifyAttributesAndData':[pointer,pointer,length,pointer],
        'SecKeychainItemFreeContent':[pointer,pointer],
    }
    for name,args in declarations.items():
        fn=getattr(sec,name);fn.argtypes=args;fn.restype=C.c_int32
    cf.CFRelease.argtypes=[pointer];cf.CFRelease.restype=None
    size=length();data=pointer();item=pointer();buffer=None
    try:
        # Saving only needs an item reference, never reads the existing password.
        status=sec.SecKeychainFindGenericPassword(None,len(SERVICE),SERVICE,len(account),account,
            C.byref(size) if value is None else None,C.byref(data) if value is None else None,C.byref(item))
        if status not in (0,NOT_FOUND):raise ValueError('无法访问 macOS 钥匙串，请解锁登录钥匙串后重试')
        if value is None:
            if status==NOT_FOUND:return None
            if not data.value or size.value>8192:raise ValueError('钥匙串记录无效')
            return C.string_at(data,size.value).decode('utf-8')
        raw=value.encode('utf-8');buffer=C.create_string_buffer(raw)
        if status==NOT_FOUND:
            status=sec.SecKeychainAddGenericPassword(None,len(SERVICE),SERVICE,len(account),account,len(raw),buffer,C.byref(item))
        else:
            status=sec.SecKeychainItemModifyAttributesAndData(item,None,len(raw),buffer)
        if status:raise ValueError('macOS 钥匙串保存失败，请允许访问后重试')
    finally:
        if buffer is not None:C.memset(buffer,0,C.sizeof(buffer))
        if data.value:
            if size.value<=8192:C.memset(data,0,size.value)
            sec.SecKeychainItemFreeContent(None,data)
        if item.value:cf.CFRelease(item)
