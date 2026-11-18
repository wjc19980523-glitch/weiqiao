"""macOS process inspection using libproc; reject stale PID ownership records."""
import ctypes as C
import os
from pathlib import Path
import signal
import subprocess
import time


class BSDInfo(C.Structure):
    _fields_=([(name,C.c_uint32) for name in ('flags','status','xstatus','pid','ppid','uid','gid','ruid','rgid','svuid','svgid','reserved')]
        + [('comm',C.c_char*16),('name',C.c_char*32)]
        + [(name,C.c_uint32) for name in ('nfiles','pgid','pjobc','tdev','tpgid')]
        + [('nice',C.c_int32),('seconds',C.c_uint64),('microseconds',C.c_uint64)])


def library():
    lib=C.CDLL('/usr/lib/libproc.dylib',use_errno=True)
    lib.proc_pidpath.argtypes=[C.c_int,C.c_void_p,C.c_uint32];lib.proc_pidpath.restype=C.c_int
    lib.proc_pidinfo.argtypes=[C.c_int,C.c_int,C.c_uint64,C.c_void_p,C.c_int];lib.proc_pidinfo.restype=C.c_int
    return lib


def identity(pid):
    lib=library();info=BSDInfo();path=C.create_string_buffer(4096)
    if lib.proc_pidinfo(pid,3,0,C.byref(info),C.sizeof(info))!=C.sizeof(info) or info.pid!=pid or info.status==5:
        raise ValueError('Process unavailable')
    if info.uid!=os.geteuid() or info.ruid!=os.getuid():raise ValueError('Process owner mismatch')
    if lib.proc_pidpath(pid,path,len(path))<=0:raise ValueError('Cannot inspect executable')
    return Path(os.fsdecode(path.value)).resolve(),info.seconds*1_000_000+info.microseconds


class MacOwnedProcess:
    def __init__(self,pid,expected_path,created=None):
        if type(pid) is not int or pid<=0:raise ValueError('Invalid PID')
        self.pid=pid;self.path=Path(expected_path).resolve()
        path,self.created=identity(pid)
        if path!=self.path:raise ValueError('Executable mismatch')
        if created is not None and created!=self.created:raise ValueError('PID reused')

    def poll(self):
        try:return None if identity(self.pid)==(self.path,self.created) else 1
        except (OSError,ValueError):return 1

    def _signal(self,number):
        # macOS has no Windows-style held process handle. Revalidate immediately
        # before each signal, including path, current user and microsecond start.
        if self.poll() is None:
            try:os.kill(self.pid,number)
            except ProcessLookupError:pass

    def terminate(self):self._signal(signal.SIGTERM)
    def kill(self):self._signal(signal.SIGKILL)

    def wait(self,timeout):
        deadline=time.monotonic()+timeout
        while self.poll() is None:
            if time.monotonic()>=deadline:raise subprocess.TimeoutExpired('owned process',timeout)
            time.sleep(.1)
        return self.poll()

    def close(self):pass


def limit_pdf_memory(limit):
    """Sample resident memory; macOS RLIMIT_AS is not a reliable allocation cap."""
    import resource
    # CPU limit plus the parent's 20-second wall timeout bound parser execution.
    resource.setrlimit(resource.RLIMIT_CPU,(15,15))
    lib=library();buffer=C.create_string_buffer(96)
    def check(*_):
        if lib.proc_pidinfo(os.getpid(),4,0,buffer,len(buffer))!=len(buffer):
            raise RuntimeError('PDF 内存监测不可用')
        resident=int.from_bytes(buffer.raw[8:16],'little')
        if resident>limit:raise MemoryError('PDF resident memory limit exceeded')
    check()
    signal.signal(signal.SIGALRM,check);signal.setitimer(signal.ITIMER_REAL,.1,.1)
