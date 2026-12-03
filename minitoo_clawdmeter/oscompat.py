"""The few operating-system services that differ between POSIX and Windows.

Everything else in the package is portable; whatever is not lives here, with
one implementation per family, chosen at CALL time from ``sys.platform`` (so
the Windows code can be exercised on macOS by patching it, see
tests/test_windows.py):

==========================  ============================  ===============================
service                     POSIX (macOS, Linux)          Windows (experimental)
==========================  ============================  ===============================
default_config_dir()        ~/.config/<app>               %APPDATA%\\<app>
try_lock_fd / lock_fd /     fcntl.flock                   msvcrt.locking on one byte far
unlock_fd                                                 past the data, polled when
                                                          blocking
spawn_detached()            posix_spawn(setsid=True)      subprocess, DETACHED_PROCESS |
                                                          CREATE_NEW_PROCESS_GROUP
                                                          (| CREATE_BREAKAWAY_FROM_JOB)
set_deadline() /            SIGALRM                       timer thread + async exception
clear_deadline()                                          (+ hard exit if still stuck)
pid_alive()                 os.kill(pid, 0)               OpenProcess + GetExitCodeProcess
process_table()             (unused: state.py runs ps)    Toolhelp32 snapshot
replace_file /              os.replace / os.unlink /      same, retried while another
remove_file / read_text     open                          process has the file open
windows_paired_devices()    --                            registry (BTHPORT\\...\\Devices)
==========================  ============================  ===============================

The POSIX branches are the code that ran here before this module existed,
moved verbatim: macOS behaviour does not change.

Only os, sys, errno and time are imported at module level: config.py imports
this module on the hook fast path. fcntl, signal, msvcrt, ctypes, threading,
subprocess and winreg are imported inside the functions that need them, so
importing the package never needs a module the platform lacks.
"""

from __future__ import annotations

import errno
import os
import sys
import time

APP_DIR_NAME = "minitoo-clawdmeter"


def is_windows() -> bool:
    return sys.platform == "win32"


# ---------------------------------------------------------------------------
# where our files live
# ---------------------------------------------------------------------------
def default_config_dir() -> str:
    """Config/state folder when MINITOO_CONFIG_DIR is not set."""
    if is_windows():
        base = os.environ.get("APPDATA") or os.path.join(os.path.expanduser("~"), "AppData", "Roaming")
        return os.path.join(base, APP_DIR_NAME)
    return os.path.expanduser("~/.config/" + APP_DIR_NAME)


# ---------------------------------------------------------------------------
# replacing / removing / reading files that other processes may hold open
# ---------------------------------------------------------------------------
# On Windows a file opened by another process (Python opens files without
# FILE_SHARE_DELETE) can be neither replaced nor deleted: os.replace/os.unlink
# fail with PermissionError for as long as the reader keeps it open, and an
# open can fail the same way while the file is being replaced. Readers here
# hold files for microseconds, so a short retry is enough. POSIX never needs it.
SHARING_RETRIES = 20
SHARING_PAUSE_S = 0.025   # 20 x 25 ms: gives up after ~0.5 s


def _retry_sharing(func, *args):
    if not is_windows():
        return func(*args)
    for attempt in range(SHARING_RETRIES):
        try:
            return func(*args)
        except PermissionError:
            if attempt + 1 >= SHARING_RETRIES:
                raise
            time.sleep(SHARING_PAUSE_S)


def replace_file(src: str, dst: str) -> None:
    """os.replace(src, dst); on Windows retried while dst is held open elsewhere."""
    _retry_sharing(os.replace, src, dst)


def remove_file(path: str) -> None:
    """os.unlink(path); on Windows retried while it is held open elsewhere."""
    _retry_sharing(os.unlink, path)


def _read_utf8(path: str) -> str:
    with open(path, encoding="utf-8") as fh:
        return fh.read()


def read_text(path: str) -> str:
    """The whole file as UTF-8 text (never the locale's encoding); on Windows
    retried while the file is being replaced. Raises OSError/ValueError."""
    return _retry_sharing(_read_utf8, path)


