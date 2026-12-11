"""Windows Job ownership established atomically with process creation.

Popen still owns pipes, communication, waiting and the process handle. Only its
Windows CreateProcess boundary is extended with JOB_LIST and HANDLE_LIST.
There is no suspended/unbound child, fallback launcher, or inheritable Job handle.
"""
import ctypes
from ctypes import wintypes as W
import os
import subprocess
import sys


class _BasicLimits(ctypes.Structure):
    _fields_ = [('process_time', ctypes.c_longlong), ('job_time', ctypes.c_longlong),
                ('flags', W.DWORD), ('min_ws', ctypes.c_size_t), ('max_ws', ctypes.c_size_t),
                ('active', W.DWORD), ('affinity', ctypes.c_size_t),
                ('priority', W.DWORD), ('scheduling', W.DWORD)]


class _ExtendedLimits(ctypes.Structure):
    _fields_ = [('basic', _BasicLimits), ('io', ctypes.c_ulonglong * 6),
                ('process_memory', ctypes.c_size_t), ('job_memory', ctypes.c_size_t),
                ('peak_process', ctypes.c_size_t), ('peak_job', ctypes.c_size_t)]


class _Startup(ctypes.Structure):
    _fields_ = [('cb', W.DWORD), ('reserved', W.LPWSTR), ('desktop', W.LPWSTR), ('title', W.LPWSTR),
                ('x', W.DWORD), ('y', W.DWORD), ('width', W.DWORD), ('height', W.DWORD),
                ('chars_x', W.DWORD), ('chars_y', W.DWORD), ('fill', W.DWORD), ('flags', W.DWORD),
                ('show', W.WORD), ('reserved_size', W.WORD), ('reserved_bytes', ctypes.c_void_p),
                ('stdin', W.HANDLE), ('stdout', W.HANDLE), ('stderr', W.HANDLE)]


class _StartupEx(ctypes.Structure):
    _fields_ = [('startup', _Startup), ('attributes', ctypes.c_void_p)]


class _ProcessInfo(ctypes.Structure):
    _fields_ = [('process', W.HANDLE), ('thread', W.HANDLE), ('pid', W.DWORD), ('tid', W.DWORD)]


def _kernel():
    kernel = ctypes.WinDLL('kernel32', use_last_error=True)
    for name, args, result in [
        ('CreateJobObjectW', [ctypes.c_void_p, W.LPCWSTR], W.HANDLE),
        ('SetInformationJobObject', [W.HANDLE, ctypes.c_int, ctypes.c_void_p, W.DWORD], W.BOOL),
        ('TerminateJobObject', [W.HANDLE, W.UINT], W.BOOL),
        ('CloseHandle', [W.HANDLE], W.BOOL),
        ('InitializeProcThreadAttributeList', [ctypes.c_void_p, W.DWORD, W.DWORD,
                                             ctypes.POINTER(ctypes.c_size_t)], W.BOOL),
        ('UpdateProcThreadAttribute', [ctypes.c_void_p, W.DWORD, ctypes.c_size_t, ctypes.c_void_p,
                                      ctypes.c_size_t, ctypes.c_void_p, ctypes.c_void_p], W.BOOL),
        ('DeleteProcThreadAttributeList', [ctypes.c_void_p], None),
        ('CreateProcessW', [W.LPCWSTR, W.LPWSTR, ctypes.c_void_p, ctypes.c_void_p, W.BOOL, W.DWORD,
                            ctypes.c_void_p, W.LPCWSTR, ctypes.c_void_p,
                            ctypes.POINTER(_ProcessInfo)], W.BOOL),
    ]:
        function = getattr(kernel, name)
        function.argtypes, function.restype = args, result
    return kernel


