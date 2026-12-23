"""The terminals Server Manager starts servers in: hidden, listed on its Terminals page, closed once nothing runs in them.

A terminal here is a console window's cmd.exe: the one Server Manager starts a server's start.bat in, and those that
start.bat opens itself (`start "Backend" cmd /k "..."`, or `start "Backend" python main.py`, without a cmd). Only these are ever listed, hidden or closed: every one is
written down in terminals.json (its process ID and start time) when Server Manager starts it, and a window counts as
opened by a start.bat only when its parent is one written down. Any other terminal is left alone.
"""
import ctypes
import ctypes.wintypes as wt
import json
import logging
import os
import re
import subprocess
import sys
import threading
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

import processes
from processes import (Family, Handle, Process, kill_all, last_exit_code, listeners, pc_started, snapshot,
                       wait_for_end, write_json)

BASE_DIR = Path(__file__).parent
TERMINALS_FILE = BASE_DIR / "terminals.json"
RUNNER = BASE_DIR / "run_server.cmd"  # runs a start.bat, and keeps its window when it ends with an error
ERASE_AFTER = 12 * 3600.0  # a terminal that stopped with an error is kept this long, so its message can be read
IDLE_FOR = 5.0  # nothing runs in it for this long: it's not in use (between two commands there's a short gap too)
SLOW_AFTER = 120.0  # nothing answers on its port this long after Start: say so (it builds, or waits for a key)
TICK = 3.0  # how often to check what runs in each terminal
LOOK_FOR = 2.0  # and all the time for this long once a program in one ends: the next one can crash within a second
LOOK_TICK = 0.15
RECHECK = 10.0  # its cmd waits, but something is still attached to its window: look again after this long
WINDOW_TICK = 0.05  # how often to look for windows a start.bat opens, while it's starting: they show until hidden
WINDOW_WATCH = 120.0  # after this long, look twice a second: a window can then show a little longer
HIDE_TRIES = 15.0  # a new window can take a while to appear: keep trying to hide it this long
HIDE_AGAIN = 3.0  # and this long after hiding it: Windows Terminal can show it once more while it opens
UNCLEAR_FOR = 0.2  # a new window whose cmd Windows still doesn't name after this long: ask its console
CTRL_C = 0xC000013A  # exit code of a program ended by Ctrl+C or by closing its window: someone meant it
HOSTS = {"conhost.exe", "openconsole.exe"}  # they draw the window; they don't run in it
# `start "" http://...` can leave the browser itself as the terminal's child: not part of the server, never closed
BROWSERS = {"chrome.exe", "msedge.exe", "brave.exe", "firefox.exe", "opera.exe", "vivaldi.exe", "arc.exe",
            "explorer.exe"}

# What a start.bat runs to wait for its server; with the server gone, it would wait forever
WAITERS = {"cmd.exe", "powershell.exe", "timeout.exe", "ping.exe", "curl.exe"}
MOVE_WINDOW = 20  # a server can come up this far above its port (as in main.py)

SW_HIDE, SW_SHOW, SW_RESTORE, GW_OWNER = 0, 5, 9, 4
HWND_TOPMOST, HWND_NOTOPMOST = -1, -2
SWP_NOSIZE_NOMOVE_SHOW = 0x1 | 0x2 | 0x40

log = logging.getLogger("uvicorn.error")  # into server.log, with the rest of the output

user32 = ctypes.WinDLL("user32", use_last_error=True)
ENUM_PROC = ctypes.WINFUNCTYPE(wt.BOOL, wt.HWND, wt.LPARAM)
user32.EnumWindows.argtypes = [ENUM_PROC, wt.LPARAM]
user32.GetClassNameW.argtypes = user32.GetWindowTextW.argtypes = [wt.HWND, wt.LPWSTR, ctypes.c_int]
user32.GetWindowThreadProcessId.argtypes = [wt.HWND, ctypes.POINTER(wt.DWORD)]
user32.GetWindow.argtypes, user32.GetWindow.restype = [wt.HWND, wt.UINT], wt.HWND
user32.IsWindowVisible.argtypes = user32.IsIconic.argtypes = user32.SetForegroundWindow.argtypes = [wt.HWND]
user32.ShowWindowAsync.argtypes = [wt.HWND, ctypes.c_int]
user32.SetWindowPos.argtypes = [wt.HWND, wt.HWND] + [ctypes.c_int] * 4 + [wt.UINT]


