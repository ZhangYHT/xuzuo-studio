"""Identify a local worker across PID reuse without signalling the process."""

import ctypes
from datetime import datetime
import os
from pathlib import Path


FILETIME_UNIX_EPOCH = 116444736000000000


def _windows_system_process(pid):
    """Read process creation times even when OpenProcess is denied."""
    # SYSTEM_PROCESS_INFORMATION has a pointer-sized PID and a 100-ns
    # creation FILETIME. Read only its fixed prefix, from the OS process list.
    from ctypes import wintypes

    class UnicodeString(ctypes.Structure):
        _fields_ = [("length", wintypes.USHORT), ("capacity", wintypes.USHORT), ("buffer", ctypes.c_void_p)]

    class ProcessInfo(ctypes.Structure):
        _fields_ = [("next_offset", wintypes.ULONG), ("threads", wintypes.ULONG),
                    ("reserved", ctypes.c_ubyte * 24), ("created", ctypes.c_longlong),
                    ("user_time", ctypes.c_longlong), ("kernel_time", ctypes.c_longlong),
                    ("image", UnicodeString), ("priority", wintypes.LONG), ("pid", ctypes.c_void_p)]

    query = ctypes.WinDLL("ntdll").NtQuerySystemInformation
    query.argtypes = [wintypes.ULONG, ctypes.c_void_p, wintypes.ULONG, ctypes.POINTER(wintypes.ULONG)]
    query.restype = wintypes.LONG
    length = 256 * 1024
    while length <= 64 * 1024 * 1024:
        buffer = ctypes.create_string_buffer(length)
        used = wintypes.ULONG()
        result = query(5, buffer, length, ctypes.byref(used))
        if (result & 0xffffffff) == 0xc0000004:  # STATUS_INFO_LENGTH_MISMATCH
            length = max(2 * length, used.value)
            continue
        if result != 0:
            break
        offset = 0
        while offset + ctypes.sizeof(ProcessInfo) <= used.value:
            entry = ProcessInfo.from_buffer(buffer, offset)
            if entry.pid == pid:
                started = (entry.created - FILETIME_UNIX_EPOCH) // 10 if entry.created > 0 else None
                return True, started
            if not entry.next_offset:
                return False, None
            offset += entry.next_offset
        break
    return None, None


def _windows_process(pid):
    from ctypes import wintypes

    api = ctypes.WinDLL("kernel32", use_last_error=True)
    api.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    api.OpenProcess.restype = wintypes.HANDLE
    api.CloseHandle.argtypes = [wintypes.HANDLE]
    api.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
    api.GetProcessTimes.argtypes = [wintypes.HANDLE] + [ctypes.POINTER(wintypes.FILETIME)] * 4
    handle = api.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
    if not handle:
        # ERROR_INVALID_PARAMETER is the documented result for a missing PID.
        if ctypes.get_last_error() == 87:
            return False, None
        return _windows_system_process(pid)
    try:
        code = wintypes.DWORD()
        if not api.GetExitCodeProcess(handle, ctypes.byref(code)):
            return _windows_system_process(pid)
        if code.value != 259:
            return False, None
        times = [wintypes.FILETIME() for _ in range(4)]
        if not api.GetProcessTimes(handle, *(ctypes.byref(t) for t in times)):
            return _windows_system_process(pid)
        ticks = times[0].dwHighDateTime << 32 | times[0].dwLowDateTime
        return True, (ticks - FILETIME_UNIX_EPOCH) // 10
    finally:
        api.CloseHandle(handle)


def _process(pid):
    if type(pid) is not int or not 0 < pid < 2**32:
        return False, None
    if os.name == "nt":
        return _windows_process(pid)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False, None
    except (OverflowError, PermissionError):
        return None, None
    # Linux exposes start ticks since boot in field 22 after the parenthesized
    # command. Other POSIX hosts can still use process existence.
    try:
        fields = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()
        if fields[0] == "Z":
            return False, None
        boot = next(line.split()[1] for line in Path("/proc/stat").read_text().splitlines() if line.startswith("btime "))
        return True, int(boot) * 1_000_000 + int(fields[19]) * 1_000_000 // os.sysconf("SC_CLK_TCK")
    except (OSError, ValueError, IndexError, StopIteration):
        return True, None


def process_alive(pid):
    """Return None for an inaccessible process, distinct from a confirmed exit."""
    return _process(pid)[0]


def process_started_us(pid):
    return _process(pid)[1]


def owns_process(pid, started_us, observed_at, *, alive=process_alive):
    """A missed heartbeat alone cannot release an owner still using a browser."""
    exists, current_start = _process(pid)
    if alive is not process_alive:  # Allow the host's injected liveness probe.
        exists = alive(pid)
    if exists is False:
        return False
    if current_start is None:
        # A restricted process may still own the page. Keep its fence until
        # the OS confirms exit or supplies a different creation time.
        return True
    if started_us is not None:
        return started_us == current_start
    # Pre-migration claims lack a birth stamp. A process born after the last
    # known ownership observation could never have written that observation.
    try:
        observed = datetime.fromisoformat(observed_at)
        if observed.tzinfo:
            return current_start <= (observed.timestamp() + 1) * 1_000_000
    except (TypeError, ValueError, OverflowError):
        pass
    return True
