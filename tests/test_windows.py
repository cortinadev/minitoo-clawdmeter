"""Windows support, simulated (no Windows machine, no Bluetooth, no network).

sys.platform is patched to "win32" and what only exists on Windows is faked:
msvcrt (byte-range locks with LockFile's semantics), winreg (the paired
devices key), kernel32 (through oscompat._win_api), subprocess.Popen and the
socket module. `fcntl` is made unimportable while simulating, so any POSIX-only
call left on a Windows path fails loudly.

What a simulation cannot prove (real Winsock Bluetooth, real job objects,
real cmd.exe / Git Bash parsing...) is listed in the README, Windows section.

Run: python3 -m unittest discover -s tests
"""

import ast
import contextlib
import ctypes
import errno
import io
import json
import os
import shlex
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import zipfile
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from minitoo_clawdmeter import (cli, config, hooks, launch, oscompat, platforms, protocol, state,  # noqa: E402
                                sync, transport, usage)
from minitoo_clawdmeter.device import MiniToo  # noqa: E402
from minitoo_clawdmeter.transport import TransportError, WindowsRfcommTransport  # noqa: E402

import test_transport as fakes  # noqa: E402  (FakeMiniToo, volume_frame)

LAUNCHER = os.path.join(ROOT, "minitoo-clawdmeter")
WIN_PYTHON = r"C:\Program Files\Python312\python.exe"
REAL_PLATFORM = sys.platform
_MISSING = object()
# captured before any test replaces them
_REAL_SPAWN_SYNC = sync.spawn_sync
_REAL_SPAWN_RETRIER = sync.spawn_retrier


# ---------------------------------------------------------------------------
# fakes
# ---------------------------------------------------------------------------
class FakeMsvcrt:
    """msvcrt.locking() with Windows' LockFile semantics: an exclusive byte
    range belongs to one handle (fd); another fd, even of this process, fails
    with EACCES; unlocking a range the fd does not hold fails too."""

    LK_UNLCK, LK_LOCK, LK_NBLCK, LK_RLCK, LK_NBRLCK = 0, 1, 2, 3, 4

    def __init__(self):
        self.held = {}      # (dev, ino, offset) -> fd
        self.calls = []     # (mode, offset, nbytes)
        self.mutex = threading.Lock()

    def locking(self, fd, mode, nbytes):
        offset = os.lseek(fd, 0, os.SEEK_CUR)
        st = os.fstat(fd)
        key = (st.st_dev, st.st_ino, offset)
        with self.mutex:
            self.calls.append((mode, offset, nbytes))
            if mode in (self.LK_LOCK, self.LK_NBLCK):
                if key in self.held:
                    raise PermissionError(errno.EACCES, "Permission denied")
                self.held[key] = fd
            elif mode == self.LK_UNLCK:
                if self.held.get(key) != fd:
                    raise PermissionError(errno.EACCES, "Permission denied")
                del self.held[key]
            else:
                raise AssertionError("unexpected locking mode %r" % mode)


class FakeWinApi:
    """Stands in for oscompat._WinApi (kernel32 through ctypes)."""

    def __init__(self, exit_codes=None, open_errors=None, processes=None):
        self.exit_codes = exit_codes or {}    # pid -> exit code (None: query fails)
        self.open_errors = open_errors or {}  # pid -> GetLastError()
        self.procs = processes or []
        self.opened, self.closed = [], []

    def open_process(self, pid):
        if pid in self.open_errors:
            return None, self.open_errors[pid]
        if pid not in self.exit_codes:
            return None, oscompat.ERROR_INVALID_PARAMETER
        handle = 10000 + pid
        self.opened.append(handle)
        return handle, 0

    def exit_code(self, handle):
        return self.exit_codes[handle - 10000]

    def close_handle(self, handle):
        self.closed.append(handle)

    def processes(self):
        return list(self.procs)


class FakeWinreg:
    """Just enough of winreg for BTHPORT\\Parameters\\Devices."""

    HKEY_LOCAL_MACHINE = "HKLM"

    class Key:
        def __init__(self, name):
            self.name = name

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    def __init__(self, devices, denied=False):
        self.devices = devices  # subkey -> Name value (None: no Name)
        self.denied = denied

    def OpenKey(self, parent, sub):  # noqa: N802 -- winreg's names
        if parent == self.HKEY_LOCAL_MACHINE:
            if self.denied:
                raise PermissionError(13, "Access is denied")
            assert sub == oscompat.BTHPORT_DEVICES_KEY, sub
            return self.Key(None)
        if sub not in self.devices:
            raise FileNotFoundError(2, "The system cannot find the file specified")
        return self.Key(sub)

    def EnumKey(self, key, index):  # noqa: N802
        names = list(self.devices)
        if index >= len(names):
            raise OSError(259, "No more data is available")
        return names[index]

    def QueryValueEx(self, key, name):  # noqa: N802
        value = self.devices.get(key.name)
        if value is None:
            raise FileNotFoundError(2, "The system cannot find the file specified")
        return value, 3  # REG_BINARY


class Boom(BaseException):
    pass


def cancel_windows_deadline():
    """Never let a simulated deadline outlive its test (it would hit another)."""
    pending, oscompat._win_deadline = oscompat._win_deadline, None
    if pending is not None:
        pending.cancel()


# ---------------------------------------------------------------------------
# base case: temp dirs + simulated Windows
# ---------------------------------------------------------------------------
class TempCase(unittest.TestCase):
    def setUp(self):
        self.addCleanup(cancel_windows_deadline)
        self.tmp = tempfile.mkdtemp(prefix="minitoo-win-")
        saved = {k: v for k, v in os.environ.items() if k.startswith("MINITOO_")}
        for key in saved:
            del os.environ[key]

        def restore_env():
            for key in [k for k in os.environ if k.startswith("MINITOO_")]:
                del os.environ[key]
            os.environ.update(saved)
        self.addCleanup(restore_env)
        self.addCleanup(shutil.rmtree, self.tmp, True)
        os.environ["MINITOO_CONFIG_DIR"] = os.path.join(self.tmp, "cfg")
        os.environ["MINITOO_CLAUDE_SETTINGS"] = os.path.join(self.tmp, "claude", "settings.json")
        os.environ["MINITOO_USAGE"] = "0"

    def patch(self, *args, **kwargs):
        p = mock.patch.object(*args, **kwargs)
        value = p.start()
        self.addCleanup(p.stop)
        return value

    def set_module(self, name, value):
        """sys.modules[name] = value for this test (None makes `import name` fail).
        Not mock.patch.dict: restoring the whole of sys.modules would drop
        modules first imported during the test."""
        old = sys.modules.get(name, _MISSING)
        sys.modules[name] = value

        def restore():
            if old is _MISSING:
                sys.modules.pop(name, None)
            else:
                sys.modules[name] = old
        self.addCleanup(restore)

    def run_cli(self, *argv, stdin=None):
        out, err = io.StringIO(), io.StringIO()
        code = 0
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            with mock.patch.object(sys, "stdin", stdin or io.StringIO("")):
                try:
                    cli.main(list(argv))
                except SystemExit as exc:
                    code = exc.code if isinstance(exc.code, int) else (0 if exc.code is None else 1)
        return code, out.getvalue(), err.getvalue()


class WindowsCase(TempCase):
    """sys.platform == "win32", a fake msvcrt, and no fcntl."""

    def setUp(self):
        super().setUp()
        self.msvcrt = FakeMsvcrt()
        self.set_module("msvcrt", self.msvcrt)
        self.set_module("fcntl", None)
        self.patch(sys, "platform", "win32")
        self.spawned = []
        self.patch(sync, "spawn_sync", lambda: self.spawned.append("sync"))
        self.patch(sync, "spawn_retrier", lambda: self.spawned.append("retrier") or True)
        self.patch(state, "owner_pid_finder", lambda: 0)

    def lock_path(self, name):
        return config.data_path(name)


