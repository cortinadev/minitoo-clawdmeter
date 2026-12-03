"""Claude Code hook side: install/uninstall in a TEMPORARY settings.json, the
`hook` command (silent, exit 0) and the detached `sync` spawn.

Never touches ~/.claude/settings.json, the network or Bluetooth: spawned syncs
run with the rfcomm transport, which fails instantly on macOS.
"""

import copy
import json
import os
import shlex
import shutil
import socket
import stat
import subprocess
import sys
import tempfile
import time
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from minitoo_clawdmeter import config, hooks, state, sync  # noqa: E402

LAUNCHER = os.path.join(ROOT, "minitoo-clawdmeter")
POSIX_ONLY = unittest.skipIf(sys.platform == "win32", "POSIX only; Windows is simulated in test_windows.py")

try:
    import PIL  # noqa: F401
    HAVE_PIL = True
except ImportError:
    HAVE_PIL = False

LONG_THIRD_PARTY = (
    "if [ -z \"${HOME-}\" ]; then { command -p cat 2>/dev/null || cat; } >/dev/null 2>&1 || :; "
    "printf '{}\\n'; exit 0; fi; " + "x=\"$(printf %s \\\"a\\\")\"; " * 60 + "exit 0"
)

THIRD_PARTY_SETTINGS = {
    "env": {"SOME_FLAG": "1"},
    "permissions": {"allow": ["Bash(ls:*)"], "deny": []},
    "model": "opus",
    "hooks": {
        "SessionStart": [
            {"hooks": [{"type": "command", "command": LONG_THIRD_PARTY}]},
            {"matcher": "", "hooks": [{"type": "command", "command":
                '"/opt/homebrew/bin/node" "/Applications/Clawd on Desk.app/Contents/Resources/hooks/clawd-hook.js" SessionStart'}]},
        ],
        "PreToolUse": [
            {"matcher": "*", "hooks": [{"type": "command", "command": LONG_THIRD_PARTY, "timeout": 30}]},
        ],
        "PostToolUse": [
            {"matcher": "*", "hooks": [{"type": "command", "command": LONG_THIRD_PARTY}]},
        ],
        "PermissionRequest": [
            {"matcher": "*", "hooks": [{"type": "http", "url": "http://127.0.0.1:9999/hook"}]},
        ],
        "Stop": [
            # the original project this fork comes from: must be left alone
            {"hooks": [{"type": "command", "command":
                '"/usr/bin/python3" "/Users/someone/ditoo-clawdmeter/ditoo-clawdmeter" hook'}]},
            {"hooks": [{"type": "command", "command": '"/usr/bin/python3" -m ditoo_clawdmeter hook'}]},
        ],
        "Notification": [
            {"hooks": [{"type": "command", "command": "echo 'minitoo-clawdmeter is great' >> /tmp/x"}]},
        ],
    },
    "statusLine": {"type": "command", "command": "~/.claude/statusline.sh"},
    "unicode": "café ☃",
}


def strip_ours(settings):
    settings = copy.deepcopy(settings)
    for event in list(settings.get("hooks", {})):
        groups = []
        for group in settings["hooks"][event]:
            kept = [h for h in group["hooks"] if not hooks.is_ours(h)]
            if kept:
                groups.append(dict(group, hooks=kept))
        if groups:
            settings["hooks"][event] = groups
        else:
            del settings["hooks"][event]
    return settings


class EnvCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="minitoo-hooks-")
        self._saved_env = {k: v for k, v in os.environ.items() if k.startswith("MINITOO_")}
        for key in self._saved_env:
            del os.environ[key]
        os.environ["MINITOO_CONFIG_DIR"] = os.path.join(self.tmp, "cfg")
        self.settings = os.path.join(self.tmp, "claude", "settings.json")
        os.environ["MINITOO_CLAUDE_SETTINGS"] = self.settings

    def tearDown(self):
        for key in [k for k in os.environ if k.startswith("MINITOO_")]:
            del os.environ[key]
        os.environ.update(self._saved_env)
        shutil.rmtree(self.tmp, ignore_errors=True)

    def write_settings(self, data):
        os.makedirs(os.path.dirname(self.settings), exist_ok=True)
        text = json.dumps(data, indent=2, ensure_ascii=False) + "\n"
        with open(self.settings, "w", encoding="utf-8") as fh:
            fh.write(text)
        os.chmod(self.settings, 0o640)
        return text

    def read_settings(self):
        with open(self.settings, encoding="utf-8") as fh:
            return fh.read()

    def backups(self):
        d = os.path.dirname(self.settings)
        return sorted(n for n in os.listdir(d) if n.startswith("settings.json.bak-"))