# ---------------------------------------------------------------------------
# advisory exclusive locks on an open fd
# ---------------------------------------------------------------------------
# Windows: msvcrt.locking() locks bytes from the current file position. We
# lock one byte far beyond anything written (the retrier writes its PID at
# offset 0, and a lock there would make that unreadable to other processes)
# and put the position back. Like flock, such a lock belongs to the handle, so
# two fds of the same process exclude each other; the OS drops it when the
# handle is closed or the process dies.
WIN_LOCK_OFFSET = 1 << 30
WIN_LOCK_POLL_S = 0.05
# msvcrt.locking(LK_NBLCK) on a byte locked elsewhere fails with EACCES;
# LK_LOCK gives up with EDEADLOCK (== EDEADLK on Windows).
_WIN_LOCK_BUSY = frozenset(e for e in (errno.EACCES, getattr(errno, "EDEADLOCK", None),
                                       getattr(errno, "EDEADLK", None)) if e is not None)


def _win_locking(fd: int, mode: int) -> None:
    import msvcrt
    pos = os.lseek(fd, 0, os.SEEK_CUR)
    os.lseek(fd, WIN_LOCK_OFFSET, os.SEEK_SET)
    try:
        msvcrt.locking(fd, mode, 1)
    finally:
        os.lseek(fd, pos, os.SEEK_SET)


def try_lock_fd(fd: int) -> bool:
    """Take an exclusive lock without waiting: True if taken, False if held
    elsewhere; other failures raise OSError."""
    if is_windows():
        import msvcrt
        try:
            _win_locking(fd, msvcrt.LK_NBLCK)
            return True
        except OSError as exc:
            if exc.errno in _WIN_LOCK_BUSY:
                return False
            raise
    import fcntl
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return True
    except OSError as exc:
        if exc.errno in (errno.EWOULDBLOCK, errno.EAGAIN):
            return False
        raise


def lock_fd(fd: int) -> None:
    """Take an exclusive lock, waiting as long as it takes (a deadline set with
    set_deadline() is what bounds the wait)."""
    if is_windows():
        # msvcrt's own blocking mode gives up after 10 s; poll instead. Between
        # two polls a pending deadline exception can land.
        while not try_lock_fd(fd):
            time.sleep(WIN_LOCK_POLL_S)
        return
    import fcntl
    fcntl.flock(fd, fcntl.LOCK_EX)  # blocks; released by the holder or at its exit


def unlock_fd(fd: int) -> None:
    if is_windows():
        import msvcrt
        try:
            _win_locking(fd, msvcrt.LK_UNLCK)
        except OSError:
            pass  # not locked through this handle; closing it releases anything anyway
        return
    import fcntl
    fcntl.flock(fd, fcntl.LOCK_UN)


# ---------------------------------------------------------------------------
# detached processes
# ---------------------------------------------------------------------------
# Win32 process creation flags (subprocess only defines them on Windows).
DETACHED_PROCESS = 0x00000008           # no console at all: no window, no Ctrl-C from the parent's
CREATE_NEW_PROCESS_GROUP = 0x00000200
CREATE_BREAKAWAY_FROM_JOB = 0x01000000  # survive a job object that kills its members on close


def spawn_detached(argv, env) -> None:
    """Start argv fully detached (stdio on the null device, nothing inherited,
    not waited for) so it outlives the hook that started it."""
    if is_windows():
        import subprocess
        options = dict(env=env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                       stderr=subprocess.DEVNULL, close_fds=True)
        flags = DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP
        try:
            subprocess.Popen(argv, creationflags=flags | CREATE_BREAKAWAY_FROM_JOB, **options)
        except OSError:
            # The job the hook runs in (if any) does not allow breaking away
            # (CreateProcess: access denied): start the sync inside it instead.
            subprocess.Popen(argv, creationflags=flags, **options)
        return
    devnull = os.devnull
    try:
        os.posix_spawn(argv[0], argv, env, setsid=True, file_actions=[
            (os.POSIX_SPAWN_OPEN, 0, devnull, os.O_RDONLY, 0),
            (os.POSIX_SPAWN_OPEN, 1, devnull, os.O_WRONLY, 0),
            (os.POSIX_SPAWN_OPEN, 2, devnull, os.O_WRONLY, 0),
        ])
    except (AttributeError, NotImplementedError, TypeError):
        import subprocess  # slower import; only when posix_spawn(setsid) is unavailable
        subprocess.Popen(argv, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                         stderr=subprocess.DEVNULL, start_new_session=True, close_fds=True)


