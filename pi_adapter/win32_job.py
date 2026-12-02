"""Race-free Windows Job Object containment for Pi runs.

The Unity worker creates one named job per Pi attempt and keeps the only
long-lived handle. A trusted launcher helper opens that job by name, starts Pi
suspended, assigns it to the job before Pi can execute any code, and then
resumes it. The job does not allow breakaway, and it is configured with
``JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE`` so the whole tree dies if the worker's
handle is ever lost.

``PiJob.active_processes`` reads the OS accounting data (never a name scan or
process ancestry), so a caller can prove the exact attempt's tree is stopped
after ``TerminateJobObject``.
"""

from __future__ import annotations

import ctypes
import subprocess
from ctypes import wintypes

if ctypes.windll is None:  # pragma: no cover - only imported on Windows
    raise ImportError("win32_job requires Windows")

kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

HANDLE = wintypes.HANDLE
DWORD = wintypes.DWORD
BOOL = wintypes.BOOL

JOB_OBJECT_BASIC_ACCOUNTING_INFORMATION_CLASS = 1
JOB_OBJECT_BASIC_LIMIT_INFORMATION_CLASS = 2
JOB_OBJECT_EXTENDED_LIMIT_INFORMATION_CLASS = 9

JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x00002000
JOB_OBJECT_LIMIT_BREAKAWAY_OK = 0x00000800
JOB_OBJECT_LIMIT_SILENT_BREAKAWAY_OK = 0x00001000
JOB_OBJECT_ALL_ACCESS = 0x1F001F

CREATE_SUSPENDED = 0x00000004
CREATE_NO_WINDOW = 0x08000000
STARTF_USESTDHANDLES = 0x00000100
STD_INPUT_HANDLE = -10
STD_OUTPUT_HANDLE = -11
STD_ERROR_HANDLE = -12
INFINITE = 0xFFFFFFFF
WAIT_OBJECT_0 = 0x00000000
WAIT_FAILED = 0xFFFFFFFF
ERROR_FILE_NOT_FOUND = 2


class JOBOBJECT_BASIC_ACCOUNTING_INFORMATION(ctypes.Structure):
    _fields_ = [
        ("TotalUserTime", ctypes.c_longlong),
        ("TotalKernelTime", ctypes.c_longlong),
        ("ThisPeriodTotalUserTime", ctypes.c_longlong),
        ("ThisPeriodTotalKernelTime", ctypes.c_longlong),
        ("TotalPageFaultCount", DWORD),
        ("TotalProcesses", DWORD),
        ("ActiveProcesses", DWORD),
        ("TotalTerminatedProcesses", DWORD),
    ]


class JOBOBJECT_BASIC_LIMIT_INFORMATION(ctypes.Structure):
    _fields_ = [
        ("PerProcessUserTimeLimit", ctypes.c_longlong),
        ("PerJobUserTimeLimit", ctypes.c_longlong),
        ("LimitFlags", DWORD),
        ("MinimumWorkingSetSize", ctypes.c_size_t),
        ("MaximumWorkingSetSize", ctypes.c_size_t),
        ("ActiveProcessLimit", DWORD),
        ("Affinity", ctypes.c_size_t),
        ("PriorityClass", DWORD),
        ("SchedulingClass", DWORD),
    ]


class IO_COUNTERS(ctypes.Structure):
    _fields_ = [
        ("ReadOperationCount", ctypes.c_ulonglong),
        ("WriteOperationCount", ctypes.c_ulonglong),
        ("OtherOperationCount", ctypes.c_ulonglong),
        ("ReadTransferCount", ctypes.c_ulonglong),
        ("WriteTransferCount", ctypes.c_ulonglong),
        ("OtherTransferCount", ctypes.c_ulonglong),
    ]


class JOBOBJECT_EXTENDED_LIMIT_INFORMATION(ctypes.Structure):
    _fields_ = [
        ("BasicLimitInformation", JOBOBJECT_BASIC_LIMIT_INFORMATION),
        ("IoInfo", IO_COUNTERS),
        ("ProcessMemoryLimit", ctypes.c_size_t),
        ("JobMemoryLimit", ctypes.c_size_t),
        ("PeakProcessMemoryUsed", ctypes.c_size_t),
        ("PeakJobMemoryUsed", ctypes.c_size_t),
    ]