# ---------------------------------------------------------------------------
# platform selection and directories
# ---------------------------------------------------------------------------
class PlatformTest(TempCase):
    def test_is_windows_follows_sys_platform(self):
        for platform, expected in (("win32", True), ("darwin", False), ("linux", False), ("cygwin", False)):
            with mock.patch.object(sys, "platform", platform):
                self.assertIs(oscompat.is_windows(), expected, platform)

    def test_config_dir_on_windows_is_appdata(self):
        del os.environ["MINITOO_CONFIG_DIR"]
        appdata = r"C:\Users\someone\AppData\Roaming"
        with mock.patch.object(sys, "platform", "win32"), mock.patch.dict(os.environ, {"APPDATA": appdata}):
            self.assertEqual(config.config_dir(), os.path.join(appdata, "minitoo-clawdmeter"))
            self.assertEqual(config.config_path(), os.path.join(appdata, "minitoo-clawdmeter", "config.json"))
        env = {k: v for k, v in os.environ.items() if k != "APPDATA"}
        with mock.patch.object(sys, "platform", "win32"), mock.patch.dict(os.environ, env, clear=True):
            self.assertEqual(config.config_dir(), os.path.join(
                os.path.expanduser("~"), "AppData", "Roaming", "minitoo-clawdmeter"))
        # MINITOO_CONFIG_DIR still wins
        with mock.patch.object(sys, "platform", "win32"), \
                mock.patch.dict(os.environ, {"APPDATA": appdata, "MINITOO_CONFIG_DIR": self.tmp}):
            self.assertEqual(config.config_dir(), self.tmp)

    def test_config_dir_elsewhere_is_unchanged(self):
        del os.environ["MINITOO_CONFIG_DIR"]
        for platform in ("darwin", "linux"):
            with mock.patch.object(sys, "platform", platform), mock.patch.dict(os.environ, {"APPDATA": "C:\\x"}):
                self.assertEqual(config.config_dir(), os.path.expanduser("~/.config/minitoo-clawdmeter"))

    def test_default_transport(self):
        with mock.patch.object(sys, "platform", "darwin"):
            self.assertEqual(config.load()["transport"], "macos")
        with mock.patch.object(sys, "platform", "win32"):
            self.assertEqual(config.default_transport(), "windows")
            self.assertEqual(config.load()["transport"], "windows")
            saved = config.save(mac="AA-BB-CC-DD-EE-FF")
            self.assertEqual(saved["transport"], "windows")
            with open(config.config_path(), encoding="utf-8") as fh:
                self.assertEqual(json.load(fh)["transport"], "windows")
        self.assertIn("windows", config.TRANSPORTS)

    def test_claude_files_are_under_the_user_profile(self):
        """%USERPROFILE%\\.claude\\... on Windows: expanduser("~") is USERPROFILE there."""
        self.assertEqual(usage.CREDENTIALS_FILE, os.path.join(os.path.expanduser("~"), ".claude", ".credentials.json"))
        del os.environ["MINITOO_CLAUDE_SETTINGS"]
        self.assertEqual(hooks.settings_path(), os.path.join(os.path.expanduser("~"), ".claude", "settings.json"))
        # identical to what the POSIX code computed before
        self.assertEqual(usage.CREDENTIALS_FILE, os.path.expanduser("~/.claude/.credentials.json"))
        self.assertEqual(hooks.settings_path(), os.path.expanduser("~/.claude/settings.json"))


# ---------------------------------------------------------------------------
# locks (msvcrt)
# ---------------------------------------------------------------------------
class WindowsLockTest(WindowsCase):
    def test_try_lock_excludes_other_handles_and_releases(self):
        fd = sync.try_lock(sync.QUEUE_LOCK)
        self.assertIsNotNone(fd)
        try:
            self.assertIsNone(sync.try_lock(sync.QUEUE_LOCK))      # a second handle, same process
            self.assertFalse(sync.lock_free(sync.QUEUE_LOCK))
            self.assertFalse(sync.queue_probe_free())
        finally:
            sync.release(fd)
        self.assertTrue(sync.lock_free(sync.QUEUE_LOCK))
        self.assertEqual(self.msvcrt.held, {})
        # only non-blocking locks and unlocks, always one byte at the far offset
        modes = {mode for mode, _, _ in self.msvcrt.calls}
        self.assertLessEqual(modes, {FakeMsvcrt.LK_NBLCK, FakeMsvcrt.LK_UNLCK})
        self.assertEqual({(off, n) for _, off, n in self.msvcrt.calls}, {(oscompat.WIN_LOCK_OFFSET, 1)})

    def test_position_is_restored_so_the_retrier_pid_lands_at_offset_0(self):
        fd = sync.try_lock(sync.RETRY_LOCK)
        try:
            self.assertEqual(os.lseek(fd, 0, os.SEEK_CUR), 0)
            os.ftruncate(fd, 0)
            os.write(fd, b"4242")                       # what run_retrier does
        finally:
            sync.release(fd)
        with open(self.lock_path(sync.RETRY_LOCK), "rb") as fh:
            self.assertEqual(fh.read(), b"4242")       # not written 1 GiB further

    def test_retrier_holds_its_lock_and_writes_its_pid(self):
        seen = []

        def sleep(_):
            seen.append(sync.lock_free(sync.RETRY_LOCK))
            with open(self.lock_path(sync.RETRY_LOCK), "rb") as fh:
                seen.append(fh.read())
        result = sync.run_retrier(schedule=(0,), sleep=sleep)
        self.assertEqual(result["action"], "resolved")  # nothing had failed
        self.assertEqual(seen, [False, str(os.getpid()).encode()])
        self.assertTrue(sync.lock_free(sync.RETRY_LOCK))

    def test_device_lock_waits_by_polling(self):
        holder = sync.try_lock(sync.DEVICE_LOCK)
        waited, entered = [], threading.Event()

        def worker():
            with sync.device_lock(on_wait=lambda: waited.append(1)):
                entered.set()
        thread = threading.Thread(target=worker)
        thread.start()
        try:
            time.sleep(0.3)
            self.assertFalse(entered.is_set(), "device_lock must wait while another handle holds it")
            self.assertEqual(waited, [1])
        finally:
            sync.release(holder)
        thread.join(5)
        self.assertTrue(entered.is_set())
        self.assertFalse(thread.is_alive())
        polls = sum(1 for mode, _, _ in self.msvcrt.calls if mode == FakeMsvcrt.LK_NBLCK)
        self.assertGreater(polls, 3)
        self.assertEqual(self.msvcrt.held, {})

    def test_busy_errnos_and_real_errors(self):
        fd = os.open(os.path.join(self.tmp, "x.lock"), os.O_RDWR | os.O_CREAT)
        self.addCleanup(os.close, fd)
        for code in (errno.EACCES, errno.EDEADLK):
            with mock.patch.object(self.msvcrt, "locking", side_effect=OSError(code, "busy")):
                self.assertFalse(oscompat.try_lock_fd(fd), code)
        with mock.patch.object(self.msvcrt, "locking", side_effect=OSError(errno.EBADF, "bad fd")):
            with self.assertRaises(OSError):
                oscompat.try_lock_fd(fd)
        # sync.try_lock closes its fd before re-raising
        opened = []
        real_open = os.open

        def tracking_open(*a, **kw):
            opened.append(real_open(*a, **kw))
            return opened[-1]
        with mock.patch.object(self.msvcrt, "locking", side_effect=OSError(errno.EBADF, "bad fd")), \
                mock.patch.object(sync.os, "open", tracking_open):
            with self.assertRaises(OSError):
                sync.try_lock(sync.QUEUE_LOCK)
        with self.assertRaises(OSError):
            os.fstat(opened[0])                          # closed
        # unlocking something not locked is not an error (closing releases anyway)
        oscompat.unlock_fd(fd)

    def test_sync_with_the_queue_and_device_locks(self):
        """A whole hook -> sync round on the simulated platform."""
        os.environ["MINITOO_MAC"] = "AA-BB-CC-DD-EE-FF"
        sent = []

        class Dev:
            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

            def show_frames(self, frames, frame_ms=500):
                sent.append(len(frames))
                return {"ok": True, "payload_bytes": 1, "elapsed_s": 0.0}

        self.assertEqual(sync.handle_hook_payload({"session_id": "w1", "hook_event_name": "UserPromptSubmit"},
                                                  spawn=lambda: self.spawned.append("hook")), "state")
        held = sync.try_lock(sync.QUEUE_LOCK)
        try:
            r = sync.run_sync(debounce=0, renderer=lambda s: (["f"], 500), device_factory=lambda c: Dev())
            self.assertEqual(r["action"], "queued-elsewhere")
        finally:
            sync.release(held)
        r = sync.run_sync(debounce=0, renderer=lambda s: (["f"], 500), device_factory=lambda c: Dev())
        self.assertEqual(r["action"], "sent")
        self.assertEqual(sent, [1])
        self.assertEqual(sync.read_sync_state()["scene"]["state"], "working")
        self.assertEqual(self.msvcrt.held, {})


