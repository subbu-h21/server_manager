"""Which program listens on which port, and which project folder it comes from (Windows only, no extra packages).

A server's start.bat usually starts it in a new console (`start "Backend" cmd /k "cd backend && ... python main.py"`)
and exits, so its process ID is lost. What's left is the program listening on the port, and its parent processes: a
venv's python.exe inside the project, node running a script from the project's node_modules, or a cmd whose command
line names the project folder. If one of those lies in a server's folder (the folder holding its start.bat), the
program listening is that server's.
"""
import ctypes
import ctypes.wintypes as wt
import json
import os
import re
import socket
import subprocess
import time
from dataclasses import dataclass, field
from pathlib import Path

TH32CS_SNAPPROCESS = 0x2
PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
PROCESS_VM_READ = 0x0010
SYNCHRONIZE = 0x100000
PROCESS_TERMINATE = 0x0001
WAIT_MOST = 64  # handles one wait can take
PROCESS_BASIC_INFORMATION_CLASS = 0  # NtQueryInformationProcess classes
PROCESS_COMMAND_LINE_INFORMATION = 60  # (Windows 8.1+)
PEB_PROCESS_PARAMETERS, PARAMETERS_CURRENT_DIRECTORY = 0x20, 0x38  # offsets in a 64-bit process (as psutil reads them)
PARAMETERS_ENVIRONMENT, PARAMETERS_ENVIRONMENT_SIZE = 0x80, 0x3F0
STATUS_INFO_LENGTH_MISMATCH = 0xC0000004
TCP_TABLE_OWNER_PID_LISTENER = 3
AF_INET, AF_INET6 = 2, 23
ERROR_INSUFFICIENT_BUFFER = 122
STILL_ACTIVE = 259
ANCESTORS = 10  # how far up the parent processes to look


class PROCESSENTRY32W(ctypes.Structure):
    _fields_ = [("dwSize", wt.DWORD), ("cntUsage", wt.DWORD), ("th32ProcessID", wt.DWORD),
                ("th32DefaultHeapID", ctypes.c_size_t), ("th32ModuleID", wt.DWORD), ("cntThreads", wt.DWORD),
                ("th32ParentProcessID", wt.DWORD), ("pcPriClassBase", ctypes.c_long), ("dwFlags", wt.DWORD),
                ("szExeFile", wt.WCHAR * 260)]


class UNICODE_STRING(ctypes.Structure):
    _fields_ = [("Length", ctypes.c_ushort), ("MaximumLength", ctypes.c_ushort), ("Buffer", ctypes.c_void_p)]


class PROCESS_BASIC_INFORMATION(ctypes.Structure):
    _fields_ = [("ExitStatus", ctypes.c_void_p), ("PebBaseAddress", ctypes.c_void_p),
                ("Reserved", ctypes.c_void_p * 2), ("UniqueProcessId", ctypes.c_void_p),
                ("InheritedFromUniqueProcessId", ctypes.c_void_p)]


class IP_ADDR_STRING(ctypes.Structure):
    _fields_ = [("Next", ctypes.c_void_p), ("IpAddress", ctypes.c_char * 16), ("IpMask", ctypes.c_char * 16),
                ("Context", wt.DWORD)]


class IP_ADAPTER_INFO(ctypes.Structure):  # up to what's needed here
    _fields_ = [("Next", ctypes.c_void_p), ("ComboIndex", wt.DWORD), ("AdapterName", ctypes.c_char * 260),
                ("Description", ctypes.c_char * 132), ("AddressLength", wt.UINT), ("Address", ctypes.c_ubyte * 8),
                ("Index", wt.DWORD), ("Type", wt.UINT), ("DhcpEnabled", wt.UINT), ("CurrentIpAddress", ctypes.c_void_p),
                ("IpAddressList", IP_ADDR_STRING), ("GatewayList", IP_ADDR_STRING)]


class MIB_TCPROW_OWNER_PID(ctypes.Structure):
    _fields_ = [("dwState", wt.DWORD), ("dwLocalAddr", wt.DWORD), ("dwLocalPort", wt.DWORD),
                ("dwRemoteAddr", wt.DWORD), ("dwRemotePort", wt.DWORD), ("dwOwningPid", wt.DWORD)]