class STARTUPINFOW(ctypes.Structure):
    _fields_ = [
        ("cb", DWORD),
        ("lpReserved", ctypes.c_wchar_p),
        ("lpDesktop", ctypes.c_wchar_p),
        ("lpTitle", ctypes.c_wchar_p),
        ("dwX", DWORD),
        ("dwY", DWORD),
        ("dwXSize", DWORD),
        ("dwYSize", DWORD),
        ("dwXCountChars", DWORD),
        ("dwYCountChars", DWORD),
        ("dwFillAttribute", DWORD),
        ("dwFlags", DWORD),
        ("wShowWindow", wintypes.WORD),
        ("cbReserved2", wintypes.WORD),
        ("lpReserved2", ctypes.c_void_p),
        ("hStdInput", HANDLE),
        ("hStdOutput", HANDLE),
        ("hStdError", HANDLE),
    ]


class PROCESS_INFORMATION(ctypes.Structure):
    _fields_ = [
        ("hProcess", HANDLE),
        ("hThread", HANDLE),
        ("dwProcessId", DWORD),
        ("dwThreadId", DWORD),
    ]


kernel32.CreateJobObjectW.argtypes = [ctypes.c_void_p, ctypes.c_wchar_p]
kernel32.CreateJobObjectW.restype = HANDLE

kernel32.OpenJobObjectW.argtypes = [DWORD, BOOL, ctypes.c_wchar_p]
kernel32.OpenJobObjectW.restype = HANDLE

kernel32.SetInformationJobObject.argtypes = [HANDLE, ctypes.c_int, ctypes.c_void_p, DWORD]
kernel32.SetInformationJobObject.restype = BOOL

kernel32.QueryInformationJobObject.argtypes = [HANDLE, ctypes.c_int, ctypes.c_void_p, DWORD, ctypes.POINTER(DWORD)]
kernel32.QueryInformationJobObject.restype = BOOL

kernel32.AssignProcessToJobObject.argtypes = [HANDLE, HANDLE]
kernel32.AssignProcessToJobObject.restype = BOOL

kernel32.TerminateJobObject.argtypes = [HANDLE, wintypes.UINT]
kernel32.TerminateJobObject.restype = BOOL

kernel32.CloseHandle.argtypes = [HANDLE]
kernel32.CloseHandle.restype = BOOL

kernel32.GetStdHandle.argtypes = [DWORD]
kernel32.GetStdHandle.restype = HANDLE

kernel32.CreateProcessW.argtypes = [
    ctypes.c_wchar_p,  # lpApplicationName
    ctypes.c_wchar_p,  # lpCommandLine
    ctypes.c_void_p,  # lpProcessAttributes
    ctypes.c_void_p,  # lpThreadAttributes
    BOOL,  # bInheritHandles
    DWORD,  # dwCreationFlags
    ctypes.c_void_p,  # lpEnvironment
    ctypes.c_wchar_p,  # lpCurrentDirectory
    ctypes.POINTER(STARTUPINFOW),
    ctypes.POINTER(PROCESS_INFORMATION),
]
kernel32.CreateProcessW.restype = BOOL

kernel32.ResumeThread.argtypes = [HANDLE]
kernel32.ResumeThread.restype = DWORD

kernel32.WaitForSingleObject.argtypes = [HANDLE, DWORD]
kernel32.WaitForSingleObject.restype = DWORD

kernel32.GetExitCodeProcess.argtypes = [HANDLE, ctypes.POINTER(DWORD)]
kernel32.GetExitCodeProcess.restype = BOOL

kernel32.TerminateProcess.argtypes = [HANDLE, wintypes.UINT]
kernel32.TerminateProcess.restype = BOOL