# ---------------------------------------------------------------------------
# deadlines
# ---------------------------------------------------------------------------
# Windows only: how long a thread may stay stuck after its deadline exception
# was injected before the whole process exits (see set_deadline), and the
# exit status then. _hard_exit is replaced by the tests.
STUCK_GRACE_S = 30.0
STUCK_EXIT_CODE = 124
_hard_exit = os._exit

_win_deadline = None  # the armed _WinDeadline, if any


def set_deadline(seconds: int, exc_type: type, on_stuck=None) -> None:
    """Raise ``exc_type("timed out after <seconds>s")`` in the calling thread
    after ``seconds``, replacing any deadline already set.

    POSIX: SIGALRM (main thread only). The handler raises, which also cuts a
    blocking call short.

    Windows has no SIGALRM: a timer thread injects the exception into the
    thread that set the deadline (PyThreadState_SetAsyncExc). It lands at the
    next Python bytecode, so a blocking call is not interrupted: the exception
    follows as soon as it returns. Everything the Windows path blocks on has
    its own short timeout (socket operations, lock polls, sleeps). Should the
    thread still be stuck STUCK_GRACE_S later, ``on_stuck()`` is called and
    the process exits, so a stuck sync can never hold the device lock (which
    the OS releases at exit) for ever.
    """
    global _win_deadline
    if is_windows():
        clear_deadline()
        _win_deadline = _WinDeadline(seconds, exc_type, on_stuck)
        _win_deadline.start()
        return
    import signal

    def _raise(signum, frame):
        raise exc_type("timed out after %ss" % seconds)

    signal.signal(signal.SIGALRM, _raise)
    signal.alarm(seconds)


def clear_deadline() -> None:
    """Cancel the deadline set by set_deadline() (no-op if there is none)."""
    global _win_deadline
    if is_windows():
        pending, _win_deadline = _win_deadline, None
        if pending is not None:
            pending.cancel()
        return
    import signal
    signal.alarm(0)


def _with_message(exc_type: type, message: str) -> type:
    """A subclass of exc_type whose no-argument instances carry ``message``
    (an async exception is raised by class, without arguments)."""
    class TimedOut(exc_type):  # type: ignore[valid-type, misc]
        def __init__(self, *args):
            super().__init__(*(args or (message,)))

    TimedOut.__name__ = exc_type.__name__
    TimedOut.__qualname__ = exc_type.__qualname__
    TimedOut.__module__ = exc_type.__module__
    return TimedOut


def _async_raise(thread_id: int, exc_type: type) -> int:
    """Schedule exc_type in thread ``thread_id``; returns how many threads got it."""
    import ctypes
    return ctypes.pythonapi.PyThreadState_SetAsyncExc(ctypes.c_ulong(thread_id), ctypes.py_object(exc_type))


class _WinDeadline:
    """One armed deadline: a daemon timer, then a daemon grace timer."""

    def __init__(self, seconds, exc_type, on_stuck):
        import threading
        self.thread_id = threading.get_ident()
        self.exc_type = _with_message(exc_type, "timed out after %ss" % seconds)
        self.on_stuck = on_stuck
        self.lock = threading.Lock()
        self.armed = True
        self.timer = self._timer(seconds, self._fire)
        self.grace = None

    @staticmethod
    def _timer(seconds, func):
        import threading
        timer = threading.Timer(seconds, func)
        timer.daemon = True  # never keeps the process alive
        return timer

    def start(self):
        self.timer.start()

    def _fire(self):
        with self.lock:
            if not self.armed:
                return
            # The grace timer first: if the injection itself fails, the hard
            # exit is still there.
            self.grace = self._timer(STUCK_GRACE_S, self._stuck)
            self.grace.start()
            try:
                _async_raise(self.thread_id, self.exc_type)
            except Exception:  # noqa: BLE001
                pass

    def _stuck(self):
        with self.lock:  # held until exit: a cancel() racing with us waits
            if not self.armed:
                return
            if self.on_stuck is not None:
                try:
                    self.on_stuck()
                except Exception:  # noqa: BLE001 -- we are exiting anyway
                    pass
            _hard_exit(STUCK_EXIT_CODE)

    def cancel(self):
        with self.lock:
            self.armed = False
            timers = (self.timer, self.grace)
        for timer in timers:
            if timer is not None:
                timer.cancel()