class MIB_TCP6ROW_OWNER_PID(ctypes.Structure):
    _fields_ = [("ucLocalAddr", ctypes.c_ubyte * 16), ("dwLocalScopeId", wt.DWORD), ("dwLocalPort", wt.DWORD),
                ("ucRemoteAddr", ctypes.c_ubyte * 16), ("dwRemoteScopeId", wt.DWORD), ("dwRemotePort", wt.DWORD),
                ("dwState", wt.DWORD), ("dwOwningPid", wt.DWORD)]


kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
kernel32.CreateToolhelp32Snapshot.argtypes = [wt.DWORD, wt.DWORD]
kernel32.CreateToolhelp32Snapshot.restype = ctypes.c_void_p
kernel32.Process32FirstW.argtypes = kernel32.Process32NextW.argtypes = [ctypes.c_void_p, ctypes.POINTER(PROCESSENTRY32W)]
kernel32.OpenProcess.argtypes = [wt.DWORD, wt.BOOL, wt.DWORD]
kernel32.OpenProcess.restype = ctypes.c_void_p
kernel32.QueryFullProcessImageNameW.argtypes = [ctypes.c_void_p, wt.DWORD, wt.LPWSTR, ctypes.POINTER(wt.DWORD)]
kernel32.GetProcessTimes.argtypes = [ctypes.c_void_p] + [ctypes.POINTER(wt.FILETIME)] * 4
kernel32.GetExitCodeProcess.argtypes = [ctypes.c_void_p, ctypes.POINTER(wt.DWORD)]
kernel32.WaitForSingleObject.argtypes = [ctypes.c_void_p, wt.DWORD]
kernel32.WaitForSingleObject.restype = wt.DWORD
kernel32.CreateJobObjectW.argtypes, kernel32.CreateJobObjectW.restype = [ctypes.c_void_p, wt.LPCWSTR], ctypes.c_void_p
kernel32.SetInformationJobObject.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_void_p, wt.DWORD]
kernel32.AssignProcessToJobObject.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
kernel32.IsProcessInJob.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.POINTER(wt.BOOL)]
kernel32.WaitForMultipleObjects.argtypes = [wt.DWORD, ctypes.c_void_p, wt.BOOL, wt.DWORD]
kernel32.WaitForMultipleObjects.restype = wt.DWORD
kernel32.TerminateProcess.argtypes = [ctypes.c_void_p, wt.UINT]
kernel32.GetTickCount64.restype = ctypes.c_ulonglong
kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
kernel32.ReadProcessMemory.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_size_t,
                                       ctypes.POINTER(ctypes.c_size_t)]
kernel32.IsWow64Process.argtypes = [ctypes.c_void_p, ctypes.POINTER(wt.BOOL)]
ntdll = ctypes.WinDLL("ntdll")
ntdll.NtQueryInformationProcess.argtypes = [ctypes.c_void_p, ctypes.c_ulong, ctypes.c_void_p, ctypes.c_ulong,
                                            ctypes.POINTER(ctypes.c_ulong)]
ntdll.NtQueryInformationProcess.restype = ctypes.c_ulong
iphlpapi = ctypes.WinDLL("iphlpapi")
iphlpapi.GetExtendedTcpTable.argtypes = [ctypes.c_void_p, ctypes.POINTER(wt.DWORD), wt.BOOL, ctypes.c_ulong,
                                         ctypes.c_int, ctypes.c_ulong]
iphlpapi.GetExtendedTcpTable.restype = wt.DWORD
INVALID_HANDLE = ctypes.c_void_p(-1).value


@dataclass
class Process:
    pid: int
    parent: int
    name: str  # e.g. "python.exe"
    path: str = ""  # the full path of its program, when Windows lets us read it
    command_line: str = ""
    cwd: str = ""  # the folder it runs in
    created: int = 0  # FILETIME ticks; 0 when unknown
    looked: bool = False  # path, command line and start time read (or Windows refused)


@dataclass
class Holder:
    """Who listens on a port: a registered server (its folder), or another program."""
    pid: int
    name: str
    folder: str | None = None  # the registered server folder it comes from
    hint: str | None = None  # otherwise: the folder it seems to run from, e.g. D:\code_files\other-project
    chain: list[Process] = field(default_factory=list, repr=False)


