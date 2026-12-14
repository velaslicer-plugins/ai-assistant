"""Windows job objects: the agent and everything it starts (codex app-server, its commands) live in a job that is killed
when the plugin stops it or when the app ends (the handle closes with the process: JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE)."""

import ctypes
import os
import threading
from ctypes import wintypes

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
        with self._lock:
            handle, self.handle = self.handle, None
        if not handle:
            return
        self._k.TerminateJobObject(wintypes.HANDLE(handle), 1)
        self._k.CloseHandle(wintypes.HANDLE(handle))