# ---------------------------------------------------------------------------
# processes
# ---------------------------------------------------------------------------
# kernel32 values
PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
STILL_ACTIVE = 259
ERROR_INVALID_PARAMETER = 87  # OpenProcess on a PID that does not exist
TH32CS_SNAPPROCESS = 0x00000002


def pid_alive(pid) -> bool:
    """True unless process ``pid`` is known to be gone (when unsure: alive)."""
    if is_windows():
        # Never os.kill() here: on Windows signal 0 is CTRL_C_EVENT, which
        # would send Ctrl-C to that process group.
        return _win_pid_alive(pid)
    try:
        os.kill(int(pid), 0)
    except ProcessLookupError:
        return False
    except (OSError, ValueError, OverflowError):
        return True  # exists but not ours (EPERM), or unknown: assume alive
    return True


def _win_pid_alive(pid) -> bool:
    try:
        pid = int(pid)
        if not 0 < pid <= 0xFFFFFFFF:
            return True
        api = _win_api()
        handle, error = api.open_process(pid)
        if handle is None:
            # No such process -> ERROR_INVALID_PARAMETER. Anything else (access
            # denied for an elevated process...) means it exists or we cannot tell.
            return error != ERROR_INVALID_PARAMETER
        try:
            code = api.exit_code(handle)
        finally:
            api.close_handle(handle)
        # STILL_ACTIVE is also a possible (rare) exit code: then "alive" is the
        # safe mistake, a session is never dropped because of it.
        return code is None or code == STILL_ACTIVE
    except Exception:  # noqa: BLE001 -- ctypes trouble must never drop a session
        return True


def process_table() -> dict:
    """Windows: {pid: (parent pid, executable name lowercased without .exe)}
    for every process, from one Toolhelp snapshot; {} if unavailable."""
    try:
        entries = _win_api().processes()
    except Exception:  # noqa: BLE001 -- the caller then records no owner (stale_hours only)
        return {}
    table = {}
    for pid, ppid, name in entries:
        name = str(name).replace("\\", "/").rsplit("/", 1)[-1].strip().lower()
        if name.endswith(".exe"):
            name = name[:-4]
        table[int(pid)] = (int(ppid), name)
    return table


def _processentry32w():
    """ctypes layout of PROCESSENTRY32W (tlhelp32.h). Fixed-size types only, so
    it is the same on every 64-bit platform (568 bytes) and testable here."""
    import ctypes

    class PROCESSENTRY32W(ctypes.Structure):
        _fields_ = [
            ("dwSize", ctypes.c_uint32),
            ("cntUsage", ctypes.c_uint32),
            ("th32ProcessID", ctypes.c_uint32),
            ("th32DefaultHeapID", ctypes.c_size_t),   # ULONG_PTR
            ("th32ModuleID", ctypes.c_uint32),
            ("cntThreads", ctypes.c_uint32),
            ("th32ParentProcessID", ctypes.c_uint32),
            ("pcPriClassBase", ctypes.c_int32),
            ("dwFlags", ctypes.c_uint32),
            ("szExeFile", ctypes.c_uint16 * 260),     # WCHAR[MAX_PATH], UTF-16LE
        ]
    return PROCESSENTRY32W


def _utf16_name(chars) -> str:
    """A NUL-terminated WCHAR array -> str."""
    return bytes(chars).decode("utf-16-le", "replace").split("\x00", 1)[0]