# ---------------------------------------------------------------------------
# install / uninstall
# ---------------------------------------------------------------------------
class InstallTest(EnvCase):
    def test_is_ours_only_matches_our_command(self):
        ours = [
            hooks.hook_command(),
            "'/opt/homebrew/bin/python3' '/some where/minitoo-clawdmeter' hook",
            '"/usr/bin/python3" "/x/minitoo-clawdmeter" hook',
            "/usr/bin/python3 -m minitoo_clawdmeter hook",
            "minitoo-clawdmeter hook",
        ]
        not_ours = [
            '"/usr/bin/python3" "/Users/someone/ditoo-clawdmeter/ditoo-clawdmeter" hook',
            '"/usr/bin/python3" -m ditoo_clawdmeter hook',
            '"/opt/homebrew/bin/node" "/Applications/Clawd on Desk.app/x/clawd-hook.js" Stop',
            "echo 'minitoo-clawdmeter is great' >> /tmp/x",
            "minitoo-clawdmeter sync",
            "my-minitoo-clawdmeter hook",
            LONG_THIRD_PARTY,
        ]
        for cmd in ours:
            self.assertTrue(hooks.is_ours({"type": "command", "command": cmd}), cmd)
        for cmd in not_ours:
            self.assertFalse(hooks.is_ours({"type": "command", "command": cmd}), cmd)
        self.assertFalse(hooks.is_ours({"type": "http", "url": "http://x/minitoo-clawdmeter hook"}))

    @POSIX_ONLY  # the Windows command is quoted differently
    def test_command_is_quoted_for_paths_with_spaces(self):
        cmd = hooks.hook_command()
        argv = shlex.split(cmd)
        self.assertEqual(argv[1:], [LAUNCHER, "hook"])
        # the interpreter is the one running the install (possibly via a stable alias)
        self.assertEqual(os.path.realpath(argv[0]), os.path.realpath(sys.executable))
        self.assertTrue(os.path.isfile(argv[1]))
        # paths with spaces and other awkward characters, wherever this checkout
        # lives: test_release_checks.CloneHookCommandTest

    def test_install_preserves_foreign_hooks_and_backs_up(self):
        original_text = self.write_settings(THIRD_PARTY_SETTINGS)
        result = hooks.update_hooks(path=None)
        self.assertTrue(result["changed"])
        after = json.loads(self.read_settings())
        # ours on every event, appended last
        for event in hooks.EVENTS:
            last = after["hooks"][event][-1]["hooks"]
            self.assertEqual(len(last), 1)
            self.assertTrue(hooks.is_ours(last[0]), event)
            self.assertEqual(last[0]["command"], hooks.hook_command())
        self.assertNotIn(True, [any(hooks.is_ours(h) for g in after["hooks"]["PreToolUse"] for h in g["hooks"])])
        # removing ours gives back exactly the original document
        self.assertEqual(strip_ours(after), THIRD_PARTY_SETTINGS)
        # backup = original bytes; mode preserved; trailing newline; UTF-8 kept
        self.assertEqual(len(self.backups()), 1)
        with open(os.path.join(os.path.dirname(self.settings), self.backups()[0]), encoding="utf-8") as fh:
            self.assertEqual(fh.read(), original_text)
        if sys.platform != "win32":  # Windows has no such permission bits
            self.assertEqual(stat.S_IMODE(os.stat(self.settings).st_mode), 0o640)
        text = self.read_settings()
        self.assertTrue(text.endswith("}\n"))
        self.assertIn("café", text)
        leftovers = [n for n in os.listdir(os.path.dirname(self.settings)) if n.endswith(".tmp")]
        self.assertEqual(leftovers, [])

    def test_reinstall_is_idempotent(self):
        self.write_settings(THIRD_PARTY_SETTINGS)
        hooks.update_hooks()
        first = self.read_settings()
        result = hooks.update_hooks()
        self.assertFalse(result["changed"])
        self.assertEqual(self.read_settings(), first)
        self.assertEqual(len(self.backups()), 1)  # no second backup when nothing changes
        after = json.loads(first)
        for event in hooks.EVENTS:
            n = sum(hooks.is_ours(h) for g in after["hooks"][event] for h in g["hooks"])
            self.assertEqual(n, 1, event)

    def test_uninstall_restores_byte_identical_file(self):
        original_text = self.write_settings(THIRD_PARTY_SETTINGS)
        hooks.update_hooks()
        result = hooks.update_hooks(remove=True)
        self.assertTrue(result["changed"])
        self.assertEqual(result["removed"], len(hooks.EVENTS))
        self.assertEqual(self.read_settings(), original_text)
        # the ditoo-clawdmeter hooks are still there
        self.assertEqual(len(json.loads(self.read_settings())["hooks"]["Stop"]), 2)

    def test_uninstall_without_our_hooks_changes_nothing(self):
        original_text = self.write_settings(THIRD_PARTY_SETTINGS)
        result = hooks.update_hooks(remove=True)
        self.assertFalse(result["changed"])
        self.assertEqual(self.read_settings(), original_text)
        self.assertEqual(self.backups(), [])

    def test_shared_group_keeps_foreign_entries(self):
        data = {"hooks": {"Stop": [{"matcher": "", "hooks": [
            {"type": "command", "command": "afplay /System/Library/Sounds/Glass.aiff"},
            {"type": "command", "command": hooks.hook_command()},
        ]}]}}
        self.write_settings(data)
        hooks.update_hooks(remove=True)
        after = json.loads(self.read_settings())
        self.assertEqual(after["hooks"]["Stop"], [{"matcher": "", "hooks": [
            {"type": "command", "command": "afplay /System/Library/Sounds/Glass.aiff"}]}])

    def test_missing_file_is_created_and_cleaned(self):
        self.assertFalse(os.path.exists(self.settings))
        hooks.update_hooks(remove=True)
        self.assertFalse(os.path.exists(self.settings))  # nothing to remove: no file created
        hooks.update_hooks()
        self.assertEqual(sorted(json.loads(self.read_settings())["hooks"]), sorted(hooks.EVENTS))
        self.assertEqual(self.backups(), [])
        hooks.update_hooks(remove=True)
        self.assertEqual(json.loads(self.read_settings()), {})

    def test_invalid_json_is_never_overwritten(self):
        os.makedirs(os.path.dirname(self.settings), exist_ok=True)
        with open(self.settings, "w") as fh:
            fh.write('{"hooks": {broken')
        for remove in (False, True):
            with self.assertRaises(hooks.SettingsError):
                hooks.update_hooks(remove=remove)
        with open(self.settings) as fh:
            self.assertEqual(fh.read(), '{"hooks": {broken')
        self.assertEqual(self.backups(), [])

    def test_event_value_that_is_not_a_list_is_refused(self):
        """F5: never replace or drop a foreign value we do not understand."""
        for odd in ({"foreign": True}, "echo hi", None, 7):
            data = {"model": "opus", "hooks": {"Stop": odd, "PreToolUse": []}}
            text = self.write_settings(data)
            for remove in (False, True):
                with self.assertRaises(hooks.SettingsError) as ctx:
                    hooks.update_hooks(remove=remove)
                self.assertIn('"Stop"', str(ctx.exception))
                self.assertIn("refusing", str(ctx.exception))
            self.assertEqual(self.read_settings(), text)
        self.assertEqual(self.backups(), [])
        # an odd value under an event we do not install is refused too
        self.write_settings({"hooks": {"CustomEvent": {"x": 1}}})
        with self.assertRaises(hooks.SettingsError):
            hooks.update_hooks()

    @POSIX_ONLY  # symlinks need special rights on Windows
    def test_explicit_path_and_symlink(self):
        real = os.path.join(self.tmp, "dotfiles", "settings.json")
        os.makedirs(os.path.dirname(real))
        with open(real, "w") as fh:
            json.dump({"model": "opus"}, fh, indent=2)
        link = os.path.join(self.tmp, "link-settings.json")
        os.symlink(real, link)
        hooks.update_hooks(path=link)
        self.assertTrue(os.path.islink(link))
        with open(real) as fh:
            self.assertEqual(sorted(json.load(fh)["hooks"]), sorted(hooks.EVENTS))
        self.assertEqual(hooks.installed_events(link), hooks.EVENTS)
        self.assertFalse(os.path.exists(self.settings))  # env path untouched

    def test_cli_install_uninstall(self):
        self.write_settings(THIRD_PARTY_SETTINGS)
        env = dict(os.environ)
        out = subprocess.run([sys.executable, LAUNCHER, "install-hooks", "--settings", self.settings],
                             capture_output=True, text=True, env=env, timeout=30)
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertIn("Installed", out.stdout)
        self.assertIn("backup", out.stdout)
        out = subprocess.run([sys.executable, LAUNCHER, "uninstall-hooks"],
                             capture_output=True, text=True, env=env, timeout=30)
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertEqual(json.loads(self.read_settings()), THIRD_PARTY_SETTINGS)
        with open(self.settings, "w") as fh:
            fh.write("not json")
        out = subprocess.run([sys.executable, LAUNCHER, "install-hooks"],
                             capture_output=True, text=True, env=env, timeout=30)
        self.assertEqual(out.returncode, 1)
        self.assertIn("refusing", out.stderr)
        self.assertNotIn("Traceback", out.stderr)


