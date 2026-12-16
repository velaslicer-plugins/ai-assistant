"""Windows job objects: the agent and everything it starts (codex app-server, its commands) live in a job that is killed
when the plugin stops it or when the app ends (the handle closes with the process: JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE).

macOS: no job objects. Each process is started in a session of its own (start_new_session, so its process group id is
its pid) and kill() ends every added group with SIGKILL. A crash of the app itself kills nothing: Codex app-server and
the core end on their own when their stdin closes."""

import ctypes
import os
import signal
import threading

if os.name == "nt":
    from ctypes import wintypes
else:   # the structures below are only declared there (ctypes.wintypes is Windows-only on older Pythons)
    class wintypes:
        DWORD = ctypes.c_uint32
        HANDLE = ctypes.c_void_p

_JobObjectExtendedLimitInformation = 9
_JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x2000
_PROCESS_SET_QUOTA = 0x0100
_PROCESS_TERMINATE = 0x0001


class _IoCounters(ctypes.Structure):
    _fields_ = [(n, ctypes.c_ulonglong) for n in ("r", "w", "o", "rb", "wb", "ob")]


class _BasicLimit(ctypes.Structure):
    _fields_ = [("PerProcessUserTimeLimit", ctypes.c_longlong), ("PerJobUserTimeLimit", ctypes.c_longlong),
                ("LimitFlags", wintypes.DWORD), ("MinimumWorkingSetSize", ctypes.c_size_t),
                ("MaximumWorkingSetSize", ctypes.c_size_t), ("ActiveProcessLimit", wintypes.DWORD),
                ("Affinity", ctypes.c_size_t), ("PriorityClass", wintypes.DWORD), ("SchedulingClass", wintypes.DWORD)]


class _ExtendedLimit(ctypes.Structure):
    _fields_ = [("BasicLimitInformation", _BasicLimit), ("IoInfo", _IoCounters), ("ProcessMemoryLimit", ctypes.c_size_t),
                ("JobMemoryLimit", ctypes.c_size_t), ("PeakProcessMemoryUsed", ctypes.c_size_t), ("PeakJobMemoryUsed", ctypes.c_size_t)]


class Job:
    """A kill-on-close job; add(pid) puts a started process in it (children it starts later follow)."""

    def __init__(self):
        self.handle = None
        self._lock = threading.Lock()
        self._groups = []       # macOS: the process groups added (pids of processes started with start_new_session)
        if os.name != "nt":
            return
        k = ctypes.WinDLL("kernel32", use_last_error=True)
        k.CreateJobObjectW.restype = wintypes.HANDLE
        k.OpenProcess.restype = wintypes.HANDLE
        self._k = k
        handle = k.CreateJobObjectW(None, None)
        if not handle:
            return
        info = _ExtendedLimit()
        info.BasicLimitInformation.LimitFlags = _JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        if not k.SetInformationJobObject(wintypes.HANDLE(handle), _JobObjectExtendedLimitInformation, ctypes.byref(info), ctypes.sizeof(info)):
            k.CloseHandle(wintypes.HANDLE(handle))
            return
        self.handle = handle

    def add(self, pid):
        if os.name != "nt":
            with self._lock:
                if self._groups is None:
                    return False
                self._groups.append(pid)
            return True
        if not self.handle:
            return False
        proc = self._k.OpenProcess(_PROCESS_SET_QUOTA | _PROCESS_TERMINATE, False, pid)
        if not proc:
            return False
        try:
            return bool(self._k.AssignProcessToJobObject(wintypes.HANDLE(self.handle), wintypes.HANDLE(proc)))
        finally:
            self._k.CloseHandle(wintypes.HANDLE(proc))

    def kill(self):
        """Ends every process of the job and closes it (once, also when two threads ask at the same time)."""
        if os.name != "nt":
            with self._lock:
                groups, self._groups = self._groups or [], None
            for pid in groups:
                try:
                    if os.getpgid(pid) == pid:      # started in its own session: the whole group
                        os.killpg(pid, signal.SIGKILL)
                    else:
                        os.kill(pid, signal.SIGKILL)
                except OSError:      # already ended
                    pass
            return
        with self._lock:
            handle, self.handle = self.handle, None
        if not handle:
            return
        self._k.TerminateJobObject(wintypes.HANDLE(handle), 1)
        self._k.CloseHandle(wintypes.HANDLE(handle))