@dataclass
class Window:
    handle: int | None  # the window on screen; None while Windows Terminal hasn't made it yet
    console: int  # the same, or in Windows Terminal the stand-in window (see console_windows)
    shared: list[int] = field(default_factory=list)  # the cmd's of the other terminals in it (Windows Terminal tabs)


@dataclass
class Terminal:
    id: str
    server_id: str
    name: str  # the server's, when it was started
    port: int
    pid: int
    created: int  # its start time, as Windows gives it: a process ID alone can be given to another program later
    started_at: float
    opened: bool = False  # a window the start.bat opened, rather than the one it runs in
    stopped_at: float | None = None  # set when it stopped with an error
    exit_code: int | None = None
    window_gone: bool = False  # stopped with an error, and nothing left to show
    console: int | None = None  # its console window: Windows doesn't always say it's this cmd's
    was_down: bool = False  # it stopped with an error and its server didn't run: once that runs, the error is over
    up_at: float | None = None  # when its server first answered after this was started
    closing: bool = False  # being closed: finished at the next start, should Server Manager end meanwhile
    slow_at: float | None = None  # set when it still hadn't after SLOW_AFTER

    # Not written down
    cmd: Handle | None = None  # held open, so Windows can't give its process ID to another program
    program: Handle | None = None  # the newest program started in it: its exit code tells an error from a normal end
    family: Family | None = None  # everything its start.bat started
    shell: bool = True  # False for a window without a cmd, just the program itself
    idle_since: float | None = None
    recheck_at: float = 0.0
    hide_until: float = 0.0
    up_since: float | None = None
    cpu: int | None = None  # what its cmd has used: more than last time means it's busy itself (deleting files, say)

    SAVED = ("id", "server_id", "name", "port", "pid", "created", "started_at", "opened", "stopped_at", "exit_code",
             "window_gone", "console", "was_down", "up_at", "closing", "slow_at")

    @property
    def alive(self) -> bool:
        return self.cmd is not None and self.cmd.exit_code() is None


def console_windows(known: dict[int, int] | None = None) -> dict[int, Window]:
    """cmd (or other shell) process ID -> its console window. One in Windows Terminal has an empty stand-in window
    that belongs to the shell, owned by the Windows Terminal window it shows in. Now and then Windows says that
    stand-in belongs to OpenConsole.exe instead, for good: `known` (console window -> process ID) corrects those."""
    known = known or {}
    found: dict[int, Window] = {}
    tabs: dict[int, list[int]] = {}
    name = ctypes.create_unicode_buffer(64)

    def each(handle, _):
        user32.GetClassNameW(handle, name, 64)
        if name.value in ("ConsoleWindowClass", "PseudoConsoleWindow"):
            pid = wt.DWORD()
            user32.GetWindowThreadProcessId(handle, ctypes.byref(pid))
            shell = known.get(handle, pid.value)
            if name.value == "ConsoleWindowClass":
                found[shell] = Window(handle, handle)
            else:
                terminal = user32.GetWindow(handle, GW_OWNER)
                found[shell] = Window(terminal, handle)
                if terminal:
                    tabs.setdefault(terminal, []).append(shell)
        return True

    user32.EnumWindows(ENUM_PROC(each), 0)
    for pids in tabs.values():
        for pid in pids:
            found[pid].shared = [p for p in pids if p != pid]
    return found


def window_title(handle: int) -> str:
    text = ctypes.create_unicode_buffer(200)
    user32.GetWindowTextW(handle, text, 200)
    return text.value


def consoles_of(pids: list[int], seconds: float) -> dict[int, tuple[int, set[int]]]:
    """process ID -> its console window, and every program attached to that console: also one whose parent has ended,
    which nothing else would tell. Asked of the consoles themselves; a program can only ask about the one it's attached
    to, so a small one does it. Those that can't be asked are left out."""
    script = ("import ctypes, os, sys\nk = ctypes.WinDLL('kernel32')\nk.GetConsoleWindow.restype = ctypes.c_void_p\n"
              "for pid in sys.argv[1:]:\n    k.FreeConsole()\n    if k.AttachConsole(int(pid)):\n"
              "        w = k.GetConsoleWindow() or 0\n        a = (ctypes.c_ulong * 1024)()\n"
              "        n = k.GetConsoleProcessList(a, 1024)\n        print(pid, w, os.getpid(), *a[:min(n, 1024)])\n")
    try:
        done = subprocess.run([sys.executable, "-c", script, *map(str, pids)], capture_output=True, text=True,
                              timeout=seconds, creationflags=subprocess.CREATE_NO_WINDOW)
    except (OSError, subprocess.SubprocessError):
        return {}
    found = {}
    for line in done.stdout.splitlines():
        pid, window, asking, *attached = map(int, line.split())
        if attached:
            found[pid] = (window, set(attached) - {asking})
    return found


