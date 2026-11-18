"""Keep a handle to a verified Windows child during a local maintenance handoff."""
import ctypes
from ctypes import wintypes
import os
from pathlib import Path
import subprocess
import time
import sys


class OwnedProcess:
    def __init__(self,pid,expected_path,created=None):
        if os.name!='nt' or type(pid) is not int or pid<=0:raise ValueError('Windows PID required')
        k=ctypes.WinDLL('kernel32',use_last_error=True);self.k=k;self.pid=pid
        k.OpenProcess.argtypes=[wintypes.DWORD,wintypes.BOOL,wintypes.DWORD];k.OpenProcess.restype=wintypes.HANDLE
        for name,args in [('CloseHandle',[wintypes.HANDLE]),('GetExitCodeProcess',[wintypes.HANDLE,ctypes.POINTER(wintypes.DWORD)]),('TerminateProcess',[wintypes.HANDLE,wintypes.UINT]),('QueryFullProcessImageNameW',[wintypes.HANDLE,wintypes.DWORD,wintypes.LPWSTR,ctypes.POINTER(wintypes.DWORD)]),('GetProcessTimes',[wintypes.HANDLE]+[ctypes.POINTER(wintypes.FILETIME)]*4)]:
            getattr(k,name).argtypes=args;getattr(k,name).restype=wintypes.BOOL
        self.handle=k.OpenProcess(0x1000|0x100000|1,False,pid)
        if not self.handle:raise ValueError('Process unavailable')
        try:
            buf=ctypes.create_unicode_buffer(32768);size=wintypes.DWORD(len(buf))
            if not k.QueryFullProcessImageNameW(self.handle,0,buf,ctypes.byref(size)):raise ValueError('Cannot inspect executable')
            if Path(buf.value).resolve()!=Path(expected_path).resolve():raise ValueError('Executable mismatch')
            times=[wintypes.FILETIME() for _ in range(4)]
            if not k.GetProcessTimes(self.handle,*[ctypes.byref(t) for t in times]):raise ValueError('Cannot inspect creation')
            self.created=(times[0].dwHighDateTime<<32)|times[0].dwLowDateTime
            if created is not None and created!=self.created:raise ValueError('PID reused')
            if self.poll() is not None:raise ValueError('Process stopped')
        except Exception:self.close();raise

    def poll(self):
        code=wintypes.DWORD()
        if not self.handle or not self.k.GetExitCodeProcess(self.handle,ctypes.byref(code)):return 1
        return None if code.value==259 else code.value

    def terminate(self):
        if self.poll() is None and not self.k.TerminateProcess(self.handle,0):raise OSError('Cannot stop owned process')

    kill=terminate

    def wait(self,timeout):
        end=time.monotonic()+timeout
        while self.poll() is None:
            if time.monotonic()>=end:raise subprocess.TimeoutExpired('owned process',timeout)
            time.sleep(.05)
        return self.poll()

    def close(self):
        if getattr(self,'handle',None):self.k.CloseHandle(self.handle);self.handle=None

    def __del__(self):self.close()


if sys.platform=='darwin':
    from macos_process import MacOwnedProcess as OwnedProcess