class Handle:
    """A process held open: Windows keeps its exit code, and gives its ID to no other program meanwhile."""

    def __init__(self, handle: int, pid: int):
        self._handle, self.pid = handle, pid
        self.created = self._times()[0]

    @classmethod
    def open(cls, pid: int, created: int | None = None) -> "Handle | None":
        """None when it doesn't run any more: gone, ended, or (given its start time) its ID is another program's."""
        handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION | SYNCHRONIZE, False, pid)
        if not handle:
            return None
        process = cls(handle, pid)
        return process if process.exit_code() is None and created in (None, process.created) else None

    def _times(self) -> tuple[int, ...]:
        """When it started and ended, and the processor time it used (kernel, user)."""
        times = [wt.FILETIME() for _ in range(4)]
        kernel32.GetProcessTimes(self._handle, *(ctypes.byref(t) for t in times))
        return tuple((t.dwHighDateTime << 32) | t.dwLowDateTime for t in times)

    def exit_code(self) -> int | None:
        """None while it runs."""
        code = wt.DWORD()
        kernel32.GetExitCodeProcess(self._handle, ctypes.byref(code))
        if code.value == STILL_ACTIVE and kernel32.WaitForSingleObject(self._handle, 0) != 0:
            return None  # (a program can also end with that very code)
        return code.value

    def ended_at(self) -> float:
        """When it ended, once it has (as time.time() gives it)."""
        return self._times()[1] / 1e7 - 11644473600

    def cpu_time(self) -> int:
        return sum(self._times()[2:])

    def __del__(self):
        kernel32.CloseHandle(self._handle)


class JOB_LIMITS(ctypes.Structure):  # JOBOBJECT_BASIC_LIMIT_INFORMATION
    _fields_ = [("PerProcessUserTimeLimit", ctypes.c_longlong), ("PerJobUserTimeLimit", ctypes.c_longlong),
                ("LimitFlags", wt.DWORD), ("MinimumWorkingSetSize", ctypes.c_size_t),
                ("MaximumWorkingSetSize", ctypes.c_size_t), ("ActiveProcessLimit", wt.DWORD),
                ("Affinity", ctypes.c_size_t), ("PriorityClass", wt.DWORD), ("SchedulingClass", wt.DWORD),
                ("IoInfo", ctypes.c_ulonglong * 6), ("Memory", ctypes.c_size_t * 4)]  # ...EXTENDED_LIMIT_INFORMATION


class Family:
    """A program and everything started from it, also once those in between have ended (a Windows job, used only to
    tell who belongs to it: it limits nothing, and nothing ends with it)."""

    def __init__(self, process_handle: int):
        self._job = kernel32.CreateJobObjectW(None, None)
        limits = JOB_LIMITS(LimitFlags=0x800)  # BREAKAWAY_OK: a program that wants out of the job still can
        self.works = bool(self._job and kernel32.SetInformationJobObject(self._job, 9, ctypes.byref(limits),
                                                                         ctypes.sizeof(limits))
                          and kernel32.AssignProcessToJobObject(self._job, process_handle))

    def __contains__(self, pid: int) -> bool:
        handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid) if self.works else None
        if not handle:
            return False
        inside = wt.BOOL(0)
        kernel32.IsProcessInJob(handle, self._job, ctypes.byref(inside))
        kernel32.CloseHandle(handle)
        return bool(inside.value)

    def __del__(self):
        if self._job:
            kernel32.CloseHandle(self._job)


def wait_for_end(processes: list[Handle], seconds: float) -> bool:
    """Waits until one of these ends, at most this long; whether one did."""
    processes = processes[:WAIT_MOST]
    if not processes:
        time.sleep(seconds)
        return False
    handles = (ctypes.c_void_p * len(processes))(*(p._handle for p in processes))
    return kernel32.WaitForMultipleObjects(len(processes), handles, False, int(seconds * 1000)) < len(processes)


def pc_started() -> int:
    """When Windows started, as a process's start time is given."""
    return int((time.time() - kernel32.GetTickCount64() / 1000 + 11644473600) * 1e7)


def write_json(path: Path, data) -> None:
    """Writes the file in full before it takes the old one's place, so a crash can't leave half a file. Another program
    that has the old one open (a virus scan, an editor) can hold that up for a moment."""
    new = path.with_suffix(".tmp")
    new.write_text(json.dumps(data, indent=2), encoding="utf-8")
    for attempt in range(10):
        try:
            os.replace(new, path)
            return
        except PermissionError:
            if attempt == 9:
                raise
            time.sleep(0.05)


