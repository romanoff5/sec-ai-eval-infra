"""What workstation mode needs from the operating system: memory, processes and listening ports.

Windows and Linux only, standard library only. Everything else in llm_local.py is portable.
"""
import ctypes
import os
import signal
import socket
import struct
import subprocess
import sys
import time
from pathlib import Path

WINDOWS = sys.platform == "win32"
SUPPORTED = WINDOWS or sys.platform.startswith("linux")
STATE = {"R", "S", "D", "T", "t", "I"}  # Linux process states that still count as running.


def _windows_memory():
    class Status(ctypes.Structure):
        _fields_ = [("length", ctypes.c_uint32), ("load", ctypes.c_uint32)] + [
            (name, ctypes.c_uint64) for name in ("total", "free", "page_total", "page_free", "v_total", "v_free", "v_extended")]
    status = Status(length=ctypes.sizeof(Status))
    if not ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(status)):
        raise OSError("Cannot read the memory status")
    return status.total, status.free


def _linux_memory():
    fields = dict(line.split(":", 1) for line in Path("/proc/meminfo").read_text().splitlines())
    return tuple(int(fields[name].split()[0]) * 1024 for name in ("MemTotal", "MemAvailable"))


def memory_mib():
    """(installed, free) RAM in MiB."""
    total, free = _windows_memory() if WINDOWS else _linux_memory()
    return total // 1024 ** 2, free // 1024 ** 2


def _windows_process(pid):
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.OpenProcess.restype = ctypes.c_void_p
    handle = kernel.OpenProcess(0x101000, False, pid)  # SYNCHRONIZE | PROCESS_QUERY_LIMITED_INFORMATION
    if not handle:
        return None
    handle = ctypes.c_void_p(handle)
    try:
        times = [ctypes.c_uint64() for _ in range(4)]
        name, size = ctypes.create_unicode_buffer(32768), ctypes.c_uint32(32768)
        # Not the exit code: that is set before the process has released its files and ports.
        if not (kernel.WaitForSingleObject(handle, 0) == 258  # WAIT_TIMEOUT: still running
                and kernel.GetProcessTimes(handle, *map(ctypes.byref, times))
                and kernel.QueryFullProcessImageNameW(handle, 0, name, ctypes.byref(size))):
            return None
    finally:
        kernel.CloseHandle(handle)
    # 100 ns ticks since 1601, written like .NET's round-trip format so runtime-identity.ps1 can compare it.
    seconds, ticks = divmod(times[0].value, 10 ** 7)
    started = time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(seconds - 11644473600)) + f".{ticks:07d}Z"
    return Path(name.value).stem.lower(), started


def _linux_process(pid):
    try:
        text = Path(f"/proc/{pid}/stat").read_text()
        boot = Path("/proc/sys/kernel/random/boot_id").read_text().strip()
    except OSError:
        return None
    # The name is in parentheses and may contain spaces; the fixed fields follow the last one.
    name, fields = text[text.index("(") + 1:text.rindex(")")], text[text.rindex(")") + 2:].split()
    return (name, f"{boot}:{fields[19]}") if fields[0] in STATE else None


def process(pid):
    """(name, start marker) of a running process, or None. The marker tells a reused pid apart."""
    return _windows_process(pid) if WINDOWS else _linux_process(pid)


def _windows_resident(pid):
    class Counters(ctypes.Structure):
        _fields_ = [("size", ctypes.c_uint32), ("faults", ctypes.c_uint32)] + [
            (name, ctypes.c_size_t) for name in ("peak", "resident", "a", "b", "c", "d", "pagefile", "peak_pagefile")]
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.OpenProcess.restype = ctypes.c_void_p
    handle = kernel.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
    if not handle:
        return None
    handle, counters = ctypes.c_void_p(handle), Counters(size=ctypes.sizeof(Counters))
    try:
        return counters.resident if kernel.K32GetProcessMemoryInfo(handle, ctypes.byref(counters), counters.size) else None
    finally:
        kernel.CloseHandle(handle)


def _linux_resident(pid):
    try:
        return int(Path(f"/proc/{pid}/statm").read_text().split()[1]) * os.sysconf("SC_PAGE_SIZE")
    except OSError:
        return None


def resident_mib(pid):
    """RAM a process uses now, in MiB, or None. Includes the model file as far as it is mapped into memory."""
    value = _windows_resident(pid) if WINDOWS else _linux_resident(pid)
    return None if value is None else value // 1024 ** 2


