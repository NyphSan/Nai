"""Small Windows process launcher that requires an explicit job breakaway."""
from __future__ import annotations

import ctypes
from ctypes import wintypes
import json
import os
import subprocess
from typing import Sequence


CREATE_BREAKAWAY_FROM_JOB = 0x01000000
CREATE_SUSPENDED = 0x00000004
CREATE_NO_WINDOW = 0x08000000
CREATE_UNICODE_ENVIRONMENT = 0x00000400
STARTF_USESHOWWINDOW = 0x00000001
SW_HIDE = 0
JOB_OBJECT_EXTENDED_LIMIT_INFORMATION = 9
JOB_OBJECT_LIMIT_BREAKAWAY_OK = 0x00000800
JOB_OBJECT_LIMIT_SILENT_BREAKAWAY_OK = 0x00001000
JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x00002000


class _BasicLimitInformation(ctypes.Structure):
    _fields_ = [
        ("PerProcessUserTimeLimit", ctypes.c_longlong),
        ("PerJobUserTimeLimit", ctypes.c_longlong),
        ("LimitFlags", wintypes.DWORD),
        ("MinimumWorkingSetSize", ctypes.c_size_t),
        ("MaximumWorkingSetSize", ctypes.c_size_t),
        ("ActiveProcessLimit", wintypes.DWORD),
        ("Affinity", ctypes.c_size_t),
        ("PriorityClass", wintypes.DWORD),
        ("SchedulingClass", wintypes.DWORD),
    ]


class _IoCounters(ctypes.Structure):
    _fields_ = [(name, ctypes.c_ulonglong) for name in (
        "ReadOperationCount", "WriteOperationCount", "OtherOperationCount",
        "ReadTransferCount", "WriteTransferCount", "OtherTransferCount")]


class _ExtendedLimitInformation(ctypes.Structure):
    _fields_ = [
        ("BasicLimitInformation", _BasicLimitInformation),
        ("IoInfo", _IoCounters),
        ("ProcessMemoryLimit", ctypes.c_size_t),
        ("JobMemoryLimit", ctypes.c_size_t),
        ("PeakProcessMemoryUsed", ctypes.c_size_t),
        ("PeakJobMemoryUsed", ctypes.c_size_t),
    ]


class _StartupInfo(ctypes.Structure):
    _fields_ = [
        ("cb", wintypes.DWORD), ("lpReserved", wintypes.LPWSTR),
        ("lpDesktop", wintypes.LPWSTR), ("lpTitle", wintypes.LPWSTR),
        ("dwX", wintypes.DWORD), ("dwY", wintypes.DWORD),
        ("dwXSize", wintypes.DWORD), ("dwYSize", wintypes.DWORD),
        ("dwXCountChars", wintypes.DWORD), ("dwYCountChars", wintypes.DWORD),
        ("dwFillAttribute", wintypes.DWORD), ("dwFlags", wintypes.DWORD),
        ("wShowWindow", wintypes.WORD), ("cbReserved2", wintypes.WORD),
        ("lpReserved2", ctypes.POINTER(ctypes.c_byte)),
        ("hStdInput", wintypes.HANDLE), ("hStdOutput", wintypes.HANDLE),
        ("hStdError", wintypes.HANDLE),
    ]


class _ProcessInformation(ctypes.Structure):
    _fields_ = [("hProcess", wintypes.HANDLE), ("hThread", wintypes.HANDLE),
                ("dwProcessId", wintypes.DWORD), ("dwThreadId", wintypes.DWORD)]


class BreakawayNotVerified(RuntimeError):
    """The process was created but Windows still reports it inside a job."""


def _kernel32():
    if os.name != "nt":
        raise OSError("windows_only")
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.GetCurrentProcess.restype = wintypes.HANDLE
    kernel.GetCurrentProcess.argtypes = []
    kernel.GetCurrentProcessId.restype = wintypes.DWORD
    kernel.GetCurrentProcessId.argtypes = []
    kernel.IsProcessInJob.argtypes = [wintypes.HANDLE, wintypes.HANDLE, ctypes.POINTER(wintypes.BOOL)]
    kernel.IsProcessInJob.restype = wintypes.BOOL
    kernel.QueryInformationJobObject.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p,
                                                  wintypes.DWORD, ctypes.POINTER(wintypes.DWORD)]
    kernel.QueryInformationJobObject.restype = wintypes.BOOL
    kernel.CreateProcessW.argtypes = [wintypes.LPCWSTR, wintypes.LPWSTR, ctypes.c_void_p,
                                      ctypes.c_void_p, wintypes.BOOL, wintypes.DWORD,
                                      ctypes.c_void_p, wintypes.LPCWSTR,
                                      ctypes.POINTER(_StartupInfo), ctypes.POINTER(_ProcessInformation)]
    kernel.CreateProcessW.restype = wintypes.BOOL
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel.CloseHandle.restype = wintypes.BOOL
    kernel.TerminateProcess.argtypes = [wintypes.HANDLE, wintypes.UINT]
    kernel.TerminateProcess.restype = wintypes.BOOL
    kernel.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    kernel.WaitForSingleObject.restype = wintypes.DWORD
    kernel.ResumeThread.argtypes = [wintypes.HANDLE]
    kernel.ResumeThread.restype = wintypes.DWORD
    return kernel