class PiJob:
    """A named Windows Job Object handle used to contain one Pi attempt."""

    def __init__(self, handle: int, name: str) -> None:
        self._handle = handle
        self.name = name

    @property
    def handle(self) -> int:
        if not self._handle:
            raise RuntimeError("Pi Job Object handle is closed")
        return self._handle

    def close(self) -> None:
        if self._handle:
            kernel32.CloseHandle(self._handle)
            self._handle = 0

    def terminate(self) -> None:
        if not kernel32.TerminateJobObject(self.handle, 1):
            raise ctypes.WinError(ctypes.get_last_error())

    def active_processes(self) -> int:
        info = JOBOBJECT_BASIC_ACCOUNTING_INFORMATION()
        returned = DWORD()
        if not kernel32.QueryInformationJobObject(
            self.handle,
            JOB_OBJECT_BASIC_ACCOUNTING_INFORMATION_CLASS,
            ctypes.byref(info),
            ctypes.sizeof(info),
            ctypes.byref(returned),
        ):
            raise ctypes.WinError(ctypes.get_last_error())
        return int(info.ActiveProcesses)

    def limit_flags(self) -> int:
        info = JOBOBJECT_EXTENDED_LIMIT_INFORMATION()
        returned = DWORD()
        if not kernel32.QueryInformationJobObject(
            self.handle,
            JOB_OBJECT_EXTENDED_LIMIT_INFORMATION_CLASS,
            ctypes.byref(info),
            ctypes.sizeof(info),
            ctypes.byref(returned),
        ):
            raise ctypes.WinError(ctypes.get_last_error())
        return int(info.BasicLimitInformation.LimitFlags)

    @classmethod
    def create(cls, name: str) -> "PiJob":
        handle = kernel32.CreateJobObjectW(None, name)
        if not handle:
            raise ctypes.WinError(ctypes.get_last_error())
        job = cls(handle, name)
        limits = JOBOBJECT_EXTENDED_LIMIT_INFORMATION()
        limits.BasicLimitInformation.LimitFlags = JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        if not kernel32.SetInformationJobObject(
            handle,
            JOB_OBJECT_EXTENDED_LIMIT_INFORMATION_CLASS,
            ctypes.byref(limits),
            ctypes.sizeof(limits),
        ):
            job.close()
            raise ctypes.WinError(ctypes.get_last_error())
        return job

    @classmethod
    def open(cls, name: str, access: int = JOB_OBJECT_ALL_ACCESS) -> "PiJob":
        handle = kernel32.OpenJobObjectW(access, False, name)
        if not handle:
            raise ctypes.WinError(ctypes.get_last_error())
        return cls(handle, name)

    def __enter__(self) -> "PiJob":
        return self

    def __exit__(self, *exc) -> None:
        self.close()


def create_process_in_job(command: list[str], *, job: PiJob, cwd: str | None = None) -> tuple[int, int]:
    """Create ``command`` suspended, assign it to ``job``, then resume it.

    The child is assigned before its main thread runs, so it cannot spawn an
    escapee between process creation and containment. Returns the raw process
    and thread handles; the caller owns both and must close them.
    """
    command_line = subprocess.list2cmdline(command)
    startup = STARTUPINFOW()
    startup.cb = ctypes.sizeof(startup)
    startup.dwFlags = STARTF_USESTDHANDLES
    startup.hStdInput = kernel32.GetStdHandle(STD_INPUT_HANDLE)
    startup.hStdOutput = kernel32.GetStdHandle(STD_OUTPUT_HANDLE)
    startup.hStdError = kernel32.GetStdHandle(STD_ERROR_HANDLE)
    process_info = PROCESS_INFORMATION()

    if not kernel32.CreateProcessW(
        None,
        ctypes.create_unicode_buffer(command_line),
        None,
        None,
        True,
        CREATE_SUSPENDED | CREATE_NO_WINDOW,
        None,
        cwd,
        ctypes.byref(startup),
        ctypes.byref(process_info),
    ):
        raise ctypes.WinError(ctypes.get_last_error())

    process_handle = process_info.hProcess
    thread_handle = process_info.hThread
    try:
        if not kernel32.AssignProcessToJobObject(job.handle, process_handle):
            raise ctypes.WinError(ctypes.get_last_error())
        if kernel32.ResumeThread(thread_handle) == WAIT_FAILED:
            raise ctypes.WinError(ctypes.get_last_error())
    except BaseException:
        kernel32.TerminateProcess(process_handle, 1)
        kernel32.CloseHandle(thread_handle)
        kernel32.CloseHandle(process_handle)
        raise
    return process_handle, thread_handle


def wait_for_process(process_handle: int) -> int:
    if kernel32.WaitForSingleObject(process_handle, INFINITE) == WAIT_FAILED:
        raise ctypes.WinError(ctypes.get_last_error())
    code = DWORD()
    if not kernel32.GetExitCodeProcess(process_handle, ctypes.byref(code)):
        raise ctypes.WinError(ctypes.get_last_error())
    return int(code.value)


def close_handle(handle: int) -> None:
    if handle:
        kernel32.CloseHandle(handle)