def create_job():
    kernel = _kernel()
    job = kernel.CreateJobObjectW(None, None)  # non-inheritable, parent owns the only Job handle
    if not job:
        raise ctypes.WinError(ctypes.get_last_error())
    limits = _ExtendedLimits()
    limits.basic.flags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
    if not kernel.SetInformationJobObject(job, 9, ctypes.byref(limits), ctypes.sizeof(limits)):
        error = ctypes.get_last_error()
        kernel.CloseHandle(job)
        raise ctypes.WinError(error)
    return kernel, job


def _create_process(kernel, job, executable, command, cwd, env, flags, handles):
    """No user code can run outside this Job, including if the caller is killed."""
    size = ctypes.c_size_t()
    kernel.InitializeProcThreadAttributeList(None, 2, 0, ctypes.byref(size))
    if not size.value:
        raise ctypes.WinError(ctypes.get_last_error())
    storage = ctypes.create_string_buffer(size.value)
    if not kernel.InitializeProcThreadAttributeList(storage, 2, 0, ctypes.byref(size)):
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        jobs = (W.HANDLE * 1)(job)
        unique = list(dict.fromkeys(handles))
        inherited = (W.HANDLE * len(unique))(*unique)
        for attribute, value in ((0x2000D, jobs), (0x20002, inherited)):
            if not kernel.UpdateProcThreadAttribute(storage, 0, attribute, value, ctypes.sizeof(value), None, None):
                raise ctypes.WinError(ctypes.get_last_error())
        startup = _StartupEx()
        startup.startup.cb = ctypes.sizeof(startup)
        startup.startup.flags = 0x100  # STARTF_USESTDHANDLES
        startup.startup.stdin, startup.startup.stdout, startup.startup.stderr = handles[:3]
        startup.attributes = ctypes.cast(storage, ctypes.c_void_p)
        environment = None
        if env is not None:
            for key, value in env.items():
                if '\0' in key or '\0' in value or '=' in key[1:]:
                    raise ValueError('invalid process environment')
            environment = ctypes.create_unicode_buffer(''.join(
                key + '=' + value + '\0' for key, value in sorted(env.items(), key=lambda item: item[0].upper())) + '\0')
        result = _ProcessInfo()
        if not kernel.CreateProcessW(executable, ctypes.create_unicode_buffer(command), None, None, True,
                flags | 0x80000 | 0x400, environment, cwd, ctypes.byref(startup), ctypes.byref(result)):
            raise ctypes.WinError(ctypes.get_last_error())
        kernel.CloseHandle(result.thread)
        return result.process, result.pid
    finally:
        kernel.DeleteProcThreadAttributeList(storage)


class JobPopen(subprocess.Popen):
    def __init__(self, job, *args, **kwargs):
        self._runtime_job = job
        super().__init__(*args, **kwargs)

    def _execute_child(self, args, executable, preexec_fn, close_fds, pass_fds, cwd, env,
                       startupinfo, creationflags, shell, p2cread, p2cwrite, c2pread, c2pwrite,
                       errread, errwrite, *unused):
        # This private stdlib boundary is Windows-specific. Fail closed for unsupported options.
        if (os.name != 'nt' or shell or startupinfo is not None or not close_fds or pass_fds
                or preexec_fn is not None or not isinstance(args, (list, tuple))):
            raise ValueError('unsupported Runtime Job process options')
        if -1 in (p2cread, c2pwrite, errwrite):
            raise ValueError('Runtime Job requires explicit standard handles')
        executable = os.fsdecode(executable or args[0])
        command = subprocess.list2cmdline(args)
        cwd = os.fsdecode(cwd) if cwd is not None else None
        sys.audit('subprocess.Popen', executable, command, cwd, env)
        try:
            handle, pid = _create_process(self._runtime_job[0], self._runtime_job[1], executable,
                command, cwd, env, creationflags, [int(p2cread), int(c2pwrite), int(errwrite)])
            self._handle = subprocess.Handle(handle)
            self.pid, self._child_created = pid, True
        finally:
            self._close_pipe_fds(p2cread, p2cwrite, c2pread, c2pwrite, errread, errwrite)