# ---------------------------------------------------------------------------
# detached processes
# ---------------------------------------------------------------------------
class WindowsSpawnTest(WindowsCase):
    FLAGS = oscompat.DETACHED_PROCESS | oscompat.CREATE_NEW_PROCESS_GROUP

    def setUp(self):
        super().setUp()
        self.patch(os, "posix_spawn", side_effect=AssertionError("posix_spawn on Windows"))

    def test_win32_constants(self):
        self.assertEqual((oscompat.DETACHED_PROCESS, oscompat.CREATE_NEW_PROCESS_GROUP,
                          oscompat.CREATE_BREAKAWAY_FROM_JOB), (0x8, 0x200, 0x1000000))
        for name in ("DETACHED_PROCESS", "CREATE_NEW_PROCESS_GROUP", "CREATE_BREAKAWAY_FROM_JOB"):
            if hasattr(subprocess, name):  # only on a real Windows
                self.assertEqual(getattr(subprocess, name), getattr(oscompat, name))

    def test_detached_windowless_and_out_of_the_job(self):
        env = {"MINITOO_CONFIG_DIR": "x"}
        with mock.patch.object(subprocess, "Popen") as popen:
            sync._spawn_detached([sys.executable, LAUNCHER, "sync"], env)
        popen.assert_called_once()
        args, kwargs = popen.call_args
        self.assertEqual(args[0], [sys.executable, LAUNCHER, "sync"])
        self.assertEqual(kwargs["creationflags"], self.FLAGS | oscompat.CREATE_BREAKAWAY_FROM_JOB)
        for stream in ("stdin", "stdout", "stderr"):
            self.assertEqual(kwargs[stream], subprocess.DEVNULL, stream)
        self.assertTrue(kwargs["close_fds"])  # Claude Code's pipes are not inherited
        self.assertIs(kwargs["env"], env)
        self.assertNotIn("start_new_session", kwargs)  # POSIX-only

    def test_job_without_breakaway_falls_back(self):
        calls = []

        def popen(argv, **kwargs):
            calls.append(kwargs["creationflags"])
            if kwargs["creationflags"] & oscompat.CREATE_BREAKAWAY_FROM_JOB:
                raise PermissionError(13, "Access is denied")
            return mock.Mock()
        with mock.patch.object(subprocess, "Popen", popen):
            sync._spawn_detached([sys.executable, "x"], {})
        self.assertEqual(calls, [self.FLAGS | oscompat.CREATE_BREAKAWAY_FROM_JOB, self.FLAGS])

    def test_spawn_sync_and_retrier_commands(self):
        with mock.patch.object(subprocess, "Popen") as popen:
            _REAL_SPAWN_SYNC()
            self.assertTrue(_REAL_SPAWN_RETRIER())       # the retry lock is free (fake msvcrt)
        self.assertEqual([c[0][0] for c in popen.call_args_list],
                         [[sys.executable, LAUNCHER, "sync"], [sys.executable, LAUNCHER, "sync", "--retry"]])
        held = sync.try_lock(sync.RETRY_LOCK)
        try:
            with mock.patch.object(subprocess, "Popen") as popen:
                self.assertFalse(_REAL_SPAWN_RETRIER())  # one pending retrier at most
            popen.assert_not_called()
        finally:
            sync.release(held)

    def test_missing_interpreter_is_an_error(self):
        with mock.patch.object(sys, "executable", ""), mock.patch.object(subprocess, "Popen") as popen:
            with self.assertRaises(RuntimeError):
                sync._spawn_detached(["", "x"], {})
        popen.assert_not_called()


# ---------------------------------------------------------------------------
# deadlines (timer thread + async exception, run for real here)
# ---------------------------------------------------------------------------
class WindowsDeadlineTest(WindowsCase):
    def setUp(self):
        super().setUp()
        self.patch(signal, "alarm", side_effect=AssertionError("SIGALRM on Windows"))
        self.patch(signal, "signal", side_effect=AssertionError("SIGALRM on Windows"))

    @staticmethod
    def busy(seconds):
        """Python-level work: an async exception lands between two sleeps."""
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            time.sleep(0.01)

    def test_deadline_raises_in_the_calling_thread(self):
        t0 = time.monotonic()
        with self.assertRaises(Boom) as ctx:
            oscompat.set_deadline(1, Boom)
            self.busy(10)
        elapsed = time.monotonic() - t0
        oscompat.clear_deadline()
        self.assertGreaterEqual(elapsed, 0.9)
        self.assertLess(elapsed, 4)
        self.assertEqual(str(ctx.exception), "timed out after 1s")
        self.assertIsInstance(ctx.exception, Boom)
        self.assertEqual(type(ctx.exception).__name__, "Boom")

    def test_cleared_deadline_never_fires(self):
        oscompat.set_deadline(1, Boom)
        oscompat.clear_deadline()
        self.busy(1.5)  # would raise Boom if the timer were still armed
        oscompat.clear_deadline()  # idempotent

    def test_rearming_replaces_the_previous_deadline(self):
        t0 = time.monotonic()
        with self.assertRaises(Boom):
            oscompat.set_deadline(1, Boom)
            self.busy(0.6)
            oscompat.set_deadline(1, Boom)  # like each sync round re-arming WORK_DEADLINE_S
            self.busy(10)
        oscompat.clear_deadline()
        self.assertGreater(time.monotonic() - t0, 1.4)

    def test_still_stuck_after_the_grace_exits_the_process(self):
        exits, stuck = [], []
        self.patch(oscompat, "STUCK_GRACE_S", 0.3)
        self.patch(oscompat, "_hard_exit", exits.append)
        with self.assertRaises(Boom):
            oscompat.set_deadline(1, Boom, on_stuck=lambda: stuck.append(1))
            self.busy(10)
        self.busy(0.8)  # "stuck": the deadline is never cleared
        self.assertEqual((stuck, exits), ([1], [oscompat.STUCK_EXIT_CODE]))
        # cleared in time: no exit
        exits.clear()
        with self.assertRaises(Boom):
            oscompat.set_deadline(1, Boom, on_stuck=lambda: stuck.append(2))
            self.busy(10)
        oscompat.clear_deadline()
        self.busy(0.6)
        self.assertEqual(exits, [])

    def test_sync_deadline_records_the_failure_and_frees_the_device(self):
        os.environ["MINITOO_MAC"] = "AA-BB-CC-DD-EE-FF"
        busy, closed = self.busy, []

        class Hung:
            def __enter__(self):
                return self

            def __exit__(self, *exc):
                closed.append(1)
                return False

            def show_frames(self, frames, frame_ms=500):
                busy(10)  # stuck in a transport that keeps running Python code

        state.apply_event({"session_id": "a", "hook_event_name": "UserPromptSubmit"})
        self.patch(sync, "WORK_DEADLINE_S", 1)
        t0 = time.monotonic()
        r = sync.run_sync(debounce=0, renderer=lambda s: (["f"], 500), device_factory=lambda c: Hung(),
                          use_alarm=True, schedule_retry=True)
        self.assertLess(time.monotonic() - t0, 5)
        self.assertEqual(r["action"], "failed")
        self.assertIn("timed out after 1s", r["error"])
        self.assertIn("timed out", sync.read_sync_state()["error"])
        self.assertEqual(closed, [1])
        self.assertEqual(self.spawned, ["retrier"])
        self.assertTrue(sync.lock_free(sync.DEVICE_LOCK))
        self.assertIsNone(oscompat._win_deadline)  # cleared by run_sync
        self.busy(1.2)                             # and nothing fires later

    def test_lock_wait_deadline(self):
        """A sync that never gets the device lock gives up at LOCK_WAIT_MAX_S."""
        os.environ["MINITOO_MAC"] = "AA-BB-CC-DD-EE-FF"
        state.apply_event({"session_id": "a", "hook_event_name": "UserPromptSubmit"})
        holder = sync.try_lock(sync.DEVICE_LOCK)
        self.addCleanup(sync.release, holder)
        self.patch(sync, "LOCK_WAIT_MAX_S", 1)
        t0 = time.monotonic()
        r = sync.run_sync(debounce=0, renderer=lambda s: (["f"], 500), device_factory=None, use_alarm=True)
        self.assertLess(time.monotonic() - t0, 4)
        self.assertEqual(r["action"], "failed")
        self.assertIn("waiting for the device lock", r["error"])
        self.assertTrue(sync.lock_free(sync.QUEUE_LOCK))