def notify(title: str, text: str, link: str) -> None:
    """A Windows notification; clicking it opens `link`. Windows shows it as coming from PowerShell, which sends it."""
    script = r"""
$x = { param($t) [Security.SecurityElement]::Escape($t) }
[void][Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications, ContentType = WindowsRuntime]
[void][Windows.Data.Xml.Dom.XmlDocument, Windows.Data.Xml.Dom.XmlDocument, ContentType = WindowsRuntime]
$d = New-Object Windows.Data.Xml.Dom.XmlDocument
$d.LoadXml("<toast activationType='protocol' launch='$(& $x $env:SM_LINK)'><visual><binding template='ToastGeneric'>" +
  "<text>$(& $x $env:SM_TITLE)</text><text>$(& $x $env:SM_TEXT)</text></binding></visual></toast>")
$app = '{1AC14E77-02E7-4E5D-B744-2EB1AE5198B7}\WindowsPowerShell\v1.0\powershell.exe'
[Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier($app).Show(
  (New-Object Windows.UI.Notifications.ToastNotification $d))
"""
    try:
        done = subprocess.run(["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", script], timeout=30,
                              env={**os.environ, "SM_TITLE": title, "SM_TEXT": text, "SM_LINK": link},
                              capture_output=True, text=True, creationflags=subprocess.CREATE_NO_WINDOW)
        if done.returncode or done.stderr.strip():
            log.warning("Couldn't show a notification: %s", done.stderr.strip()[:300])
    except (OSError, subprocess.SubprocessError) as error:
        log.warning("Couldn't show a notification: %s", error)