def _listening() -> list[tuple[str, int, int]]:
    """(address, port, process ID) of everything that listens, IPv4 and IPv6."""
    found = []
    for family, row_type in ((AF_INET, MIB_TCPROW_OWNER_PID), (AF_INET6, MIB_TCP6ROW_OWNER_PID)):
        size = wt.DWORD(0)
        iphlpapi.GetExtendedTcpTable(None, ctypes.byref(size), False, family, TCP_TABLE_OWNER_PID_LISTENER, 0)
        for _ in range(3):  # the table can grow between the two calls
            buffer = ctypes.create_string_buffer(size.value + 4096)
            size = wt.DWORD(len(buffer))
            result = iphlpapi.GetExtendedTcpTable(buffer, ctypes.byref(size), False, family,
                                                  TCP_TABLE_OWNER_PID_LISTENER, 0)
            if result != ERROR_INSUFFICIENT_BUFFER:
                break
        if result != 0:
            continue
        count = wt.DWORD.from_buffer(buffer).value
        rows = (row_type * count).from_buffer(buffer, ctypes.sizeof(wt.DWORD))  # after dwNumEntries
        for row in rows:
            address = bytes(row.ucLocalAddr) if family == AF_INET6 else row.dwLocalAddr.to_bytes(4, "little")
            found.append((socket.inet_ntop(family, address), socket.ntohs(row.dwLocalPort & 0xFFFF), row.dwOwningPid))
    return found


def listeners() -> dict[int, set[int]]:
    """port -> process IDs listening on it (IPv4 and IPv6, every address)."""
    ports: dict[int, set[int]] = {}
    for _, port, pid in _listening():
        ports.setdefault(port, set()).add(pid)
    return ports


def way_to(port: int, pids: list[int]) -> str | None:
    """The address on this PC that leads to these processes. Another program can have the same port on the other one."""
    here = [(address, pid) for address, on, pid in _listening() if on == port]
    for exact, every in (("127.0.0.1", "0.0.0.0"), ("::1", "::")):
        there = [pid for address, pid in here if address == exact] or [pid for address, pid in here if address == every]
        if there and all(pid in pids for pid in there):
            return exact
    return None


def network_adapters() -> list[tuple[int, str, bool]]:
    """(kind, IPv4 address, whether it leads on to a router) of each network adapter in use. See ETHERNET and WIFI."""
    size = wt.ULONG(32 * 1024)
    buffer = ctypes.create_string_buffer(size.value)
    if iphlpapi.GetAdaptersInfo(buffer, ctypes.byref(size)) != 0:
        return []
    found = []
    adapter = ctypes.cast(buffer, ctypes.POINTER(IP_ADAPTER_INFO))
    while adapter:
        info = adapter.contents
        address = info.IpAddressList.IpAddress.decode("ascii", "replace")
        if address != "0.0.0.0":
            found.append((info.Type, address, info.GatewayList.IpAddress not in (b"", b"0.0.0.0")))
        adapter = ctypes.cast(info.Next, ctypes.POINTER(IP_ADAPTER_INFO))
    return found


def snapshot() -> dict[int, Process]:
    """Every running process: its ID, parent ID and program name."""
    processes: dict[int, Process] = {}
    handle = kernel32.CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS, 0)
    if handle in (None, INVALID_HANDLE):
        return processes
    try:
        entry = PROCESSENTRY32W()
        entry.dwSize = ctypes.sizeof(entry)
        ok = kernel32.Process32FirstW(handle, ctypes.byref(entry))
        while ok:
            processes[entry.th32ProcessID] = Process(entry.th32ProcessID, entry.th32ParentProcessID, entry.szExeFile)
            ok = kernel32.Process32NextW(handle, ctypes.byref(entry))
    finally:
        kernel32.CloseHandle(handle)
    return processes


def _read(handle, address: int, target, size: int | None = None) -> bool:
    size = ctypes.sizeof(target) if size is None else size
    done = ctypes.c_size_t(0)
    return bool(address and kernel32.ReadProcessMemory(handle, ctypes.c_void_p(address), ctypes.byref(target), size,
                                                       ctypes.byref(done)) and done.value == size)