# ---------------------------------------------------------------------------
# processes: alive? owner?
# ---------------------------------------------------------------------------
class WindowsProcessTest(WindowsCase):
    def setUp(self):
        super().setUp()
        self.patch(os, "kill", side_effect=AssertionError("os.kill(pid, 0) is CTRL_C_EVENT on Windows"))

    def use_api(self, api):
        self.patch(oscompat, "_win_api", lambda: api)
        return api

    def test_pid_alive(self):
        api = self.use_api(FakeWinApi(exit_codes={100: oscompat.STILL_ACTIVE, 200: 0, 300: None},
                                      open_errors={400: 5}))
        self.assertTrue(state.pid_alive(100))        # running
        self.assertFalse(state.pid_alive(200))       # exited
        self.assertTrue(state.pid_alive(300))        # exit code unreadable: assume alive
        self.assertTrue(state.pid_alive(400))        # access denied: it exists
        self.assertFalse(state.pid_alive(500))       # no such process (ERROR_INVALID_PARAMETER)
        self.assertTrue(state.pid_alive("junk"))     # unknown: alive
        self.assertTrue(state.pid_alive(0))
        self.assertEqual(sorted(api.opened), sorted(api.closed))  # every handle closed

    def test_ctypes_trouble_never_drops_a_session(self):
        def broken():
            raise AttributeError("module 'ctypes' has no attribute 'WinDLL'")  # what macOS says
        self.patch(oscompat, "_win_api", broken)
        self.assertTrue(state.pid_alive(1234))
        self.assertEqual(oscompat.process_table(), {})
        self.assertEqual(state.find_owner_pid(start=1234), 0)

    def test_real_win_api_is_unavailable_here(self):
        """The real ctypes glue cannot load off Windows: callers degrade safely."""
        if hasattr(ctypes, "WinDLL"):
            self.skipTest("real Windows: the glue is exercised by WindowsRealApiTest")
        self.patch(oscompat, "_winapi_instance", None)
        self.assertTrue(state.pid_alive(4242))
        self.assertEqual(oscompat.process_table(), {})

    def test_dead_owner_drops_the_session_on_windows(self):
        api = self.use_api(FakeWinApi(exit_codes={700: 1, 800: oscompat.STILL_ACTIVE}))
        now = time.time()
        with mock.patch.object(state, "owner_pid_finder", lambda: 700):
            state.apply_event({"session_id": "gone", "hook_event_name": "Stop"}, now=now - 3600)
        with mock.patch.object(state, "owner_pid_finder", lambda: 800):
            state.apply_event({"session_id": "here", "hook_event_name": "Stop"}, now=now - 3600)
        live, stale = state.load_sessions(config.load(), now=now)
        self.assertEqual([s["session_id"] for s in live], ["here"])
        self.assertEqual([(s["session_id"], s.get("dead")) for s in stale], [("gone", True)])
        self.assertTrue(api.opened)

    PROCESSES = [
        (4, 0, "System"),
        (400, 4, "explorer.exe"),
        (500, 400, "Claude.EXE"),          # native Claude Code
        (600, 500, "bash.exe"),            # Git\bin\bash.exe ...
        (700, 600, "bash.exe"),            # ... starts usr\bin\bash.exe
        (800, 700, "python.exe"),          # a venv's python.exe starts ...
        (900, 800, "python.exe"),          # ... the real interpreter: the hook
        (510, 400, "node.exe"),            # npm-installed Claude Code
        (610, 510, "cmd.exe"),
        (910, 610, "py.exe"),
        (620, 400, "WindowsTerminal.exe"),
        (720, 620, "pwsh.exe"),
        (920, 720, "python.exe"),          # run by hand from a terminal
    ]

    def test_process_table(self):
        self.use_api(FakeWinApi(processes=self.PROCESSES))
        table = oscompat.process_table()
        self.assertEqual(table[500], (400, "claude"))
        self.assertEqual(table[700], (600, "bash"))
        self.assertEqual(table[4], (0, "system"))

    def test_owner_walks_past_windows_wrappers(self):
        self.use_api(FakeWinApi(processes=self.PROCESSES))
        self.assertEqual(state.find_owner_pid(start=800), 500)
        self.assertEqual(state.find_owner_pid(start=610), 510)
        self.assertEqual(state.find_owner_pid(start=720), 0)   # a terminal is not Claude Code
        self.assertEqual(state.find_owner_pid(start=999), 0)   # unknown pid
        with mock.patch.object(os, "getppid", return_value=800):
            self.assertEqual(state.find_owner_pid(), 500)      # default start: our parent

    def test_windows_wrapper_names_do_not_change_posix(self):
        table = {300: (200, "cmd"), 200: (100, "claude")}
        with mock.patch.object(sys, "platform", "darwin"):
            self.assertEqual(state.find_owner_pid(start=300, lookup=table.get), 0)
        self.assertEqual(state.find_owner_pid(start=300, lookup=table.get), 200)

    def test_processentry32w_layout(self):
        entry_type = oscompat._processentry32w()
        if ctypes.sizeof(ctypes.c_void_p) == 8:
            self.assertEqual(ctypes.sizeof(entry_type), 568)  # sizeof(PROCESSENTRY32W) on x64
        for field, offset in (("th32ProcessID", 8), ("th32DefaultHeapID", 16), ("th32ParentProcessID", 32),
                              ("szExeFile", 44)):
            self.assertEqual(getattr(entry_type, field).offset, offset, field)
        entry = entry_type()
        raw = "claude.exe".encode("utf-16-le")
        ctypes.memmove(ctypes.addressof(entry.szExeFile), raw, len(raw))
        self.assertEqual(oscompat._utf16_name(entry.szExeFile), "claude.exe")