def probe_current_job() -> dict:
    """Return membership and current-job extended limit flags for this process."""
    kernel = _kernel32()
    process = kernel.GetCurrentProcess()
    in_job = wintypes.BOOL()
    if not kernel.IsProcessInJob(process, None, ctypes.byref(in_job)):
        raise ctypes.WinError(ctypes.get_last_error())
    if not in_job.value:
        return {"pid": int(kernel.GetCurrentProcessId()), "is_process_in_job": False,
                "job_query_status": "not_in_job", "query_bytes": 0, "limit_flags": None,
                "breakaway_ok": None, "silent_breakaway_ok": None, "kill_on_job_close": None}
    info = _ExtendedLimitInformation()
    returned = wintypes.DWORD()
    if not kernel.QueryInformationJobObject(None, JOB_OBJECT_EXTENDED_LIMIT_INFORMATION,
                                             ctypes.byref(info), ctypes.sizeof(info),
                                             ctypes.byref(returned)):
        raise ctypes.WinError(ctypes.get_last_error())
    flags = int(info.BasicLimitInformation.LimitFlags)
    return {
        "pid": int(kernel.GetCurrentProcessId()),
        "is_process_in_job": bool(in_job.value),
        "job_query_status": "queried",
        "query_bytes": int(returned.value),
        "limit_flags": flags,
        "breakaway_ok": bool(flags & JOB_OBJECT_LIMIT_BREAKAWAY_OK),
        "silent_breakaway_ok": bool(flags & JOB_OBJECT_LIMIT_SILENT_BREAKAWAY_OK),
        "kill_on_job_close": bool(flags & JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE),
    }


def probe_process_job(pid: int) -> dict:
    """Inspect one existing process without changing its state."""
    if not isinstance(pid, int) or pid < 1:
        raise ValueError("pid_invalid")
    kernel = _kernel32()
    kernel.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel.OpenProcess.restype = wintypes.HANDLE
    kernel.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
    kernel.GetExitCodeProcess.restype = wintypes.BOOL
    process = kernel.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
    if not process:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        in_job = wintypes.BOOL()
        if not kernel.IsProcessInJob(process, None, ctypes.byref(in_job)):
            raise ctypes.WinError(ctypes.get_last_error())
        exit_code = wintypes.DWORD()
        if not kernel.GetExitCodeProcess(process, ctypes.byref(exit_code)):
            raise ctypes.WinError(ctypes.get_last_error())
        return {"pid": pid, "is_process_in_job": bool(in_job.value),
                "alive": exit_code.value == 259, "exit_code": int(exit_code.value)}
    finally:
        kernel.CloseHandle(process)


def launch_breakaway(executable: str, arguments: Sequence[str], *, cwd: str | None = None) -> int:
    """Start a hidden child outside the caller's job; fail without an in-job fallback."""
    if not isinstance(executable, str) or not executable.strip():
        raise ValueError("executable_required")
    if not isinstance(arguments, (list, tuple)) or any(not isinstance(arg, str) for arg in arguments):
        raise ValueError("arguments_invalid")
    executable = os.path.abspath(executable)
    if cwd is not None:
        cwd = os.path.abspath(cwd)
    command = ctypes.create_unicode_buffer(subprocess.list2cmdline([executable, *arguments]))
    startup = _StartupInfo()
    startup.cb = ctypes.sizeof(startup)
    startup.dwFlags = STARTF_USESHOWWINDOW
    startup.wShowWindow = SW_HIDE
    process_info = _ProcessInformation()
    kernel = _kernel32()
    flags = CREATE_BREAKAWAY_FROM_JOB | CREATE_SUSPENDED | CREATE_NO_WINDOW | CREATE_UNICODE_ENVIRONMENT
    if not kernel.CreateProcessW(executable, command, None, None, False, flags, None, cwd,
                                 ctypes.byref(startup), ctypes.byref(process_info)):
        # This is intentionally terminal: never retry without CREATE_BREAKAWAY_FROM_JOB.
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        in_job = wintypes.BOOL()
        if not kernel.IsProcessInJob(process_info.hProcess, None, ctypes.byref(in_job)):
            error = ctypes.get_last_error()
            kernel.TerminateProcess(process_info.hProcess, 1)
            kernel.WaitForSingleObject(process_info.hProcess, 5000)
            raise ctypes.WinError(error)
        if in_job.value:
            kernel.TerminateProcess(process_info.hProcess, 1)
            kernel.WaitForSingleObject(process_info.hProcess, 5000)
            raise BreakawayNotVerified("breakaway_child_still_in_job")
        if kernel.ResumeThread(process_info.hThread) == 0xFFFFFFFF:
            error = ctypes.get_last_error()
            kernel.TerminateProcess(process_info.hProcess, 1)
            kernel.WaitForSingleObject(process_info.hProcess, 5000)
            raise ctypes.WinError(error)
        return int(process_info.dwProcessId)
    finally:
        kernel.CloseHandle(process_info.hThread)
        kernel.CloseHandle(process_info.hProcess)


if __name__ == "__main__":
    print(json.dumps(probe_current_job(), separators=(",", ":")))