class Terminals:
    def __init__(self, server_up: Callable[[str], bool], page: str):
        self.server_up = server_up  # server id -> does it run now?
        self.page = page
        self.lock = threading.RLock()
        self.items: list[Terminal] = []
        self.ended: list[tuple[float, Terminal]] = []  # finished start.bats: a window they opened can appear later
        self.not_ours: set[int] = set()  # cmd's of windows already looked at
        self.unclear: dict[int, float] = {}  # new console windows that OpenConsole.exe seems to own -> since when
        self.to_ask: list[Terminal] = []  # nothing seems to run in these any more: ask their consoles
        self.unsaved = False
        self.look_until = 0.0
        self._load()

    # ------------------------------------------------ the list on disk
    def _load(self) -> None:
        try:
            saved = json.loads(TERMINALS_FILE.read_text(encoding="utf-8"))
            if not isinstance(saved, list):
                raise ValueError("not a list")
        except FileNotFoundError:
            return
        except (OSError, ValueError) as error:
            log.warning("terminals.json can't be read, starting with an empty list: %s", error)
            return
        for entry in saved:
            try:
                terminal = Terminal(**{k: v for k, v in entry.items() if k in Terminal.SAVED})
                for number in (terminal.port, terminal.pid, terminal.created, terminal.started_at,
                               terminal.stopped_at or 0, terminal.slow_at or 0, terminal.up_at or 0):
                    if not isinstance(number, (int, float)):
                        raise TypeError(f"{number!r} isn't a number")
                terminal.cmd = Handle.open(terminal.pid, terminal.created)
            except (AttributeError, TypeError, ctypes.ArgumentError) as error:
                log.warning("Skipped an entry in terminals.json: %s", error)
                continue
            if terminal.cmd is None:
                if terminal.stopped_at is not None:
                    terminal.window_gone = True  # e.g. after a restart of the PC: keep the notice
                elif not terminal.opened and terminal.created > pc_started():
                    # It ended while Server Manager didn't run: it can have opened a window just before
                    self.ended.append((time.monotonic() + HIDE_TRIES, terminal))
            if terminal.cmd is not None or terminal.stopped_at is not None:
                self.items.append(terminal)
        self._close([t for t in self.items if t.closing])
        self._save()

    def _save(self) -> None:
        try:
            write_json(TERMINALS_FILE, [{k: getattr(t, k) for k in Terminal.SAVED} for t in self.items])
            self.unsaved = False
        except OSError as error:  # the terminals still have to be watched and closed: write it at the next check
            self.unsaved = True
            log.warning("Couldn't write terminals.json: %s", error)

    # ------------------------------------------------ starting
    def start(self, server: dict) -> None:
        """Runs a server's start.bat in a hidden terminal, after closing those left from its earlier starts. The path is
        passed as SM_SCRIPT, so any folder name works; it's in the command line too, which tells whose terminal it is."""
        script = server["start_script"]
        startup = subprocess.STARTUPINFO()
        startup.dwFlags, startup.wShowWindow = subprocess.STARTF_USESHOWWINDOW, SW_HIDE
        self.close_server(server["id"])
        with self.lock:
            process = subprocess.Popen(
                f'cmd /c ""{RUNNER}" "{script}""',
                cwd=os.path.dirname(script), startupinfo=startup,
                env={**os.environ, "SM_NAME": server["name"].replace("\0", ""), "SM_SCRIPT": script},
                creationflags=subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.CREATE_NEW_CONSOLE,
            )
            family = Family(int(process._handle))  # at once, before it has started anything
            terminal = self.add(server, process.pid)
            if terminal:
                terminal.family = family

    def add(self, server: dict, pid: int, opened: bool = False, console: int | None = None) -> Terminal | None:
        with self.lock:
            cmd = Handle.open(pid)
            if cmd is None:
                return None
            terminal = Terminal(str(uuid.uuid4()), server["id"], server["name"], server["port"], pid, cmd.created,
                                time.time(), opened, console=console, cmd=cmd)
            self.items.append(terminal)
            self._save()
            return terminal

    # ------------------------------------------------ closing
    def _programs(self, terminal: Terminal, running: dict[int, Process]) -> list[int]:
        """What runs in a terminal: the programs its cmd started, and theirs. Not browsers, nor what runs in another
        terminal listed here."""
        if terminal.cmd is None:
            return []
        others = {t.pid for t in self.items if t is not terminal and t.alive}
        children: dict[int, list[Process]] = {}
        for process in running.values():
            children.setdefault(process.parent, []).append(process)
        found: list[int] = []
        queue = [(terminal.pid, terminal.created)]
        while queue:
            pid, created = queue.pop()
            for child in children.get(pid, ()):
                if (child.pid in others or child.pid in found or child.pid == os.getpid()
                        or child.name.lower() in HOSTS | BROWSERS):
                    continue
                if 0 < processes.details(child).created < created:  # its parent ended; the ID is another program's now
                    continue
                found.append(child.pid)
                queue.append((child.pid, child.created or created))
        return found

    def _close(self, terminals: list[Terminal], attached: set[int] = frozenset()) -> None:
        """Ends what runs in these terminals (and `attached`), and their cmd's, which closes their windows, and forgets
        them. Their cmd's first, so they start nothing more, then what they had started, until nothing is left: a
        start.bat can open its window at this very moment. (The cmd's IDs stay theirs while their handles are open.)"""
        if not terminals:
            return
        for terminal in terminals:
            terminal.closing = True
        self._save()
        running = snapshot()
        pids = [pid for t in terminals for pid in self._programs(t, running)]
        kill_all([t.pid for t in terminals if t.alive] + pids + list(attached))
        done = set(pids)
        for _ in range(20):
            running = snapshot()
            pids = [pid for t in terminals for pid in self._programs(t, running) if pid not in done]
            if not pids:
                break
            kill_all(pids)
            done.update(pids)
        self.items = [t for t in self.items if t not in terminals]
        self._save()

    def _close_asking(self, which: Callable[[Terminal], bool]) -> bool:
        """Closes these, with programs in them whose parent has ended (only their consoles know those)."""
        with self.lock:
            pids = [t.pid for t in self.items if which(t) and t.alive]
        found = consoles_of(pids, 3.0) if pids else {}
        with self.lock:
            terminals = [t for t in self.items if which(t)]
            still = {t.pid for t in terminals if t.alive}
            others = {t.pid for t in self.items} - still
            self._close(terminals, {p for pid, (_, attached) in found.items() if pid in still for p in attached}
                        - still - others - {os.getpid()})
            return bool(terminals)

    def close_server(self, server_id: str) -> None:
        self._close_asking(lambda t: t.server_id == server_id)

    def close(self, terminal_id: str) -> bool:
        return self._close_asking(lambda t: t.id == terminal_id)

    # ------------------------------------------------ showing and hiding
    def _get(self, terminal_id: str) -> Terminal | None:
        return next((t for t in self.items if t.id == terminal_id), None)

    def _windows(self) -> dict[int, Window]:
        return console_windows({t.console: t.pid for t in self.items if t.console and t.alive})

    def _hide(self, terminal: Terminal, windows: dict[int, Window]) -> bool:
        """False when it has no window yet, or shares one with a terminal that isn't Server Manager's (a tab)."""
        window = windows.get(terminal.pid)
        ours = {t.pid for t in self.items}
        if window is None or not window.handle or any(pid not in ours for pid in window.shared):
            return False
        user32.ShowWindowAsync(window.handle, SW_HIDE)
        return True

    def hide(self, terminal_id: str) -> bool | None:
        with self.lock:
            terminal = self._get(terminal_id)
            return None if terminal is None else self._hide(terminal, self._windows())

    def hide_all(self) -> int:
        """How many can't be hidden: they share a window with another terminal."""
        with self.lock:
            windows = self._windows()
            return sum(t.alive and t.pid in windows and not self._hide(t, windows) for t in self.items)

    def show(self, terminal_id: str) -> bool | None:
        with self.lock:
            terminal = self._get(terminal_id)
            if terminal is None:
                return None
            window = self._windows().get(terminal.pid)
            if window is None or not window.handle:
                return False
            terminal.hide_until = 0.0
        user32.ShowWindowAsync(window.handle, SW_RESTORE if user32.IsIconic(window.handle) else SW_SHOW)
        # Windows lets only the program in front bring another one to the front: raise it above the browser this way
        for place in (HWND_TOPMOST, HWND_NOTOPMOST):
            user32.SetWindowPos(window.handle, place, 0, 0, 0, 0, SWP_NOSIZE_NOMOVE_SHOW)
        user32.SetForegroundWindow(window.handle)
        return True

    def overview(self) -> list[dict]:
        """Every terminal, for the page."""
        with self.lock:
            windows = self._windows()
            result = []
            for t in self.items:
                window = windows.get(t.pid) if t.alive else None
                has_window = bool(window and window.handle)
                result.append({
                    "id": t.id, "server_id": t.server_id, "server": t.name, "second_window": t.opened,
                    "state": "error" if t.stopped_at is not None else "in_use", "has_window": has_window,
                    "slow": t.slow_at is not None, "idle": t.idle_since is not None, "port": t.port,
                    "title": window_title(window.handle) if has_window and t.opened else None,
                    "visible": has_window and bool(user32.IsWindowVisible(window.handle)),
                    "started_at": t.started_at, "stopped_at": t.stopped_at, "exit_code": t.exit_code,
                    "erase_at": None if t.stopped_at is None else t.stopped_at + ERASE_AFTER,
                })
            return result

    def starting(self, server_id: str) -> bool:
        """Whether its start.bat is still at work and the server hasn't answered yet: a first build can take minutes."""
        with self.lock:
            own = [t for t in self.items if t.server_id == server_id]
            return (any(t.alive and t.up_at is None and t.idle_since is None for t in own)
                    and all(t.stopped_at is None for t in own))

    def working(self, server_id: str) -> bool:
        """Whether it has a terminal other than those kept for their error."""
        with self.lock:
            return any(t.server_id == server_id and t.alive and t.stopped_at is None for t in self.items)

    def server_of(self, terminal_id: str) -> str | None:
        with self.lock:
            terminal = self._get(terminal_id)
            return terminal.server_id if terminal else None

    def stopped_with_error(self, server_id: str) -> bool:
        with self.lock:
            return any(t.server_id == server_id and t.stopped_at is not None for t in self.items)

    # ------------------------------------------------ watching
    def watch(self) -> None:
        threading.Thread(target=self._watch, name="terminals", daemon=True).start()

    def _watch(self) -> None:
        next_tick = 0.0
        while True:
            pause, watched = 0.5, []
            try:
                with self.lock:
                    now = time.monotonic()
                    if self._starting():
                        pause = WINDOW_TICK
                    if self.ended or any(t.alive for t in self.items):
                        self._find_opened()
                    looking = now < self.look_until
                    if now >= next_tick or (looking and now >= next_tick - TICK + LOOK_TICK):
                        self._tick()
                        next_tick = time.monotonic() + TICK
                    if looking:
                        pause = min(pause, LOOK_TICK)
                    watched = [h for t in self.items for h in (t.program, t.cmd) if h and h.exit_code() is None]
                if self.to_ask:
                    self._ask()
            except Exception:
                log.exception("Checking the terminals failed")
                next_tick = time.monotonic() + TICK
            if wait_for_end(watched, pause):
                self.look_until = time.monotonic() + LOOK_FOR
                next_tick = 0.0

    def _starting(self) -> bool:
        """Whether a window may appear any moment that has to be hidden: a start.bat is busy starting its server."""
        now = time.monotonic()
        self.ended = [(until, t) for until, t in self.ended if until > now]
        return (bool(self.ended) or any(t.hide_until > now for t in self.items)
                or any(not t.opened and t.alive and t.idle_since is None and t.stopped_at is None
                       and time.time() - t.started_at < WINDOW_WATCH
                       and (t.up_at is None or (t.up_since is not None and now - t.up_since < IDLE_FOR))
                       for t in self.items))

    def _find_opened(self) -> None:
        """Adds and hides the windows our start.bats opened (`start "Backend" cmd /k ...`)."""
        windows = self._windows()
        for terminal in self.items:  # for good: while a program starts in it, Windows can say it's that one's
            if terminal.console is None and terminal.pid in windows:
                terminal.console = windows[terminal.pid].console
        ours = {t.pid: t for t in [t for _, t in self.ended] + self.items}
        self.not_ours &= windows.keys()
        new = [pid for pid in windows if pid not in ours and pid not in self.not_ours]
        if new:
            running = snapshot()
            for pid in new:
                opener = self._opener(pid, running, ours) or self._family_of(pid, running, ours)
                name = running[pid].name.lower() if pid in running else ""
                if opener is None or name != "cmd.exe":
                    self.not_ours.add(pid)
                    if opener or name in HOSTS:
                        self.unclear.setdefault(windows[pid].console, time.monotonic())
                    continue
                self._add_opened(pid, opener, windows[pid].console)
        now = time.monotonic()
        if any(now - since >= UNCLEAR_FOR for since in self.unclear.values()):
            self._find_unclear(windows, ours)
        for terminal in self.items:
            window = windows.get(terminal.pid)
            if (terminal.hide_until > now and window and window.handle and user32.IsWindowVisible(window.handle)
                    and self._hide(terminal, windows)):
                terminal.hide_until = min(terminal.hide_until, now + HIDE_AGAIN)

    def _add_opened(self, pid: int, opener: Terminal, console: int) -> None:
        server = {"id": opener.server_id, "name": opener.name, "port": opener.port}
        terminal = self.add(server, pid, opened=True, console=console)
        if terminal:
            terminal.hide_until = time.monotonic() + HIDE_TRIES

    def _find_unclear(self, windows: dict[int, Window], ours: dict[int, Terminal]) -> None:
        """Windows whose cmd Windows doesn't name, or that have none: whether a program our start.bats started is in
        one of them."""
        still = ({w.console for pid, w in windows.items() if pid in self.not_ours} & self.unclear.keys()
                 - {t.console for t in self.items})
        self.unclear.clear()
        if not still:  # named by now, or closed
            return
        running = snapshot()
        openers = {pid: opener for pid in running if pid not in ours
                   and (opener := self._opener(pid, running, ours) or self._family_of(pid, running, ours))}
        if openers:
            for pid, (console, _) in consoles_of(list(openers), 3.0).items():
                if console in still:
                    still.remove(console)
                    self._add_opened(pid, openers[pid], console)

    @staticmethod
    def _opener(pid: int, running: dict[int, Process], ours: dict[int, Terminal]) -> Terminal | None:
        """The terminal of ours whose start.bat opened this one: only cmd's in between, so not a terminal that a
        server opens for you, like share-terminal's."""
        process = running.get(pid)
        for step in range(4):
            if process is None or (step and process.name.lower() != "cmd.exe"):
                return None
            above = running.get(process.parent)
            if process.parent not in ours and (above is None or above.name.lower() != "cmd.exe"):
                return None
            created = processes.details(process).created
            opener = ours.get(process.parent)
            parent = running.get(process.parent)
            if opener and opener.shell:
                # The start.bat can have ended, and its process ID be another program's by now
                taken = processes.details(parent).created if parent else 0
                return opener if opener.created <= created and (taken <= opener.created or created < taken) else None
            if parent is None or not 0 < processes.details(parent).created <= created:
                return None
            process = parent
        return None

    @staticmethod
    def _family_of(pid: int, running: dict[int, Process], ours: dict[int, Terminal]) -> Terminal | None:
        """The same, when what stood between them has ended: a second .bat that opened it, say. Only until the server
        has come up: from then on it can be a terminal that the server opened for you."""
        process = running.get(pid)
        if process is None or process.name.lower() in HOSTS:
            return None
        above = running.get(process.parent)
        if above and 0 < processes.details(above).created <= processes.details(process).created:
            return None  # its parent runs, and isn't one of ours
        opener = next((t for t in ours.values() if t.family and pid in t.family), None)
        if opener and any(t.up_at is not None and time.time() - t.up_at > IDLE_FOR
                          for t in ours.values() if t.server_id == opener.server_id):
            return None
        return opener

    def server_with(self, pid: int) -> str | None:
        """The server in whose terminal this program runs."""
        with self.lock:
            running = snapshot()
            return next((t.server_id for t in self.items if pid in self._programs(t, running)), None)

    def _tick(self) -> None:
        if self.unsaved:
            self._save()
        if not self.items:
            return
        now = time.monotonic()
        running = snapshot()
        for terminal in list(self.items):
            if terminal not in self.items:  # closed along with an earlier one
                continue
            if terminal.stopped_at is not None and time.time() - terminal.stopped_at >= ERASE_AFTER:
                self._erase(terminal, running)
            elif terminal.was_down and now >= terminal.recheck_at and self._up_again(terminal, now):
                self._close([terminal])
            elif not terminal.alive:
                self._ended(terminal)
            else:
                self._check(terminal, running, now)
        self._check_up(now)

    def _check_up(self, now: float) -> None:
        """Notes which servers have come up, and says so once when one takes long."""
        waiting = [t for t in self.items if t.alive and t.up_at is None and t.stopped_at is None]
        if not waiting:
            return
        ports = listeners()
        for server_id in {t.server_id for t in waiting}:
            own = [t for t in waiting if t.server_id == server_id]
            if any(port in ports for port in range(own[0].port, own[0].port + MOVE_WINDOW + 1)) \
                    and self.server_up(server_id):
                for t in own:
                    t.up_at, t.up_since, t.slow_at = time.time(), now, None
                self._save()
            elif (self.starting(server_id) and all(t.slow_at is None for t in own)
                  and time.time() - min(t.started_at for t in own) >= SLOW_AFTER):
                busy = [t for t in own if t.idle_since is None]
                slow = next((t for t in busy if t.opened), busy[0])
                slow.slow_at = time.time()
                self._save()
                self._notify(f"{slow.name} hasn't started yet",
                             f"Nothing answers on port {slow.port}. Its terminal may say why. Click to open Server Manager.")

    def _up_again(self, terminal: Terminal, now: float) -> bool:
        terminal.recheck_at = now + RECHECK
        return self.server_up(terminal.server_id)

    def _check(self, terminal: Terminal, running: dict[int, Process], now: float) -> None:
        if terminal.pid in running:
            terminal.shell = running[terminal.pid].name.lower() == "cmd.exe"
        if not terminal.shell:
            return  # in use until it ends
        inside = self._programs(terminal, running)
        cpu = terminal.cmd.cpu_time()
        busy, terminal.cpu = cpu != terminal.cpu, cpu
        if any(running[pid].name.lower() != "cmd.exe" for pid in inside):  # a cmd in it can be waiting for a key too
            terminal.idle_since = None
            if terminal.stopped_at is not None:  # someone opened it and started something in it again
                terminal.stopped_at = terminal.exit_code = None
                terminal.was_down = False
                self._save()
            self._note_program(terminal, inside, running)
            return
        if terminal.stopped_at is not None:
            return
        if busy:
            terminal.idle_since = None
            return
        terminal.idle_since = terminal.idle_since or now
        if now - terminal.idle_since < IDLE_FOR or now < terminal.recheck_at:
            return
        self.to_ask.append(terminal)

    def _ask(self) -> None:
        """Whether anything is still attached to the windows where nothing seems to run: a program whose parent has
        ended isn't found by _programs. Not while holding the lock: on a busy PC the answer can take seconds."""
        asked, self.to_ask = self.to_ask, []
        found = consoles_of([t.pid for t in asked], 10.0)
        with self.lock:
            now = time.monotonic()
            running = snapshot()
            for terminal in asked:
                if terminal not in self.items or not terminal.alive or terminal.pid not in found:
                    continue  # closed meanwhile, or no answer: asked again at the next check
                inside = self._programs(terminal, running)
                if any(running[pid].name.lower() != "cmd.exe" for pid in inside):
                    continue  # started again meanwhile
                terminal.recheck_at = now + RECHECK
                if not found[terminal.pid][1] - {terminal.pid, *inside}:
                    self._judge(terminal)

    @staticmethod
    def _note_program(terminal: Terminal, inside: list[int], running: dict[int, Process]) -> None:
        """Remembers the newest program its cmd started, itself or through another cmd: how that one ends counts."""
        cmds = {terminal.pid}
        for pid in inside:  # parents come before what they started
            if running[pid].name.lower() == "cmd.exe" and running[pid].parent in cmds:
                cmds.add(pid)
        newest = max((running[pid] for pid in inside if running[pid].parent in cmds and pid not in cmds),
                     key=lambda p: p.created, default=None)
        if newest and (terminal.program is None or terminal.program.created < newest.created):
            terminal.program = Handle.open(newest.pid, newest.created) or terminal.program

    def _ending(self, terminal: Terminal) -> int | None:
        """The error code it ended with, for a program that ended before it was seen. run_server.cmd puts that of its
        start.bat in the window's title."""
        if terminal.opened:
            return last_exit_code(terminal.pid)
        window = self._windows().get(terminal.pid)
        found = re.search(r"\(error (-?\d+)\)$", window_title(window.console)) if window else None
        return int(found[1]) & 0xFFFFFFFF if found else None

    def _judge(self, terminal: Terminal) -> None:
        """Nothing runs in it any more: close it, or keep it for its error. Exit code 0 alone doesn't mean it went well: a
        program that crashed right after another one ended can be missed. It does once the server has answered."""
        code = terminal.program.exit_code() if terminal.program else None
        up = self.server_up(terminal.server_id)
        others = [t for t in self.items if t.server_id == terminal.server_id and t is not terminal]
        open_ones = sum(t.alive and t.stopped_at is None for t in others)
        if terminal.opened:
            fine = code == CTRL_C or (code == 0 and terminal.up_at) or (code is None and up)
        elif open_ones > (1 if up else 0):
            return  # its start.bat has opened these, and can be waiting for one to end (start /wait)
        elif up:  # the server runs in its other window. An error only if a program here failed after it came up
            fine = (code in (None, 0, CTRL_C) or terminal.up_at is None
                    or terminal.program.ended_at() < terminal.up_at)
        elif any(t.stopped_at is not None for t in others):
            fine = True  # that one has the error
        else:
            fine = code == CTRL_C or (code == 0 and terminal.up_at)
        if fine:
            self._close([terminal])
        else:
            self._error(terminal, code or self._ending(terminal), up)

    def _forget(self, terminal: Terminal) -> None:
        """It has ended by itself. What it opened just before keeps running, and what waited for it goes on."""
        self.items.remove(terminal)
        for other in self.items:
            if other.server_id == terminal.server_id:
                other.idle_since = None
        self._save()

    def _ended(self, terminal: Terminal) -> None:
        """Its window closed by itself."""
        if not terminal.window_gone:
            self.ended.append((time.monotonic() + HIDE_TRIES, terminal))
        if terminal.stopped_at is not None:
            if not terminal.window_gone:  # closed by hand after reading it: nothing more to say about it
                self._forget(terminal)
            return
        code = terminal.cmd.exit_code() if terminal.cmd else None
        if code not in (None, 0, CTRL_C) and not self.server_up(terminal.server_id):
            terminal.window_gone = True
            self._error(terminal, code, up=False)
        else:
            self._forget(terminal)

    def _notify(self, title: str, text: str) -> None:
        threading.Thread(target=notify, args=(title, text, self.page), daemon=True).start()

    def _error(self, terminal: Terminal, code: int | None, up: bool) -> None:
        terminal.stopped_at, terminal.exit_code, terminal.slow_at = time.time(), code, None
        terminal.was_down = not up
        self._save()
        log.warning("%s stopped with an error (exit code %s)", terminal.name, code)
        waits = not code and not terminal.opened  # it may not have failed: its start.bat can be asking something
        self._notify(f"A window of {terminal.name} stopped with an error" if up else
                     f"{terminal.name} stopped, or is waiting for a key" if waits else
                     f"{terminal.name} stopped with an error",
                     "Click to see it in Server Manager." if terminal.window_gone
                     else "Its terminal has the details. Click to open Server Manager.")

    def _erase(self, terminal: Terminal, running: dict[int, Process]) -> None:
        """Its time is up. If its server doesn't run, a start.bat that only waits for it goes too."""
        rest = [] if self.server_up(terminal.server_id) else [
            t for t in self.items if t.server_id == terminal.server_id and t is not terminal and not t.opened
            and all(running[pid].name.lower() in WAITERS for pid in self._programs(t, running))]
        self._close([terminal, *rest])