def _cwd(handle) -> str:
    """The folder a process runs in, from its PEB: 64-bit processes only (a 32-bit one's is laid out differently)."""
    wow64 = wt.BOOL(0)
    if ctypes.sizeof(ctypes.c_void_p) != 8 or not kernel32.IsWow64Process(handle, ctypes.byref(wow64)) or wow64.value:
        return ""
    info = PROCESS_BASIC_INFORMATION()
    if ntdll.NtQueryInformationProcess(handle, PROCESS_BASIC_INFORMATION_CLASS, ctypes.byref(info),
                                       ctypes.sizeof(info), None) != 0 or not info.PebBaseAddress:
        return ""
    parameters, folder = ctypes.c_void_p(), UNICODE_STRING()
    if not (_read(handle, info.PebBaseAddress + PEB_PROCESS_PARAMETERS, parameters)
            and _read(handle, (parameters.value or 0) + PARAMETERS_CURRENT_DIRECTORY, folder)):
        return ""
    text = ctypes.create_unicode_buffer(folder.Length // 2 + 1)
    return text.value if folder.Length and _read(handle, folder.Buffer or 0, text, folder.Length) else ""


def last_exit_code(pid: int) -> int | None:
    """How the last program that a cmd ran ended: it notes that in its own environment, as =ExitCode (64-bit only)."""
    handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION | PROCESS_VM_READ, False, pid)
    if not handle:
        return None
    try:
        info, parameters = PROCESS_BASIC_INFORMATION(), ctypes.c_void_p()
        address, size = ctypes.c_void_p(), ctypes.c_size_t()
        wow64 = wt.BOOL(0)
        if (not kernel32.IsWow64Process(handle, ctypes.byref(wow64)) or wow64.value
                or ntdll.NtQueryInformationProcess(handle, PROCESS_BASIC_INFORMATION_CLASS, ctypes.byref(info),
                                                ctypes.sizeof(info), None)
                or not _read(handle, (info.PebBaseAddress or 0) + PEB_PROCESS_PARAMETERS, parameters)
                or not _read(handle, (parameters.value or 0) + PARAMETERS_ENVIRONMENT, address)
                or not _read(handle, (parameters.value or 0) + PARAMETERS_ENVIRONMENT_SIZE, size)
                or not 0 < size.value < 1 << 20):
            return None
        raw = (ctypes.c_wchar * (size.value // 2))()
        if not _read(handle, address.value, raw):
            return None
        for entry in raw[:].split("\0"):
            if entry.startswith("=ExitCode="):
                return int(entry[10:], 16)
    except ValueError:
        pass
    finally:
        kernel32.CloseHandle(handle)
    return None


def details(process: Process) -> Process:
    """Fill in the program's full path, command line, folder and start time (left empty where access is denied)."""
    if process.looked or process.pid in (0, 4):
        return process
    process.looked = True
    handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION | PROCESS_VM_READ, False, process.pid)
    if handle:
        process.cwd = _cwd(handle)
    else:
        handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, process.pid)
    if not handle:
        return process
    try:
        buffer, size = ctypes.create_unicode_buffer(1024), wt.DWORD(1024)
        if kernel32.QueryFullProcessImageNameW(handle, 0, buffer, ctypes.byref(size)):
            process.path = buffer.value
        times = [wt.FILETIME() for _ in range(4)]
        if kernel32.GetProcessTimes(handle, *(ctypes.byref(t) for t in times)):
            process.created = (times[0].dwHighDateTime << 32) | times[0].dwLowDateTime
        needed = ctypes.c_ulong(0)
        status = ntdll.NtQueryInformationProcess(handle, PROCESS_COMMAND_LINE_INFORMATION, None, 0,
                                                 ctypes.byref(needed))
        if status == STATUS_INFO_LENGTH_MISMATCH and needed.value:
            raw = ctypes.create_string_buffer(needed.value)
            if ntdll.NtQueryInformationProcess(handle, PROCESS_COMMAND_LINE_INFORMATION, raw, needed,
                                               ctypes.byref(needed)) == 0:
                text = UNICODE_STRING.from_buffer(raw)
                if text.Buffer and text.Length:
                    process.command_line = ctypes.wstring_at(text.Buffer, text.Length // 2)
    finally:
        kernel32.CloseHandle(handle)
    return process


def ancestry(pid: int, processes: dict[int, Process]) -> list[Process]:
    """The process and its parents, nearest first. Stops at a parent that started after its child: that parent has
    exited and Windows gave its ID to a newer, unrelated process."""
    chain: list[Process] = []
    seen: set[int] = set()
    while pid in processes and pid not in seen and pid not in (0, 4) and len(chain) < ANCESTORS:
        seen.add(pid)
        process = details(processes[pid])
        if chain and chain[-1].created and process.created and process.created > chain[-1].created:
            break
        chain.append(process)
        pid = process.parent
    return chain


def folder_key(folder: str) -> str:
    return os.path.normpath(folder).lower().rstrip("\\") + "\\"


def folder_pattern(key: str) -> re.Pattern:
    """The folder in a path or command line: followed by a backslash, a quote, a space or the end."""
    return re.compile(re.escape(key.rstrip("\\")) + r'(?:[\\"\s]|$)')


def _texts(process: Process) -> str:
    return f"{process.path}\n{process.command_line}".lower().replace("/", "\\")


def owner(chain: list[Process], folders: dict[str, re.Pattern]) -> str | None:
    """The registered server folder (folder_key form) this program comes from: the first process up the chain that
    names one in its path or command line, else runs in one; of the folders it names, the deepest (a server folder
    can lie inside another one's)."""
    for process in chain:
        for texts in (_texts(process), process.cwd.lower().replace("/", "\\")):
            found = [key for key, pattern in folders.items() if texts and pattern.search(texts)]
            if found:
                return max(found, key=len)
    return None


# Where installed programs live (Windows, Program Files, AppData: Python, uv, nvm's node...), not projects
SYSTEM_DIRS = [os.environ.get(v, "") for v in ("SystemRoot", "ProgramFiles", "ProgramFiles(x86)", "ProgramW6432",
                                                "ProgramData", "NVM_HOME", "NVM_SYMLINK")]
SYSTEM_DIRS += [os.path.join(os.environ.get("USERPROFILE", ""), d) for d in ("AppData", ".vscode")]
HOME = folder_key(os.environ.get("USERPROFILE", "") or "C:\\")
SYSTEM_DIRS = [folder_key(d) for d in SYSTEM_DIRS if d and d.strip("\\")]
PATH_IN_TEXT = re.compile(r'"([A-Za-z]:\\[^"]+)"|([A-Za-z]:\\[^\s"\']+)')
INNER_DIRS = re.compile(r"\\(?:\.?venv|env|node_modules|__pycache__|scripts|dist|build)(?:\\|$).*$", re.I)


def hint(chain: list[Process]) -> str | None:
    """The folder another program seems to run from: up its chain, the first folder it runs in, or path in its command
    line or of its program, that isn't Windows', an installed program's or the home folder itself, without its venv /
    node_modules part. None when nothing points anywhere."""
    for process in chain:
        paths = [process.cwd] + [a or b for a, b in PATH_IN_TEXT.findall(process.command_line)] + [process.path]
        for path in paths:
            if not path or folder_key(path) == HOME or any(folder_key(path).startswith(d) for d in SYSTEM_DIRS):
                continue
            folder = INNER_DIRS.sub("", path.rstrip("\\"))
            if not os.path.isdir(folder):  # a file (or something gone): its folder
                folder = os.path.dirname(folder)
            if len(folder) > 3:
                return folder
    return None


class Ports:
    """One look at the PC: who listens where, and which server folder each listener comes from."""

    def __init__(self, folders: list[str]):
        self.folders = {key: folder_pattern(key) for key in sorted({folder_key(f) for f in folders})}
        self.listening = listeners()
        self.processes = snapshot()
        self._holders: dict[int, Holder] = {}

    def holder(self, pid: int) -> Holder:
        if pid not in self._holders:
            chain = ancestry(pid, self.processes)
            name = chain[0].name if chain else self.processes.get(pid, Process(pid, 0, "a program")).name
            folder = owner(chain, self.folders)
            self._holders[pid] = Holder(pid, name, folder, None if folder else hint(chain), chain)
        return self._holders[pid]

    def holders(self, port: int) -> list[Holder]:
        return [self.holder(pid) for pid in sorted(self.listening.get(port, ()))]

    def ports_of(self, folder: str) -> dict[int, list[int]]:
        """port -> process IDs of the programs from this server folder listening there."""
        key = folder_key(folder)
        found: dict[int, list[int]] = {}
        for port, pids in self.listening.items():
            for pid in sorted(pids):
                if self.holder(pid).folder == key:
                    found.setdefault(port, []).append(pid)
        return dict(sorted(found.items()))


def kill(pid: int) -> None:
    """End a program and the programs it started."""
    subprocess.run(["taskkill", "/PID", str(pid), "/F", "/T"], capture_output=True, text=True,
                   creationflags=subprocess.CREATE_NO_WINDOW)


def kill_all(pids: list[int]) -> None:
    """End these programs, and only these. Directly: taskkill takes a second, and others wait for this."""
    for pid in pids:
        handle = kernel32.OpenProcess(PROCESS_TERMINATE, False, pid)
        if handle:
            kernel32.TerminateProcess(handle, 1)
            kernel32.CloseHandle(handle)