@unittest.skipUnless(sys.platform == "win32", "needs real Windows")
class WindowsRealApiTest(unittest.TestCase):
    """Only runs on Windows: the ctypes glue against the real kernel32."""

    def test_this_process_and_a_dead_child(self):
        self.assertTrue(oscompat.pid_alive(os.getpid()))
        child = subprocess.Popen([sys.executable, "-c", "pass"])
        child.wait()
        self.assertFalse(oscompat.pid_alive(child.pid))
        table = oscompat.process_table()
        self.assertEqual(table[os.getpid()][0], os.getppid())
        self.assertIn(table[os.getpid()][1], ("python", "pythonw", "python3"))


# ---------------------------------------------------------------------------
# files held open by another process (Windows sharing violations)
# ---------------------------------------------------------------------------
class SharingRetryTest(TempCase):
    def setUp(self):
        super().setUp()
        self.patch(oscompat, "SHARING_PAUSE_S", 0.001)

    def flaky(self, real, failures):
        calls = []

        def func(*args):
            calls.append(args)
            if len(calls) <= failures:
                raise PermissionError(13, "The process cannot access the file because it is being used")
            return real(*args)
        return func, calls

    def test_replace_retried_on_windows_only(self):
        src, dst = os.path.join(self.tmp, "a"), os.path.join(self.tmp, "b")
        for name in (src, dst):
            with open(name, "w", encoding="utf-8") as fh:
                fh.write(name)
        func, calls = self.flaky(os.replace, 2)
        with mock.patch.object(sys, "platform", "win32"), mock.patch.object(oscompat.os, "replace", func):
            oscompat.replace_file(src, dst)
        self.assertEqual(len(calls), 3)
        with open(dst, encoding="utf-8") as fh:
            self.assertEqual(fh.read(), src)
        # POSIX: no retry, the error is immediate (unchanged behaviour)
        func, calls = self.flaky(os.replace, 1)
        with mock.patch.object(sys, "platform", "darwin"), mock.patch.object(oscompat.os, "replace", func):
            with self.assertRaises(PermissionError):
                oscompat.replace_file(src, dst)
        self.assertEqual(len(calls), 1)

    def test_gives_up_and_other_errors_are_not_retried(self):
        func, calls = self.flaky(os.replace, 10 ** 6)
        with mock.patch.object(sys, "platform", "win32"), mock.patch.object(oscompat.os, "replace", func):
            with self.assertRaises(PermissionError):
                oscompat.replace_file("a", "b")
        self.assertEqual(len(calls), oscompat.SHARING_RETRIES)
        with mock.patch.object(sys, "platform", "win32"):
            with self.assertRaises(FileNotFoundError):
                oscompat.remove_file(os.path.join(self.tmp, "nope"))

    def test_session_end_and_reads_survive_a_busy_file(self):
        with mock.patch.object(state, "owner_pid_finder", lambda: 0):
            state.apply_event({"session_id": "s", "hook_event_name": "UserPromptSubmit"})
        func, calls = self.flaky(oscompat._read_utf8, 2)
        with mock.patch.object(sys, "platform", "win32"), mock.patch.object(oscompat, "_read_utf8", func):
            self.assertEqual(state.read_json(state.session_path("s"))["state"], "working")
        self.assertEqual(len(calls), 3)
        func, calls = self.flaky(os.unlink, 2)
        with mock.patch.object(sys, "platform", "win32"), mock.patch.object(oscompat.os, "unlink", func):
            self.assertTrue(state.apply_event({"session_id": "s", "hook_event_name": "SessionEnd"}))
        self.assertFalse(os.path.exists(state.session_path("s")))


# ---------------------------------------------------------------------------
# transport
# ---------------------------------------------------------------------------
class TimeoutFirst(fakes.FakeMiniToo):
    """The MiniToo's habit: the first open times out, the next one works."""

    attempts = 0

    def connect(self, addr):
        TimeoutFirst.attempts += 1
        self.connect_timeout = getattr(self, "timeout", None)
        if TimeoutFirst.attempts == 1:
            self.addr = addr
            raise socket.timeout("timed out")
        super().connect(addr)


class WindowsTransportTest(WindowsCase):
    def test_selected_by_name_and_by_default(self):
        t = transport.make_transport("windows", mac="AABBCCDDEEFF", channel=1)
        self.assertIsInstance(t, WindowsRfcommTransport)
        self.assertEqual(t.mac, "AA:BB:CC:DD:EE:FF")              # what CPython's setbdaddr parses
        # config.normalize_mac first (any accepted spelling), then colons
        self.assertEqual(WindowsRfcommTransport("aa-bb-cc-dd-ee-ff").mac, "AA:BB:CC:DD:EE:FF")
        self.assertEqual(WindowsRfcommTransport(" not a mac ").mac, "not a mac")  # left for the OS to refuse
        self.assertEqual(WindowsRfcommTransport("AA:BB:CC:DD:EE:FF", channel=None).channel, 1)
        dev = MiniToo.from_config({"mac": "AA-BB-CC-DD-EE-FF", "channel": 1})  # no transport given
        self.assertIsInstance(dev.transport, WindowsRfcommTransport)
        dev = MiniToo.from_config(config.load({"mac": "AA-BB-CC-DD-EE-FF"}))
        self.assertIsInstance(dev.transport, WindowsRfcommTransport)
        # the same retries and pauses the MiniToo needed on macOS
        self.assertEqual(t.options, transport.DEFAULTS)

    def test_python_without_bluetooth_sockets(self):
        if transport._have_rfcomm_sockets():  # Linux / real Windows: pretend this Python lacks them
            self.patch(transport, "_have_rfcomm_sockets", lambda: False)
        t = WindowsRfcommTransport("AA:BB:CC:DD:EE:FF")
        with self.assertRaises(TransportError) as ctx:
            t.connect()
        self.assertIn("AF_BLUETOOTH", str(ctx.exception))
        self.assertIn("python.org", str(ctx.exception))
        with self.assertRaises(TransportError):
            t.run_job([protocol.build_volume_query()])

    def test_socket_sequence_with_the_default_timings(self):
        TimeoutFirst.attempts = 0
        made = []

        def make_socket(family, kind, proto):
            made.append((family, kind, proto))
            return TimeoutFirst()
        self.patch(socket, "AF_BLUETOOTH", 32, create=True)
        self.patch(socket, "BTPROTO_RFCOMM", 3, create=True)
        self.patch(transport.socket, "socket", make_socket)
        t = transport.make_transport("windows", mac="AA-BB-CC-DD-EE-FF", channel=1)
        payload = protocol.encode_payload([b"j" * 700], 300)
        packets = protocol.build_animation_packets(payload)
        t0 = time.monotonic()
        result = t.run_job(packets)
        self.assertTrue(result["ok"])
        self.assertEqual((result["attempts"], result["processes"]), (2, 1))  # 2nd open on the same try
        self.assertTrue(result["announce_ack"])
        self.assertTrue(result["final_ack"])
        self.assertEqual(made, [(32, socket.SOCK_STREAM, 3)] * 2)
        self.assertGreater(time.monotonic() - t0, transport.DEFAULTS["retry_pause"] + transport.DEFAULTS["settle"])

    def test_waits_after_opening_and_probes_first(self):
        TimeoutFirst.attempts = 1  # opens at once
        devices = []

        def make_socket(*_):
            devices.append(TimeoutFirst())
            return devices[-1]
        self.patch(socket, "AF_BLUETOOTH", 32, create=True)
        self.patch(socket, "BTPROTO_RFCOMM", 3, create=True)
        self.patch(transport.socket, "socket", make_socket)
        result = WindowsRfcommTransport("AA-BB-CC-DD-EE-FF").run_job(
            [protocol.build_volume_query()], expect=protocol.CMD_GET_VOLUME)
        dev = devices[0]
        self.assertEqual(dev.addr, ("AA:BB:CC:DD:EE:FF", 1))
        self.assertEqual(dev.connect_timeout, transport.DEFAULTS["open_timeout"])
        self.assertGreaterEqual(dev.first_write_at - dev.connected_at, transport.DEFAULTS["settle"] - 0.01)
        self.assertEqual(result["response"], fakes.volume_frame(7).hex())
        tx = [frame for kind, frame in dev.log if kind == "tx"]
        self.assertEqual(tx[0], protocol.build_volume_query())  # the liveness probe
        self.assertTrue(dev.closed)

    def test_forbidden_opcodes_are_still_refused(self):
        made = []
        t = WindowsRfcommTransport("AA-BB-CC-DD-EE-FF", socket_factory=lambda: made.append(1))
        for bad in (b"\x01\x04\x00\x40\x00\x44\x00\x02", b"\x01\x04\x00\xad\x00\xb1\x00\x02"):
            with self.assertRaises(TransportError):
                t.run_job([bad])
        self.assertEqual(made, [])

    def test_doctor_on_windows(self):
        code, out, _ = self.run_cli("doctor", "--no-ping")
        self.assertIn("transport: windows", out)
        if not hasattr(socket, "AF_BLUETOOTH"):
            self.assertIn("[FAIL] Bluetooth sockets", out)
        self.assertNotIn("native helper", out)  # the Swift helper is macOS-only
        code, out, _ = self.run_cli("doctor", "--no-ping", "--transport", "macos")
        self.assertIn("[WARN] transport for this OS: macos does not work on Windows; use --transport windows", out)