def _windows_listeners(port):
    api = ctypes.windll.iphlpapi.GetExtendedTcpTable
    found = []
    # Family, row size, and the offsets of the address, port and owner fields in a row.
    for family, row, address, port_at, owner in ((socket.AF_INET, 24, 4, 8, 20), (socket.AF_INET6, 56, 0, 20, 52)):
        size = ctypes.c_uint32(0)
        for _ in range(5):  # The table can grow between the size query and the read.
            data = ctypes.create_string_buffer(max(size.value, 4))
            status = api(data, ctypes.byref(size), False, int(family), 3, 0)  # TCP_TABLE_OWNER_PID_LISTENER
            if status != 122:  # ERROR_INSUFFICIENT_BUFFER
                break
        if status:
            raise OSError(f"Cannot list listening ports (error {status})")
        for n in range(struct.unpack_from("<I", data)[0]):
            at = 4 + n * row
            if struct.unpack_from(">H", data, at + port_at)[0] == port:
                length = 4 if family == socket.AF_INET else 16
                found.append((socket.inet_ntop(family, data.raw[at + address:at + address + length]),
                              struct.unpack_from("<I", data, at + owner)[0]))
    return found


def _linux_listeners(port, pid):
    own = set()
    try:
        for entry in os.scandir(f"/proc/{pid}/fd"):
            try:
                own.add(os.readlink(entry.path))
            except OSError:
                pass  # Closed meanwhile.
    except OSError:
        pass  # Not our process, so nothing on this port counts as ours.
    found = []
    for table, family in (("tcp", socket.AF_INET), ("tcp6", socket.AF_INET6)):
        path = Path("/proc/net") / table
        for line in path.read_text().splitlines()[1:] if path.exists() else []:
            fields = line.split()
            address, number = fields[1].split(":")
            if fields[3] == "0A" and int(number, 16) == port:
                # Each 32-bit group is in host byte order.
                raw = b"".join(struct.pack("=I", int(address[i:i + 8], 16)) for i in range(0, len(address), 8))
                found.append((socket.inet_ntop(family, raw), pid if f"socket:[{fields[9]}]" in own else None))
    return found


def listeners(port, pid):
    """[(address, owner)] for a listening TCP port. On Linux the owner is `pid` or None (someone else)."""
    return _windows_listeners(port) if WINDOWS else _linux_listeners(port, pid)


def port_free(port):
    with socket.socket() as s:
        if not WINDOWS:  # On Windows this option would allow sharing a port that is in use.
            s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            s.bind(("127.0.0.1", port))
        except OSError:
            return False
    return True


def lock(path):
    """Hold an exclusive lock until the returned file is closed or this process ends; None if it is taken."""
    file = open(path, "a+b")
    try:
        if WINDOWS:
            import msvcrt
            file.seek(0)
            msvcrt.locking(file.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(file, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        file.close()
        return None
    return file


def start_detached(command, env=None):
    """Start a program that outlives this one and holds none of its pipes or console."""
    options = ({"creationflags": subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP}
               if WINDOWS else {"start_new_session": True})
    p = subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                         close_fds=True, env=env, **options)
    p.returncode = 0  # Deliberately not waited for; avoids a ResourceWarning.
    return p.pid


# Windows delivers Ctrl+Break only within one console, and the server has its own hidden one.
# A short-lived helper joins that console, so this process and its console are not affected.
CTRL_BREAK = """import ctypes, sys
k, pid = ctypes.windll.kernel32, int(sys.argv[1])
k.FreeConsole()
sys.exit(0 if k.AttachConsole(pid) and k.GenerateConsoleCtrlEvent(1, pid) else 1)"""


def ask_to_exit(pid):
    """Request a normal exit, so that the server can save its prompt cache. On Windows os.kill would end it at once."""
    if not WINDOWS:
        os.kill(pid, signal.SIGTERM)
        return True
    try:
        return subprocess.run([sys.executable, "-c", CTRL_BREAK, str(pid)], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                              stderr=subprocess.DEVNULL, creationflags=subprocess.CREATE_NO_WINDOW, timeout=15).returncode == 0
    except subprocess.TimeoutExpired:
        return False


def stop(pid, started, timeout=60):
    """End the process: ask first, then force it. The caller has already checked that it is the right one."""
    def gone(seconds):
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            current = process(pid)
            if current is None or current[1] != started:
                return True
            time.sleep(0.2)
        return False
    if ask_to_exit(pid) and gone(timeout):
        return True
    current = process(pid)
    if current is not None and current[1] == started:
        os.kill(pid, signal.SIGTERM)  # Windows: ends it at once. Linux: llama-server exits on the second signal.
    return gone(10)