class _WinApi:
    """The kernel32 calls used above, through ctypes. Windows only; tests
    replace it (via _win_api) with a fake."""

    def __init__(self):
        import ctypes
        self.ctypes = ctypes
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)  # AttributeError off Windows
        handle, dword, boolean = ctypes.c_void_p, ctypes.c_uint32, ctypes.c_int
        self.entry_type = _processentry32w()
        for name, args, result in (
            ("OpenProcess", (dword, boolean, dword), handle),
            ("GetExitCodeProcess", (handle, ctypes.POINTER(dword)), boolean),
            ("CloseHandle", (handle,), boolean),
            ("CreateToolhelp32Snapshot", (dword, dword), handle),
            ("Process32FirstW", (handle, ctypes.POINTER(self.entry_type)), boolean),
            ("Process32NextW", (handle, ctypes.POINTER(self.entry_type)), boolean),
        ):
            func = getattr(k32, name)
            func.argtypes, func.restype = args, result
        self.k32 = k32
        self.invalid_handle = ctypes.c_void_p(-1).value

    def open_process(self, pid):
        """(handle, 0) or (None, GetLastError())."""
        handle = self.k32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        if handle:
            return handle, 0
        return None, self.ctypes.get_last_error()

    def exit_code(self, handle):
        code = self.ctypes.c_uint32()
        if not self.k32.GetExitCodeProcess(handle, self.ctypes.byref(code)):
            return None
        return code.value

    def close_handle(self, handle):
        self.k32.CloseHandle(handle)

    def processes(self):
        """[(pid, parent pid, exe name)] of every process."""
        snap = self.k32.CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS, 0)
        if not snap or snap == self.invalid_handle:
            return []
        out = []
        try:
            entry = self.entry_type()
            entry.dwSize = self.ctypes.sizeof(entry)
            ok = self.k32.Process32FirstW(snap, self.ctypes.byref(entry))
            while ok:
                out.append((entry.th32ProcessID, entry.th32ParentProcessID, _utf16_name(entry.szExeFile)))
                ok = self.k32.Process32NextW(snap, self.ctypes.byref(entry))
        finally:
            self.k32.CloseHandle(snap)
        return out


_winapi_instance = None


def _win_api():
    global _winapi_instance
    if _winapi_instance is None:
        _winapi_instance = _WinApi()
    return _winapi_instance


# ---------------------------------------------------------------------------
# Windows: paired Bluetooth devices
# ---------------------------------------------------------------------------
# One subkey per paired Bluetooth Classic device, named after its address
# ("a1b2c3d4e5f6"); its "Name" value is the device name as UTF-8 bytes,
# NUL-terminated (REG_BINARY). Readable without administrator rights.
# platforms.Windows turns these into the devices `setup` and `list-devices` show.
BTHPORT_DEVICES_KEY = r"SYSTEM\CurrentControlSet\Services\BTHPORT\Parameters\Devices"


def _registry_name(value) -> str:
    if isinstance(value, (bytes, bytearray)):
        return bytes(value).split(b"\x00", 1)[0].decode("utf-8", "replace").strip()
    if isinstance(value, str):
        return value.split("\x00", 1)[0].strip()
    return ""


def windows_paired_devices(reg=None) -> list:
    """[(name, "AA-BB-CC-DD-EE-FF", None)] of the paired Bluetooth Classic
    devices (connection state unknown: None). ``reg`` replaces winreg (tests).
    Raises OSError if the registry key cannot be read."""
    from .config import normalize_mac  # not at module level: config imports this module
    if reg is None:
        import winreg as reg
    devices = []
    with reg.OpenKey(reg.HKEY_LOCAL_MACHINE, BTHPORT_DEVICES_KEY) as root:
        index = 0
        while True:
            try:
                sub = reg.EnumKey(root, index)
            except OSError:  # no more subkeys
                break
            index += 1
            try:
                mac = normalize_mac(sub)
            except ValueError:  # not a device address
                continue
            name = ""
            try:
                with reg.OpenKey(root, sub) as key:
                    name = _registry_name(reg.QueryValueEx(key, "Name")[0])
            except OSError:
                pass
            devices.append((name or "(no name)", mac, None))
    return devices