# ---------------------------------------------------------------------------
# hook command
# ---------------------------------------------------------------------------
class WindowsHookCommandTest(WindowsCase):
    def command_for(self, python):
        with mock.patch.object(sys, "executable", python):
            return hooks.hook_command()

    def test_command_from_a_checkout(self):
        cmd = self.command_for(WIN_PYTHON)
        launcher = LAUNCHER.replace("\\", "/")
        self.assertEqual(cmd, '"C:/Program Files/Python312/python.exe" "%s" hook' % launcher)
        self.assertNotIn("\\", cmd)
        self.assertTrue(hooks.is_ours({"type": "command", "command": cmd}))
        # what Git Bash (POSIX shell rules) makes of it
        self.assertEqual(shlex.split(cmd), ["C:/Program Files/Python312/python.exe", launcher, "hook"])

    def test_command_when_installed_without_console_script(self):
        self.patch(launch, "LAUNCHER_NAME", "no-such-launcher")
        cmd = self.command_for(WIN_PYTHON)
        self.assertEqual(cmd, '"C:/Program Files/Python312/python.exe" -I -m minitoo_clawdmeter hook')
        self.assertTrue(hooks.is_ours({"type": "command", "command": cmd}))
        # a UNC interpreter keeps its two leading slashes (bash would eat a \\)
        cmd = self.command_for(r"\\server\share\Python\python.exe")
        self.assertTrue(cmd.startswith('"//server/share/Python/python.exe" -I -m'), cmd)

    def test_command_when_installed_with_pip(self):
        """pip's Scripts\\minitoo-clawdmeter.exe (a launcher with its script
        appended as a zip), listed in RECORD, run by the interpreter itself."""
        site = os.path.join(self.tmp, "venv", "Lib", "site-packages")
        scripts = os.path.join(self.tmp, "venv", "Scripts")
        os.makedirs(os.path.join(site, "minitoo_clawdmeter-1.0.0.dist-info"))
        os.makedirs(scripts)
        launcher = io.BytesIO()
        with zipfile.ZipFile(launcher, "w") as archive:
            archive.writestr("__main__.py", "from minitoo_clawdmeter.cli import main\nmain()\n")
        with open(os.path.join(scripts, "minitoo-clawdmeter.exe"), "wb") as fh:
            fh.write(b"MZ launcher\n#!C:\\venv\\Scripts\\python.exe\n" + launcher.getvalue())
        with open(os.path.join(site, "minitoo_clawdmeter-1.0.0.dist-info", "RECORD"), "w") as fh:
            fh.write("../../Scripts/minitoo-clawdmeter.exe,sha256=x,1\nminitoo_clawdmeter/__init__.py,,\n")
        self.patch(launch, "package_root", lambda: site)
        cmd = self.command_for(WIN_PYTHON)
        self.assertEqual(cmd, '"C:/Program Files/Python312/python.exe" "%s/minitoo-clawdmeter.exe" hook' % scripts)
        self.assertTrue(hooks.is_ours({"type": "command", "command": cmd}))
        self.assertEqual(sync._cli_command("sync")[0],
                         [sys.executable, os.path.join(scripts, "minitoo-clawdmeter.exe"), "sync"])
        # an .exe that is not such a launcher (old setuptools: a separate -script.py) is not used
        with open(os.path.join(scripts, "minitoo-clawdmeter.exe"), "wb") as fh:
            fh.write(b"MZ not a zip")
        self.assertTrue(self.command_for(WIN_PYTHON).endswith(" -I -m minitoo_clawdmeter hook"))

    def test_paths_a_shell_would_expand_are_refused(self):
        self.write_settings({"model": "opus"})
        for bad in (r"C:\Users\%USERNAME%\python.exe", r"C:\Users\$me\python.exe", "C:\\a`b\\python.exe"):
            with self.subTest(bad):
                with self.assertRaises(hooks.SettingsError) as ctx:
                    self.command_for(bad)
                self.assertIn("cannot write a hook command", str(ctx.exception))
                with mock.patch.object(sys, "executable", bad):
                    with self.assertRaises(hooks.SettingsError):
                        hooks.update_hooks()
                    hooks.update_hooks(remove=True)  # removing never needs the command
        self.assertEqual(self.read_settings(), json.dumps({"model": "opus"}, indent=2) + "\n")
        with mock.patch.object(sys, "executable", r"C:\Users\%USERNAME%\python.exe"):
            code, _, err = self.run_cli("install-hooks")
        self.assertEqual(code, 1)
        self.assertIn("cannot write a hook command", err)
        self.assertNotIn("Traceback", err)

    def test_other_windows_spellings_are_recognised(self):
        for cmd in ('"C:/Py/Scripts/minitoo-clawdmeter.exe" hook',
                    r'C:\Py\Scripts\minitoo-clawdmeter.exe hook',
                    r'"C:\Python312\python.exe" "C:\src\minitoo-clawdmeter" hook',
                    '"C:/Python312/python.exe" "C:/Py/Scripts/minitoo-clawdmeter.exe" hook',
                    '"C:/Python312/python.exe" -I -m minitoo_clawdmeter hook',
                    '"C:/Python312/python.exe" -m minitoo_clawdmeter hook'):
            self.assertTrue(hooks.is_ours({"type": "command", "command": cmd}), cmd)
        for cmd in ('"C:/Py/Scripts/minitoo-clawdmeter.exe" sync', r"C:\x\my-minitoo-clawdmeter hook",
                    r'"C:\x\ditoo-clawdmeter" hook'):
            self.assertFalse(hooks.is_ours({"type": "command", "command": cmd}), cmd)

    def write_settings(self, data):
        path = os.environ["MINITOO_CLAUDE_SETTINGS"]
        os.makedirs(os.path.dirname(path), exist_ok=True)
        text = json.dumps(data, indent=2, ensure_ascii=False) + "\n"  # as Claude Code writes it
        with open(path, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(text)
        return text

    def read_settings(self):
        with open(os.environ["MINITOO_CLAUDE_SETTINGS"], encoding="utf-8", newline="") as fh:
            return fh.read()

    def test_install_and_uninstall_roundtrip(self):
        original = self.write_settings({"model": "opus", "unicode": "caf\u00e9",
                                        "hooks": {"Stop": [{"hooks": [{"type": "command", "command": "echo hi"}]}]}})
        with mock.patch.object(sys, "executable", WIN_PYTHON), \
                mock.patch.object(hooks.os, "fdopen", wraps=os.fdopen) as fdopen:
            result = hooks.update_hooks()
        self.assertEqual(fdopen.call_args.kwargs.get("newline"), "\n")  # LF like Claude Code, not CRLF
        self.assertTrue(result["changed"])
        text = self.read_settings()
        self.assertNotIn("\r", text)
        self.assertIn('\\"C:/Program Files/Python312/python.exe\\"', text)  # JSON-escaped quotes
        self.assertEqual(sorted(hooks.installed_events()), sorted(hooks.EVENTS))
        hooks.update_hooks(remove=True)
        self.assertEqual(self.read_settings(), original)

    @unittest.skipUnless(os.path.exists("/bin/sh"), "needs a POSIX shell")
    def test_windows_quoting_runs_through_a_posix_shell(self):
        """The double-quoted, forward-slash form, with the real interpreter, run
        by sh -c (what Git Bash does): the repo path contains spaces."""
        cmd = self.command_for(sys.executable)   # built the Windows way...
        self.assertTrue(cmd.startswith('"'), cmd)
        payload = json.dumps({"session_id": "win-sh", "hook_event_name": "UserPromptSubmit"}).encode()
        env = dict(os.environ, PATH="/usr/bin:/bin")
        env.pop("MINITOO_MAC", None)  # no device: the child never spawns a sync
        with mock.patch.object(sys, "platform", REAL_PLATFORM):   # ...run here for real
            out = subprocess.run(["/bin/sh", "-c", cmd], input=payload, capture_output=True, env=env,
                                 cwd=self.tmp, timeout=30)
            self.assertEqual((out.returncode, out.stdout, out.stderr), (0, b"", b""))
            self.assertEqual(state.read_json(state.session_path("win-sh"))["state"], "working")


# ---------------------------------------------------------------------------
# list-devices and configure --mac
# ---------------------------------------------------------------------------
class WindowsDevicesTest(WindowsCase):
    DEVICES = {
        "a1b2c3d4e5f6": b"Divoom MiniToo-Audio\x00",
        "0011223344ff": "Caf\u00e9 Speaker".encode("utf-8") + b"\x00\x00",
        "aabbccddeeff": None,          # no Name value
        "not-a-device": b"ignored\x00",
    }

    def test_lists_paired_devices_from_the_registry(self):
        self.set_module("winreg", FakeWinreg(self.DEVICES))
        devices = oscompat.windows_paired_devices()
        self.assertEqual(devices, [("Divoom MiniToo-Audio", "A1-B2-C3-D4-E5-F6", None),
                                   ("Caf\u00e9 Speaker", "00-11-22-33-44-FF", None),
                                   ("(no name)", "AA-BB-CC-DD-EE-FF", None)])
        code, out, err = self.run_cli("list-devices")
        self.assertEqual(code, 0, err)
        lines = out.splitlines()
        self.assertIn("Divoom MiniToo-Audio", lines[1])
        self.assertIn("<-- MiniToo", lines[1])
        self.assertNotIn("connected", out)  # unknown on Windows
        self.assertIn("configure --mac A1-B2-C3-D4-E5-F6", out)

    def test_registry_unreadable_or_empty(self):
        self.set_module("winreg", FakeWinreg({}, denied=True))
        code, out, err = self.run_cli("list-devices")
        self.assertEqual(code, 1)
        self.assertIn("Device Manager", err)
        self.assertNotIn("Traceback", err)
        self.set_module("winreg", FakeWinreg({}))
        code, out, err = self.run_cli("list-devices")
        self.assertEqual(code, 0)
        self.assertIn("No paired Bluetooth devices found.", out)
        self.assertIn("Device Manager", out)

    def test_configure_accepts_the_windows_formats(self):
        for given in ("a1b2c3d4e5f6", "A1:B2:C3:D4:E5:F6", "a1-b2-c3-d4-e5-f6", " A1B2C3D4E5F6 "):
            code, _, err = self.run_cli("configure", "--mac", given)
            self.assertEqual(code, 0, err)
            self.assertEqual(config.load()["mac"], "A1-B2-C3-D4-E5-F6", given)

    def test_configure_rejects_what_is_not_a_mac(self):
        self.run_cli("configure", "--mac", "A1B2C3D4E5F6")
        for bad in ("A1-B2-C3", "A1B2C3D4E5F", "G1B2C3D4E5F6", "A1B-2C3-D4E-5F6", "A1:B2:C3:D4:E5:F6:07"):
            code, _, err = self.run_cli("configure", "--mac", bad)
            self.assertEqual(code, 1, bad)
            self.assertIn("not a Bluetooth address", err)
        self.assertEqual(config.load()["mac"], "A1-B2-C3-D4-E5-F6")  # unchanged


# ---------------------------------------------------------------------------
# setup on Windows: no helper to build, windows transport, registry discovery
# ---------------------------------------------------------------------------
class WindowsSetupTest(WindowsCase):
    def setUp(self):
        super().setUp()
        from minitoo_clawdmeter import native, wizard
        self.set_module("winreg", FakeWinreg(WindowsDevicesTest.DEVICES))
        self.patch(wizard, "temporary_location", lambda paths: None)
        self.patch(native, "find_swiftc", side_effect=AssertionError("no compiler on Windows"))
        self.patch(native, "build", side_effect=AssertionError("no helper on Windows"))

    def test_setup_end_to_end(self):
        self.assertIsInstance(platforms.current(), platforms.Windows)
        with mock.patch.object(sys, "executable", WIN_PYTHON):
            code, out, err = self.run_cli("setup", "--yes", "--no-ping")
            command = hooks.hook_command()
        self.assertEqual(code, 0, out + err)
        self.assertIn("setup (Windows)", out)
        self.assertIn("transport: windows", out)
        self.assertIn("[skip] not needed with the windows transport", out)
        if not transport._have_rfcomm_sockets():
            self.assertIn("no Bluetooth sockets", out)
        self.assertIn("Divoom MiniToo-Audio A1-B2-C3-D4-E5-F6", out)
        with open(config.config_path(), encoding="utf-8") as fh:
            saved = json.load(fh)
        self.assertEqual((saved["transport"], saved["mac"]), ("windows", "A1-B2-C3-D4-E5-F6"))
        self.assertTrue(command.startswith('"C:/Program Files/Python312/python.exe" '), command)
        self.assertEqual(hooks.installed_commands(), {e: [command] for e in hooks.EVENTS})

    def test_registry_unreadable_asks_for_the_address(self):
        self.set_module("winreg", FakeWinreg({}, denied=True))
        code, out, _ = self.run_cli("setup", "--no-ping", "--no-hooks")
        self.assertEqual(code, 1)
        self.assertIn("could not read the paired Bluetooth devices from the registry", out)
        self.assertIn("Device Manager", out)
        code, out, _ = self.run_cli("setup", "--no-ping", "--no-hooks", "--mac", "A1B2C3D4E5F6")
        self.assertEqual(code, 0, out)
        self.assertEqual(config.load()["mac"], "A1-B2-C3-D4-E5-F6")

    def test_hook_path_a_shell_would_expand_is_a_reported_problem(self):
        with mock.patch.object(sys, "executable", r"C:\Users\%USERNAME%\python.exe"):
            code, out, _ = self.run_cli("setup", "--yes", "--no-ping")
        self.assertEqual(code, 1)
        self.assertIn("cannot write a hook command", out)
        self.assertNotIn("Traceback", out)
        self.assertEqual(config.load()["transport"], "windows")  # the earlier steps were done



class WindowsTemporaryLocationTest(unittest.TestCase):
    """setup refuses hooks into `pipx run` / uvx caches and temp dirs: Windows spellings too."""

    def test_windows_paths(self):
        from minitoo_clawdmeter import wizard
        temp = r"C:\Users\me\AppData\Local\Temp"
        with mock.patch.object(os.path, "abspath", lambda p: p), \
                mock.patch.object(os.path, "realpath", lambda p: p), \
                mock.patch.object(wizard.tempfile, "gettempdir", lambda: temp):
            for path in (r"C:\Users\me\AppData\Local\pipx\pipx\Cache\0123\Scripts\python.exe",
                         r"C:\Users\me\AppData\Local\uv\cache\archive-v0\abc\Scripts\python.exe",
                         r"C:\Users\me\.local\pipx\.cache\0123\Scripts\python.exe",
                         r"c:\users\ME\appdata\local\temp\x\minitoo_clawdmeter"):
                self.assertEqual(wizard.temporary_location([path]), path, path)
            for path in (r"C:\Users\me\pipx\venvs\minitoo-clawdmeter\Scripts\python.exe",
                         r"C:\Users\me\AppData\Roaming\uv\tools\minitoo-clawdmeter\Scripts\python.exe",
                         r"C:\Users\me\AppData\Local\Temporary-not\python.exe",
                         r"C:\src\minitoo-clawdmeter\minitoo_clawdmeter"):
                self.assertIsNone(wizard.temporary_location([path]), path)


# ---------------------------------------------------------------------------
# the hook on the simulated platform; stdin and file encodings
# ---------------------------------------------------------------------------
class WindowsHookPathTest(WindowsCase):
    def test_hook_end_to_end_without_fcntl(self):
        os.environ["MINITOO_MAC"] = "AA-BB-CC-DD-EE-FF"
        payload = json.dumps({"session_id": "w", "hook_event_name": "UserPromptSubmit",
                              "cwd": "C:\\Users\\\u0141ukasz\\proj"}, ensure_ascii=False).encode("utf-8")
        stdin = io.TextIOWrapper(io.BytesIO(payload), encoding="cp1252")  # a Windows pipe's stdin
        code, out, err = self.run_cli("hook", stdin=stdin)
        self.assertEqual((code, out, err), (0, "", ""))
        session = state.read_json(state.session_path("w"))
        self.assertEqual(session["state"], "working")
        self.assertEqual(session["cwd"], "C:\\Users\\\u0141ukasz\\proj")
        self.assertEqual(self.spawned, ["sync"])
        self.assertFalse(os.path.exists(config.data_path(sync.LOG_NAME)), "the hook logged an error")


class HookStdinEncodingTest(TempCase):
    """Platform-independent: Claude Code's UTF-8 must not depend on the locale."""

    def test_utf8_payload_through_a_cp1252_stdin(self):
        payload = json.dumps({"session_id": "e", "hook_event_name": "UserPromptSubmit", "cwd": "/w",
                              "prompt": "\u0141\u00f3d\u017a \u2603"}, ensure_ascii=False).encode("utf-8")
        with self.assertRaises(UnicodeDecodeError):  # what reading it as text did on Windows
            io.TextIOWrapper(io.BytesIO(payload), encoding="cp1252").read()
        with mock.patch.object(state, "owner_pid_finder", lambda: 0), \
                mock.patch.object(sync, "spawn_sync", lambda: None):
            self.assertEqual(sync.run_hook(io.TextIOWrapper(io.BytesIO(payload), encoding="cp1252")), 0)
        self.assertEqual(state.read_json(state.session_path("e"))["state"], "working")

    def test_invalid_utf8_still_exits_0(self):
        with mock.patch.object(state, "owner_pid_finder", lambda: 0):
            self.assertEqual(sync.run_hook(io.TextIOWrapper(io.BytesIO(bytes(range(256))), encoding="utf-8")), 0)

    def test_files_are_written_as_utf8(self):
        with mock.patch.object(state, "owner_pid_finder", lambda: 0):
            state.apply_event({"session_id": "u", "hook_event_name": "Stop", "cwd": "/caf\u00e9"})
        config.save(mac="AA-BB-CC-DD-EE-FF")
        sync.log("test", "caf\u00e9 \u2603")
        with open(config.data_path(sync.LOG_NAME), "rb") as fh:
            self.assertIn("caf\u00e9 \u2603".encode("utf-8"), fh.read())
        self.assertEqual(state.read_json(state.session_path("u"))["cwd"], "/caf\u00e9")


class WindowsUsageTest(WindowsCase):
    def test_token_comes_from_the_credentials_file_only(self):
        creds = os.path.join(self.tmp, ".credentials.json")
        with open(creds, "w", encoding="utf-8") as fh:
            json.dump({"claudeAiOauth": {"accessToken": "tok-from-file", "note": "caf\u00e9"}}, fh,
                      ensure_ascii=False)
        self.patch(usage, "CREDENTIALS_FILE", creds)
        self.patch(usage.subprocess, "run", side_effect=AssertionError("no Keychain on Windows"))
        self.assertEqual(usage.get_token(), "tok-from-file")
        os.unlink(creds)
        self.assertIsNone(usage.get_token())  # and no `security` call


# ---------------------------------------------------------------------------
# nothing POSIX-only is imported or called outside oscompat
# ---------------------------------------------------------------------------
PKG = os.path.join(ROOT, "minitoo_clawdmeter")
PLATFORM_ONLY_MODULES = {"fcntl", "msvcrt", "winreg", "_winapi", "termios", "pwd", "grp", "resource", "posix"}
PLATFORM_ONLY_CALLS = {("os", "kill"), ("os", "posix_spawn"), ("os", "setsid"), ("os", "getsid"),
                       ("signal", "alarm"), ("signal", "SIGALRM"), ("os", "fork")}


class PortabilityTest(unittest.TestCase):
    def modules(self):
        for name in sorted(os.listdir(PKG)):
            if name.endswith(".py"):
                with open(os.path.join(PKG, name), encoding="utf-8") as fh:
                    yield name, ast.parse(fh.read(), name)

    def test_no_platform_only_import_at_module_level(self):
        for name, tree in self.modules():
            for node in tree.body:  # module level only (functions import lazily)
                if isinstance(node, ast.Import):
                    found = {alias.name.split(".")[0] for alias in node.names}
                elif isinstance(node, ast.ImportFrom) and node.level == 0:
                    found = {(node.module or "").split(".")[0]}
                else:
                    continue
                self.assertFalse(found & PLATFORM_ONLY_MODULES, "%s imports %s" % (name, found))

    def test_platform_specific_calls_live_in_oscompat(self):
        for name, tree in self.modules():
            if name == "oscompat.py":
                continue
            for node in ast.walk(tree):
                if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name):
                    self.assertNotIn((node.value.id, node.attr), PLATFORM_ONLY_CALLS,
                                     "%s:%s uses %s.%s" % (name, node.lineno, node.value.id, node.attr))
                if isinstance(node, (ast.Import, ast.ImportFrom)):
                    names = {a.name.split(".")[0] for a in node.names} if isinstance(node, ast.Import) else \
                        {(node.module or "").split(".")[0]}
                    self.assertFalse(names & {"fcntl", "msvcrt", "winreg"}, "%s:%s" % (name, node.lineno))

    def test_package_imports_without_fcntl(self):
        code = (
            "import sys, pkgutil, importlib\n"
            "for name in ('fcntl', 'termios', 'pwd', 'grp', 'resource'):\n"
            "    sys.modules[name] = None\n"
            "sys.path.insert(0, sys.argv[1])\n"
            "import minitoo_clawdmeter\n"
            "for info in pkgutil.iter_modules(minitoo_clawdmeter.__path__):\n"
            "    try:\n"
            "        importlib.import_module('minitoo_clawdmeter.' + info.name)\n"
            "    except ImportError as exc:\n"
            "        if (exc.name or '').split('.')[0] != 'PIL':  # Pillow may be missing here\n"
            "            raise\n"
            "print('ok')\n"
        )
        out = subprocess.run([sys.executable, "-c", code, ROOT], capture_output=True, text=True, timeout=60)
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertEqual(out.stdout.strip(), "ok")


if __name__ == "__main__":
    unittest.main()