# ---------------------------------------------------------------------------
# the `hook` command
# ---------------------------------------------------------------------------
class HookRunnerTest(EnvCase):
    def setUp(self):
        super().setUp()
        os.environ["MINITOO_USAGE"] = "0"
        os.environ["MINITOO_MAC"] = "AA-BB-CC-DD-EE-FF"
        os.environ["MINITOO_TRANSPORT"] = "rfcomm"  # fails instantly on macOS: no Bluetooth
        from unittest import mock
        p = mock.patch.object(state, "owner_pid_finder", lambda: 0)
        p.start()
        self.addCleanup(p.stop)

    def test_spawns_only_when_screen_would_change(self):
        spawned = []
        spawn = lambda: spawned.append(1)  # noqa: E731
        ev = {"session_id": "s1", "cwd": "/w"}
        self.assertEqual(sync.handle_hook_payload(dict(ev, hook_event_name="UserPromptSubmit"), spawn), "state")
        # pretend the sync delivered it
        sync.record_sent(sync.build_scene(config.load(), None))
        for _ in range(5):
            self.assertIsNone(sync.handle_hook_payload(dict(ev, hook_event_name="PostToolUse"), spawn))
        self.assertIsNone(sync.handle_hook_payload(dict(ev, hook_event_name="SubagentStop"), spawn))
        self.assertEqual(len(spawned), 1)
        self.assertEqual(sync.handle_hook_payload(dict(ev, hook_event_name="Stop"), spawn), "state")
        self.assertEqual(len(spawned), 2)

    def test_no_spawn_when_a_sync_is_already_queued(self):
        spawned = []
        held = sync.try_lock(sync.QUEUE_LOCK)
        try:
            sync.handle_hook_payload({"session_id": "s1", "hook_event_name": "UserPromptSubmit"},
                                     lambda: spawned.append(1))
        finally:
            sync.release(held)
        self.assertEqual(spawned, [])
        self.assertEqual(state.read_json(state.session_path("s1"))["state"], "working")

    def test_run_hook_is_silent_and_never_fails(self):
        import io
        from contextlib import redirect_stdout
        from unittest import mock
        buf = io.StringIO()
        spawned = []
        with redirect_stdout(buf), mock.patch.object(sync, "spawn_sync", lambda: spawned.append(1)):
            for raw in ("", "not json", "[1, 2]", '{"hook_event_name": 5}', '{"session_id": {"x": 1}}'):
                self.assertEqual(sync.run_hook(io.StringIO(raw)), 0)
        self.assertEqual(buf.getvalue(), "")
        self.assertTrue(spawned)  # first call: nothing was ever sent, so a sync is wanted

    def test_errors_go_to_the_log_only(self):
        import io
        from unittest import mock
        with mock.patch.object(state, "apply_event", side_effect=RuntimeError("disk on fire")):
            self.assertEqual(sync.run_hook(io.StringIO('{"hook_event_name": "Stop"}')), 0)
        with open(config.data_path(sync.LOG_NAME)) as fh:
            self.assertIn("disk on fire", fh.read())

    @POSIX_ONLY  # sessions and /dev/null
    def test_spawn_is_detached(self):
        """spawn_sync(): new session, stdio on /dev/null, returns immediately."""
        from unittest import mock
        marker = os.path.join(self.tmp, "child.json")
        code = (
            "import json, os, sys\n"
            "null = os.stat(os.devnull)\n"
            "fds = [ (lambda s: (s.st_rdev == null.st_rdev and s.st_ino == null.st_ino))(os.fstat(fd)) for fd in (0, 1, 2)]\n"
            "json.dump({'pid': os.getpid(), 'sid': os.getsid(0), 'pgid': os.getpgid(0), 'devnull': fds,"
            " 'cfg': os.environ.get('MINITOO_CONFIG_DIR')}, open(sys.argv[1] + '.tmp', 'w'))\n"
            "os.replace(sys.argv[1] + '.tmp', sys.argv[1])\n"
        )
        with mock.patch.object(sync, "_sync_command", return_value=([sys.executable, "-c", code, marker], dict(os.environ))):
            t0 = time.perf_counter()
            sync.spawn_sync()
            elapsed = time.perf_counter() - t0
        self.assertLess(elapsed, 0.2)
        deadline = time.time() + 10
        while not os.path.exists(marker) and time.time() < deadline:
            time.sleep(0.02)
        with open(marker) as fh:
            child = json.load(fh)
        self.assertEqual(child["sid"], child["pid"])  # session leader of a new session
        self.assertNotEqual(child["sid"], os.getsid(0))
        self.assertEqual(child["devnull"], [True, True, True])
        self.assertEqual(child["cfg"], os.environ["MINITOO_CONFIG_DIR"])

    def test_sync_command_uses_launcher(self):
        argv, env = sync._sync_command()
        self.assertEqual(argv, [sys.executable, LAUNCHER, "sync"])

    def wait_for_retrier(self):
        """PID written by the retrier into its lock file, once it holds the lock."""
        path = config.data_path(sync.RETRY_LOCK)
        pid = []

        def held():
            if sync.lock_free(sync.RETRY_LOCK):
                return False
            try:
                with open(path) as fh:
                    text = fh.read().strip()
            except OSError:
                return False
            if text.isdigit():
                pid.append(int(text))
            return bool(pid)
        self.assertTrue(self.wait_for(held), "no retrier was started")
        return pid[0]

    @staticmethod
    def reap(pid):
        try:
            return os.waitpid(pid, os.WNOHANG)[0] == pid
        except ChildProcessError:
            return not state.pid_alive(pid)

    @staticmethod
    def device_free():
        fd = sync.try_lock(sync.DEVICE_LOCK)
        sync.release(fd)
        return fd is not None

    def wait_for(self, predicate, timeout=20.0):
        deadline = time.time() + timeout
        while time.time() < deadline:
            if predicate():
                return True
            time.sleep(0.05)
        return False

    @unittest.skipUnless(HAVE_PIL, "the real sync renders with Pillow")
    @unittest.skipIf(hasattr(socket, "AF_BLUETOOTH"), "the rfcomm transport would really try to connect here")
    def test_end_to_end_hook_spawns_real_sync(self):
        """Real launcher: hook -> detached sync -> render -> transport error -> recorded.

        The rfcomm transport refuses instantly on macOS, so nothing reaches Bluetooth.
        """
        payload = json.dumps({"session_id": "e2e", "hook_event_name": "UserPromptSubmit", "cwd": "/w"})
        t0 = time.perf_counter()
        out = subprocess.run([sys.executable, LAUNCHER, "hook"], input=payload, capture_output=True,
                             text=True, env=dict(os.environ), timeout=30)
        elapsed = time.perf_counter() - t0
        self.assertEqual(out.returncode, 0)
        self.assertEqual(out.stdout, "")
        self.assertEqual(out.stderr, "")
        self.assertLess(elapsed, 2.0)
        self.assertTrue(self.wait_for(lambda: sync.read_sync_state().get("failed_core")),
                        "the spawned sync never recorded its (expected) failure")
        # wait until the detached sync let go of the device (it writes nothing after that),
        # so tearDown's rmtree cannot race with it
        self.assertTrue(self.wait_for(self.device_free))
        # the failed sync started ONE background retrier (it would wait 30 s): stop it
        retrier = self.wait_for_retrier()
        self.assertTrue(state.pid_alive(retrier))
        os.kill(retrier, 15)
        self.assertTrue(self.wait_for(lambda: not state.pid_alive(retrier) or self.reap(retrier)))
        st = sync.read_sync_state()
        self.assertEqual(st["failed_core"]["state"], "working")
        self.assertNotIn("signature", st)  # failure: nothing recorded as sent
        self.assertIn("AF_BLUETOOTH", st["error"])
        # backoff: the same scene is not retried by the next hooks...
        spawned = []
        sync.handle_hook_payload({"session_id": "e2e", "hook_event_name": "PostToolUse"}, lambda: spawned.append(1))
        self.assertEqual(spawned, [])
        # ...but a different one is
        sync.handle_hook_payload({"session_id": "e2e", "hook_event_name": "Stop"}, lambda: spawned.append(1))
        self.assertEqual(spawned, [1])


if __name__ == "__main__":
    unittest.main()
