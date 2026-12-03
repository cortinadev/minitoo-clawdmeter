"""`setup`, `build-helper`, where the native helper lives, per-platform device
discovery, the hook command of an installed package, and packaging.

No Bluetooth, no network, no compiler, no real settings or config: a temporary
MINITOO_CONFIG_DIR and MINITOO_CLAUDE_SETTINGS, a fake swiftc (writes a stub
file where the binary should go), a fake platform for discovery and a fake
device for the ping.
"""

import contextlib
import functools
import io
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from minitoo_clawdmeter import cli, config, hooks, launch, native, platforms, sync, wizard  # noqa: E402
from minitoo_clawdmeter.transport import MacSwiftTransport, TransportError  # noqa: E402

MINITOO = platforms.Device("Divoom MiniToo-Audio", "AA-BB-CC-DD-EE-01", True)
MINITOO_2 = platforms.Device("MiniToo kitchen", "AA-BB-CC-DD-EE-02", False)
MOUSE = platforms.Device("Some Mouse", "11-22-33-44-55-66", True)

SYSTEM_PROFILER = {"SPBluetoothDataType": [{
    "controller_properties": {"controller_address": "00:11:22:33:44:55"},
    "device_connected": [
        {"Some Mouse": {"device_address": "11:22:33:44:55:66"}},
        {"Divoom MiniToo-Audio": {"device_address": "AA:BB:CC:DD:EE:01", "device_rssi": -46}},
    ],
    "device_not_connected": [{"Headphones": {"device_address": "AA:BB:CC:DD:EE:03"}}],
}]}


class FakePlatform(platforms.Platform):
    key = "fake"
    label = "FakeOS"
    transport = "macos"
    transports = ("macos",)
    can_discover = True
    pair_hint = "Pair it in FakeOS Bluetooth settings."
    ping_hints = ["FakeOS may ask for Bluetooth access."]

    def __init__(self, devices=None, error=None):
        self.devices = list(devices or [])
        self.error = error
        self.calls = 0

    def discover(self):
        self.calls += 1
        if self.error:
            raise platforms.DiscoveryError(self.error)
        return list(self.devices)


class FakeDevice:
    def __init__(self, log, fail=False, volume=7):
        self.log, self.fail, self.volume = log, fail, volume

    def __enter__(self):
        if self.fail:
            raise TransportError("could not open RFCOMM channel 1 (after 3 attempts)")
        return self

    def __exit__(self, *exc):
        return False

    def get_volume(self):
        self.log.append("volume")
        return self.volume


class TTYInput(io.StringIO):
    """Scripted answers on a stdin that claims to be a terminal."""

    def isatty(self):
        return True


class EnvCase(unittest.TestCase):
    """Temporary config dir, settings file and helper paths; restores the environment."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="minitoo-setup-")
        self._saved_env = {k: v for k, v in os.environ.items() if k.startswith("MINITOO_")}
        for key in self._saved_env:
            del os.environ[key]
        os.environ["MINITOO_CONFIG_DIR"] = os.path.join(self.tmp, "cfg")
        self.settings = os.path.join(self.tmp, "claude", "settings.json")
        os.environ["MINITOO_CLAUDE_SETTINGS"] = self.settings
        os.environ["MINITOO_USAGE"] = "0"
        # The helper source and the legacy in-package binary are redirected too:
        # a binary built in the developer's own clone must not change the outcome.
        self.source = os.path.join(self.tmp, "src", native.SOURCE_NAME)
        os.makedirs(os.path.dirname(self.source))
        self.write_source("// v1\n")
        self.legacy = os.path.join(self.tmp, "pkg", "bin", native.HELPER_NAME)
        self.patch(native, "source_path", lambda: self.source)
        self.patch(native, "legacy_helper_path", lambda: self.legacy)

    def tearDown(self):
        for key in [k for k in os.environ if k.startswith("MINITOO_")]:
            del os.environ[key]
        os.environ.update(self._saved_env)
        shutil.rmtree(self.tmp, ignore_errors=True)

    def patch(self, target, name, value):
        p = mock.patch.object(target, name, value)
        p.start()
        self.addCleanup(p.stop)

    def write_source(self, text):
        with open(self.source, "w") as fh:
            fh.write(text)

    def write_settings(self, data):
        os.makedirs(os.path.dirname(self.settings), exist_ok=True)
        text = data if isinstance(data, str) else json.dumps(data, indent=2) + "\n"
        with open(self.settings, "w") as fh:
            fh.write(text)
        return text

    def read_settings(self):
        with open(self.settings) as fh:
            return fh.read()

    def backups(self):
        folder = os.path.dirname(self.settings)
        return sorted(n for n in os.listdir(folder) if ".bak-" in n) if os.path.isdir(folder) else []


class FakeCompiler:
    """Stands in for subprocess.run when native.build runs swiftc."""

    def __init__(self, returncode=0, stderr=""):
        self.returncode, self.stderr = returncode, stderr
        self.calls = []

    def __call__(self, argv, **kwargs):
        self.calls.append(list(argv))
        if self.returncode == 0:
            out = argv[argv.index("-o") + 1]
            with open(out, "w") as fh:
                fh.write("#!/bin/sh\nexit 64\n")
        return subprocess.CompletedProcess(argv, self.returncode, "", self.stderr)


# ---------------------------------------------------------------------------
# native helper: location, staleness, build
# ---------------------------------------------------------------------------
class NativeHelperTest(EnvCase):
    def setUp(self):
        super().setUp()
        self.compiler = FakeCompiler()

    def build(self, **kw):
        return native.build(swiftc=["xcrun", "--sdk", "macosx", "swiftc"], run=self.compiler, **kw)

    def test_builds_into_the_config_dir_with_a_stamp(self):
        self.assertEqual(native.status()["state"], "missing")
        self.assertEqual(native.helper_path(), native.user_helper_path())
        self.assertTrue(native.user_helper_path().startswith(os.environ["MINITOO_CONFIG_DIR"]))
        result = self.build()
        path = native.user_helper_path()
        self.assertEqual(result["path"], path)
        self.assertTrue(os.access(path, os.X_OK))
        argv = self.compiler.calls[0]
        self.assertEqual(argv[:5], ["xcrun", "--sdk", "macosx", "swiftc", "-O"])
        self.assertEqual(argv[argv.index("-framework") + 1], "IOBluetooth")
        self.assertEqual(argv[-1], self.source)
        self.assertNotEqual(argv[argv.index("-o") + 1], path)  # written aside, then moved into place
        with open(native.stamp_path(path)) as fh:
            self.assertEqual(json.load(fh)["source_sha256"], native.source_digest(self.source))
        self.assertEqual(native.status(), {"path": path, "legacy": False, "state": "ok", "detail": ""})
        self.assertEqual(sorted(os.listdir(os.path.dirname(path))), ["minitoo_send", "minitoo_send.stamp"])

    def test_stale_when_the_source_changes_whatever_the_file_times(self):
        self.build()
        self.write_source("// v2\n")
        future = os.path.getmtime(native.user_helper_path()) + 3600
        os.utime(native.user_helper_path(), (future, future))  # a newer binary is still stale
        st = native.status()
        self.assertEqual(st["state"], "stale")
        self.assertIn("another version", st["detail"])
        self.assertEqual(native.ensure(swiftc=["swiftc"], run=self.compiler)[0], "built")
        self.assertEqual(native.ensure(swiftc=["swiftc"], run=self.compiler)[0], "current")
        self.assertEqual(len(self.compiler.calls), 2)

    def test_no_stamp_means_stale(self):
        self.build()
        os.unlink(native.stamp_path(native.user_helper_path()))
        self.assertEqual(native.status()["state"], "stale")

    def test_not_executable_is_broken(self):
        self.build()
        os.chmod(native.user_helper_path(), 0o644)
        self.assertEqual(native.status()["state"], "broken")

    def test_legacy_binary_is_used_and_judged_by_mtime(self):
        os.makedirs(os.path.dirname(self.legacy))
        with open(self.legacy, "w") as fh:
            fh.write("#!/bin/sh\n")
        os.chmod(self.legacy, 0o755)
        os.utime(self.source, (1000, 1000))
        self.assertEqual(native.helper_path(), self.legacy)
        st = native.status()
        self.assertEqual((st["state"], st["legacy"]), ("ok", True))
        os.utime(self.source, None)  # source newer than the binary
        os.utime(self.legacy, (1000, 1000))
        self.assertEqual(native.status()["state"], "stale")
        self.build()  # a build in the config dir wins from now on
        self.assertEqual(native.helper_path(), native.user_helper_path())
        self.assertFalse(native.status()["legacy"])

    def test_compiler_failure_keeps_the_old_binary_and_explains(self):
        self.build()
        with open(native.user_helper_path()) as fh:
            before = fh.read()
        failing = FakeCompiler(returncode=1, stderr="minitoo_send.swift:3: error: cannot find 'x'\n")
        with self.assertRaises(native.BuildError) as ctx:
            native.build(swiftc=["swiftc"], run=failing)
        self.assertIn("swiftc failed", str(ctx.exception))
        self.assertIn("cannot find 'x'", ctx.exception.output)
        self.assertTrue(any("setup" in line for line in ctx.exception.fix))
        with open(native.user_helper_path()) as fh:
            self.assertEqual(fh.read(), before)
        self.assertEqual(sorted(os.listdir(os.path.dirname(native.user_helper_path()))),
                         ["minitoo_send", "minitoo_send.stamp"])  # no half-written leftovers

    def test_licence_prompt_gets_its_own_fix(self):
        failing = FakeCompiler(returncode=69, stderr="You have not agreed to the Xcode license agreements.")
        with self.assertRaises(native.BuildError) as ctx:
            native.build(swiftc=["swiftc"], run=failing)
        self.assertIn("sudo xcodebuild -license accept", ctx.exception.fix[0])

    def test_no_compiler_says_how_to_get_one(self):
        with mock.patch.object(native, "find_swiftc", return_value=(None, "no developer tools")):
            with self.assertRaises(native.BuildError) as ctx:
                native.build(run=self.compiler)
        self.assertIn("xcode-select --install", "\n".join(ctx.exception.fix))
        self.assertEqual(self.compiler.calls, [])

    def test_missing_source(self):
        os.unlink(self.source)
        with self.assertRaises(native.BuildError) as ctx:
            self.build()
        self.assertIn("Reinstall", ctx.exception.fix[0])

    def test_find_swiftc_on_macos_asks_xcode_select_and_xcrun(self):
        devdir = os.path.join(self.tmp, "Developer")
        os.makedirs(devdir)
        fake_swiftc = os.path.join(self.tmp, "swiftc")
        with open(fake_swiftc, "w") as fh:
            fh.write("#!/bin/sh\n")
        os.chmod(fake_swiftc, 0o755)
        calls = []

        def run(answers):
            def _run(argv, **kw):
                calls.append(argv)
                code, out, err = answers[argv[0]]
                return subprocess.CompletedProcess(argv, code, out, err)
            return _run

        found = native.find_swiftc(run({"xcode-select": (0, devdir + "\n", ""), "xcrun": (0, fake_swiftc + "\n", "")}),
                                   platform="darwin")
        self.assertEqual(found, (["xcrun", "--sdk", "macosx", "swiftc"], fake_swiftc))
        self.assertEqual(calls[1], ["xcrun", "--sdk", "macosx", "--find", "swiftc"])
        cmd, detail = native.find_swiftc(run({"xcode-select": (2, "", "unable to get active developer directory")}),
                                         platform="darwin")
        self.assertIsNone(cmd)
        self.assertIn("no developer tools", detail)
        cmd, detail = native.find_swiftc(run({"xcode-select": (0, devdir, ""), "xcrun": (1, "", "xcrun: error: x")}),
                                         platform="darwin")
        self.assertEqual((cmd, detail), (None, "xcrun: error: x"))

    def test_transport_runs_the_resolved_helper_and_points_to_setup(self):
        t = MacSwiftTransport("AA-BB-CC-DD-EE-FF")
        self.assertEqual(t.binary, native.user_helper_path())
        with self.assertRaises(TransportError) as ctx:
            t.connect()
        self.assertIn("minitoo-clawdmeter setup", str(ctx.exception))
        self.build()
        MacSwiftTransport("AA-BB-CC-DD-EE-FF").connect()  # found now: no error


# ---------------------------------------------------------------------------
# platforms
# ---------------------------------------------------------------------------
class PlatformsTest(unittest.TestCase):
    def test_normalize_mac(self):
        """One normalisation for setup, configure, discovery and the transports."""
        for given in (" aa:bb:cc:dd:ee:ff ", "AA-BB-CC-DD-EE-FF", "AABBCCDDEEFF"):
            self.assertEqual(config.normalize_mac(given), "AA-BB-CC-DD-EE-FF", given)
        for bad in ("", "AA-BB-CC-DD-EE", "AA-BB-CC-DD-EE-FG", "AABBCCDDEEF", None, 5):
            with self.assertRaises(ValueError, msg=repr(bad)):
                config.normalize_mac(bad)
        self.assertFalse(hasattr(platforms, "normalize_mac"))  # no second copy
        # discovery drops what is not an address instead of listing it
        odd = {"SPBluetoothDataType": [{"device_connected": [{"Odd": {"device_address": "not-a-mac"}}]}]}
        self.assertEqual(platforms.parse_system_profiler(odd), [])

    def test_system_profiler_and_minitoo_filter(self):
        devices = platforms.parse_system_profiler(SYSTEM_PROFILER)
        self.assertIn(("Divoom MiniToo-Audio", "AA-BB-CC-DD-EE-01", True), devices)
        self.assertIn(("Headphones", "AA-BB-CC-DD-EE-03", False), devices)
        self.assertEqual(platforms.minitoos(devices + [MINITOO]), [MINITOO])  # one per address
        self.assertEqual(platforms.parse_system_profiler({}), [])
        self.assertEqual(platforms.parse_system_profiler([1]), [])
        # the CLI keeps its old name for it
        self.assertEqual(cli.parse_bluetooth(SYSTEM_PROFILER), devices)

    def test_bluetoothctl(self):
        text = ("Device AA:BB:CC:DD:EE:01 Divoom MiniToo-Audio\n"
                "[CHG] Controller 00:11:22:33:44:55 Pairable: yes\n"
                "Device 11:22:33:44:55:66 Some Mouse\n")
        self.assertEqual(platforms.parse_bluetoothctl(text), [
            ("Divoom MiniToo-Audio", "AA-BB-CC-DD-EE-01", False), ("Some Mouse", "11-22-33-44-55-66", False)])

    def test_current(self):
        self.assertIsInstance(platforms.current("darwin"), platforms.MacOS)
        self.assertIsInstance(platforms.current("linux"), platforms.Linux)
        self.assertIsInstance(platforms.current("win32"), platforms.Windows)
        other = platforms.current("sunos5")
        self.assertIs(type(other), platforms.Platform)
        self.assertFalse(other.can_discover)
        self.assertIsNone(other.transport)
        self.assertIsNone(other.transport_problem("rfcomm"))  # nothing known: nothing refused
        with self.assertRaises(platforms.DiscoveryError):
            other.discover()

    def test_transport_problem(self):
        self.assertIsNone(platforms.MacOS().transport_problem("macos"))
        self.assertIn("does not work on macOS", platforms.MacOS().transport_problem("rfcomm"))
        self.assertIn("does not work on Linux", platforms.Linux().transport_problem("macos"))
        self.assertIsNone(platforms.Windows().transport_problem("windows"))
        self.assertIn("does not work on Windows", platforms.Windows().transport_problem("macos"))

    def test_macos_discover(self):
        ok = subprocess.CompletedProcess([], 0, json.dumps(SYSTEM_PROFILER), "")
        with mock.patch.object(platforms, "_run", return_value=ok) as run:
            self.assertIn(MINITOO[:2] + (True,), platforms.MacOS().discover())
        self.assertEqual(run.call_args[0][0], ["system_profiler", "SPBluetoothDataType", "-json"])
        for bad in (subprocess.CompletedProcess([], 1, "", "boom"), subprocess.CompletedProcess([], 0, "{oops", "")):
            with mock.patch.object(platforms, "_run", return_value=bad):
                with self.assertRaises(platforms.DiscoveryError):
                    platforms.MacOS().discover()

    def test_linux_discover_falls_back_to_paired_devices(self):
        answers = [subprocess.CompletedProcess([], 1, "", "Invalid command"),
                   subprocess.CompletedProcess([], 0, "Device AA:BB:CC:DD:EE:01 MiniToo\n", "")]
        with mock.patch.object(platforms, "_run", side_effect=answers) as run:
            self.assertEqual(platforms.Linux().discover(), [("MiniToo", "AA-BB-CC-DD-EE-01", False)])
        self.assertEqual([c[0][0] for c in run.call_args_list],
                         [["bluetoothctl", "devices", "Paired"], ["bluetoothctl", "paired-devices"]])


# ---------------------------------------------------------------------------
# hooks: the command of an installed package, dry runs, "already current"
# ---------------------------------------------------------------------------
class HookCommandTest(EnvCase):
    def test_venv_interpreter_is_kept_as_is(self):
        """In a venv (pipx), never swap bin/python for the Homebrew alias it links to."""
        venv_python = os.path.join(self.tmp, "venv", "bin", "python")
        with mock.patch.object(sys, "executable", venv_python), \
                mock.patch.object(sys, "prefix", os.path.join(self.tmp, "venv")), \
                mock.patch.object(sys, "base_prefix", "/opt/homebrew/opt/python@3.14"), \
                mock.patch.object(os.path, "realpath", lambda p: "/same/binary"), \
                mock.patch.object(os.path, "exists", lambda p: True):
            self.assertEqual(hooks._stable_python(), venv_python)  # noqa: SLF001
        with mock.patch.object(sys, "executable", "/opt/homebrew/opt/python@3.14/bin/python3.14"), \
                mock.patch.object(sys, "prefix", "/x"), mock.patch.object(sys, "base_prefix", "/x"), \
                mock.patch.object(os.path, "realpath", lambda p: "/same/binary"), \
                mock.patch.object(os.path, "exists", lambda p: True):
            self.assertEqual(hooks._stable_python(), "/opt/homebrew/bin/python3")  # noqa: SLF001

    def test_installed_package_without_console_script_uses_isolated_dash_m(self):
        """No launcher next to the package and no console script recorded for
        it: `python -I -m minitoo_clawdmeter hook` (isolated: never the
        working directory on sys.path)."""
        with mock.patch.object(launch, "LAUNCHER_NAME", "no-such-launcher"):
            command = hooks.hook_command()
        self.assertTrue(command.endswith(" -I -m minitoo_clawdmeter hook"), command)
        self.assertTrue(hooks.is_ours({"type": "command", "command": command}))

    def test_dry_run_writes_nothing(self):
        result = hooks.update_hooks(dry_run=True)
        self.assertTrue(result["changed"])
        self.assertFalse(os.path.exists(self.settings))
        text = self.write_settings({"model": "opus"})
        self.assertTrue(hooks.update_hooks(dry_run=True)["changed"])
        self.assertEqual(self.read_settings(), text)
        self.assertEqual(self.backups(), [])

    def test_is_current_ignores_position_but_not_command(self):
        self.assertFalse(hooks.is_current())
        hooks.update_hooks()
        self.assertTrue(hooks.is_current())
        data = json.loads(self.read_settings())
        data["hooks"]["Stop"].append({"hooks": [{"type": "command", "command": "afplay x.aiff"}]})
        self.write_settings(data)
        self.assertTrue(hooks.update_hooks(dry_run=True)["changed"])  # would move ours last...
        self.assertTrue(hooks.is_current())                            # ...but nothing is wrong
        self.assertFalse(hooks.is_current("/usr/bin/python3 /elsewhere/minitoo-clawdmeter hook"))
        self.assertEqual(hooks.installed_commands()["Stop"], [hooks.hook_command()])


class TemporaryLocationTest(unittest.TestCase):
    def test_detects_temporary_and_self_deleting_environments(self):
        temp = os.path.join(tempfile.gettempdir(), "x", "minitoo_clawdmeter")
        self.assertEqual(wizard.temporary_location([temp]), temp)
        for path in ("/Users/me/.local/pipx/.cache/0123abcd/bin/python",
                     "/Users/me/Library/Caches/pipx/0123/bin/python",
                     "/Users/me/.cache/uv/archive-v0/abc/bin/python",
                     "/tmp/minitoo/bin/python"):
            self.assertEqual(wizard.temporary_location(["/Users/me/src/minitoo", path]), path, path)
        for path in ("/Users/me/.local/pipx/venvs/minitoo-clawdmeter/bin/python",
                     "/Users/me/.local/share/uv/tools/minitoo-clawdmeter/bin/python",
                     "/Users/me/src/minitoo-clawdmeter/minitoo_clawdmeter", "", None):
            self.assertIsNone(wizard.temporary_location([path]), path)


# ---------------------------------------------------------------------------
# the setup command
# ---------------------------------------------------------------------------
class SetupCase(EnvCase):
    def setUp(self):
        super().setUp()
        self.platform = FakePlatform([MOUSE, MINITOO])
        self.compiler = FakeCompiler()
        self.swiftc_found = (["swiftc"], "/fake/swiftc")
        self.device_log = []
        self.device_fail = False
        self.patch(platforms, "current", lambda *a: self.platform)
        self.patch(native, "supported", lambda: True)
        self.patch(native, "find_swiftc", lambda *a, **k: self.swiftc_found)
        self.patch(native, "build", functools.partial(native.build, run=self.compiler))
        self.patch(sync, "open_device", lambda cfg: FakeDevice(self.device_log, self.device_fail))
        self.patch(wizard, "pillow_version", lambda: "12.0")
        self.patch(wizard, "temporary_location", lambda paths: None)

    def run_cli(self, *argv, answers=None):
        out, err = io.StringIO(), io.StringIO()
        stdin = TTYInput(answers) if answers is not None else io.StringIO("")
        code = 0
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err), \
                mock.patch.object(sys, "stdin", stdin):
            try:
                cli.main(list(argv))
            except SystemExit as exc:
                code = exc.code if isinstance(exc.code, int) else (0 if exc.code is None else 1)
                if isinstance(exc.code, str):
                    err.write(exc.code)
        return code, out.getvalue(), err.getvalue()

    def setup(self, *argv, answers=None):
        return self.run_cli("setup", *argv, answers=answers)

    def saved(self):
        with open(config.config_path()) as fh:
            return json.load(fh)


class SetupFlowTest(SetupCase):
    def test_one_minitoo_everything_then_nothing_on_a_second_run(self):
        code, out, err = self.setup("--yes")
        self.assertEqual(code, 0, out + err)
        for n, title in enumerate(["Requirements", "Bluetooth helper", "Device", "Config", "Device check",
                                   "Claude Code hooks"], 1):
            self.assertIn("[%d/6] %s" % (n, title), out)
        self.assertEqual(len(self.compiler.calls), 1)
        self.assertEqual(native.status()["state"], "ok")
        self.assertEqual(self.saved()["mac"], "AA-BB-CC-DD-EE-01")
        self.assertEqual(self.saved()["transport"], "macos")
        self.assertEqual(self.device_log, ["volume"])
        self.assertIn("answered", out)
        self.assertEqual(hooks.installed_commands(), {e: [hooks.hook_command()] for e in hooks.EVENTS})
        self.assertIn("Setup complete.", out)
        self.assertIn("Restart running Claude Code sessions", out)

        settings_before = self.read_settings()
        code, out, err = self.setup()  # not interactive, no --yes: nothing to confirm anyway
        self.assertEqual(code, 0, out + err)
        self.assertEqual(len(self.compiler.calls), 1)  # not rebuilt
        self.assertIn("up to date", out)
        self.assertIn("(already configured)", out)
        self.assertIn("unchanged:", out)
        self.assertIn("already installed", out)
        self.assertEqual(self.read_settings(), settings_before)
        self.assertEqual(self.backups(), [])
        self.assertNotIn("Restart running", out)

    def test_foreign_settings_are_kept_and_backed_up(self):
        self.write_settings({"model": "opus", "hooks": {"Stop": [{"hooks": [{"type": "command", "command": "x"}]}]}})
        code, out, _ = self.setup("--yes", "--no-ping")
        self.assertEqual(code, 0, out)
        data = json.loads(self.read_settings())
        self.assertEqual(data["model"], "opus")
        self.assertEqual(data["hooks"]["Stop"][0], {"hooks": [{"type": "command", "command": "x"}]})
        self.assertEqual(len(self.backups()), 1)
        self.assertIn("backup:", out)

    def test_hooks_need_an_explicit_yes(self):
        # interactive, Enter = default No
        code, out, _ = self.setup("--no-ping", answers="\n")
        self.assertEqual(code, 0, out)
        self.assertIn("[y/N]", out)
        self.assertIn("left untouched", out)
        self.assertFalse(os.path.exists(self.settings))
        self.assertIn("minitoo-clawdmeter install-hooks", out)
        # not interactive and no --yes: never touched
        code, out, _ = self.setup("--no-ping")
        self.assertIn("re-run with --yes", out)
        self.assertFalse(os.path.exists(self.settings))
        # --no-hooks: not even asked
        code, out, _ = self.setup("--no-ping", "--no-hooks", answers="y\n")
        self.assertNotIn("[y/N]", out)
        self.assertFalse(os.path.exists(self.settings))
        # an explicit yes
        code, out, _ = self.setup("--no-ping", answers="y\n")
        self.assertEqual(code, 0, out)
        self.assertTrue(hooks.is_current())

    def test_yes_and_no_hooks_are_exclusive(self):
        code, _, err = self.setup("--yes", "--no-hooks")
        self.assertEqual(code, 2)
        self.assertIn("not allowed with", err)

    def test_hooks_of_another_copy_are_replaced_after_confirmation(self):
        old = "/usr/bin/python3 /old/clone/minitoo-clawdmeter hook"
        hooks.update_hooks(command=old)
        code, out, _ = self.setup("--no-ping", answers="yes\n")
        self.assertEqual(code, 0, out)
        self.assertIn("replaces 6 minitoo-clawdmeter hook(s)", out)
        self.assertTrue(hooks.is_current())
        self.assertNotIn(old, self.read_settings())

    def test_unreadable_settings_are_reported_not_overwritten(self):
        self.write_settings('{"hooks": {broken')
        code, out, _ = self.setup("--yes", "--no-ping")
        self.assertEqual(code, 1)
        self.assertIn("refusing to touch it", out)
        self.assertIn("Fix that file", out)
        self.assertEqual(self.read_settings(), '{"hooks": {broken')
        self.assertEqual(self.saved()["mac"], "AA-BB-CC-DD-EE-01")  # the earlier steps were done

    def test_temporary_location_never_gets_hooks(self):
        self.patch(wizard, "temporary_location", lambda paths: "/tmp/pipx-run/minitoo_clawdmeter")
        code, out, _ = self.setup("--yes", "--no-ping")
        self.assertEqual(code, 1)
        self.assertIn("temporary location", out)
        self.assertIn("pipx install", out)
        self.assertFalse(os.path.exists(self.settings))

    def test_ping_failure_is_reported_and_setup_goes_on(self):
        self.device_fail = True
        code, out, _ = self.setup("--yes")
        self.assertEqual(code, 1)
        self.assertIn("did not answer", out)
        self.assertIn("could not open RFCOMM", out)
        self.assertIn("Divoom app", out)
        self.assertIn("FakeOS may ask for Bluetooth access.", out)
        self.assertIn("minitoo-clawdmeter doctor", out)
        self.assertTrue(hooks.is_current())  # hooks still installed
        self.assertIn("Setup finished with 1 problem(s)", out)
        self.assertNotIn("Traceback", out)

    def test_no_ping(self):
        code, out, _ = self.setup("--yes", "--no-ping")
        self.assertEqual(code, 0, out)
        self.assertEqual(self.device_log, [])
        self.assertIn("--no-ping", out)


class SetupDeviceTest(SetupCase):
    def test_several_minitoos_without_a_terminal_list_the_mac_flags(self):
        self.platform.devices = [MINITOO, MINITOO_2]
        code, out, _ = self.setup("--yes")
        self.assertEqual(code, 1)
        self.assertIn("2 MiniToo devices are paired", out)
        self.assertIn("setup --mac AA-BB-CC-DD-EE-01", out)
        self.assertIn("setup --mac AA-BB-CC-DD-EE-02", out)
        self.assertIn("Setup stopped at step 3 (Device)", out)
        self.assertFalse(config.file_exists())
        self.assertFalse(os.path.exists(self.settings))

    def test_several_minitoos_ask_which_one(self):
        self.platform.devices = [MINITOO, MOUSE, MINITOO_2]
        code, out, _ = self.setup("--no-ping", answers="7\n2\ny\n")
        self.assertEqual(code, 0, out)
        self.assertIn("1) Divoom MiniToo-Audio", out)
        self.assertIn("Please type a number from 1 to 2", out)
        self.assertEqual(self.saved()["mac"], "AA-BB-CC-DD-EE-02")
        # next time the configured one is kept without asking
        code, out, _ = self.setup("--no-ping")
        self.assertEqual(code, 0, out)
        self.assertIn("MiniToo kitchen AA-BB-CC-DD-EE-02 (already configured)", out)

    def test_typing_a_mac_is_accepted_when_choosing(self):
        self.platform.devices = [MINITOO, MINITOO_2]
        code, out, _ = self.setup("--no-ping", "--no-hooks", answers="aa:bb:cc:dd:ee:09\n")
        self.assertEqual(code, 0, out)
        self.assertEqual(self.saved()["mac"], "AA-BB-CC-DD-EE-09")

    def test_a_single_new_minitoo_replaces_the_configured_one(self):
        config.save(mac="AA-BB-CC-DD-EE-77")
        code, out, _ = self.setup("--no-ping", "--no-hooks")
        self.assertEqual(code, 0, out)
        self.assertIn("(replaces AA-BB-CC-DD-EE-77)", out)
        self.assertEqual(self.saved()["mac"], "AA-BB-CC-DD-EE-01")

    def test_none_paired(self):
        self.platform.devices = [MOUSE]
        code, out, _ = self.setup("--yes")
        self.assertEqual(code, 1)
        self.assertIn("no paired Bluetooth device is named MiniToo", out)
        self.assertIn("Pair it in FakeOS Bluetooth settings.", out)
        self.assertIn("setup --mac AA-BB-CC-DD-EE-FF", out)
        self.assertFalse(config.file_exists())
        # with a terminal, the user can point at the renamed device
        code, out, _ = self.setup("--no-ping", "--no-hooks", answers="1\n")
        self.assertEqual(code, 0, out)
        self.assertEqual(self.saved()["mac"], MOUSE.mac)

    def test_none_paired_but_one_configured_is_kept(self):
        self.platform.devices = []
        config.save(mac="AA-BB-CC-DD-EE-77")
        code, out, _ = self.setup("--no-ping", "--no-hooks")
        self.assertEqual(code, 0, out)
        self.assertIn("keeping the configured AA-BB-CC-DD-EE-77", out)

    def test_discovery_error_then_typed_mac(self):
        self.platform.error = "system_profiler failed: boom"
        code, out, _ = self.setup("--no-ping", "--no-hooks", answers="\n")
        self.assertEqual(code, 1)
        self.assertIn("could not list paired devices: system_profiler failed: boom", out)
        code, out, _ = self.setup("--no-ping", "--no-hooks", answers="AA-BB-CC-DD-EE-05\n")
        self.assertEqual(code, 0, out)
        self.assertEqual(self.saved()["mac"], "AA-BB-CC-DD-EE-05")

    def test_platform_without_discovery_needs_the_address(self):
        self.platform.can_discover = False
        code, out, _ = self.setup("--yes")
        self.assertEqual(code, 1)
        self.assertIn("without its address", out)
        self.assertEqual(self.platform.calls, 0)

    def test_mac_flag_skips_discovery_and_is_validated(self):
        code, out, _ = self.setup("--mac", "aa:bb:cc:dd:ee:10", "--no-ping", "--no-hooks")
        self.assertEqual(code, 0, out)
        self.assertEqual(self.platform.calls, 0)
        self.assertEqual(self.saved()["mac"], "AA-BB-CC-DD-EE-10")
        code, out, _ = self.setup("--mac", "kitchen", "--no-ping")
        self.assertEqual(code, 1)
        self.assertIn("is not a Bluetooth address", out)

    def test_channel_flag_is_saved(self):
        code, out, _ = self.setup("--channel", "3", "--no-ping", "--no-hooks")
        self.assertEqual(code, 0, out)
        self.assertEqual(self.saved()["channel"], 3)

    def test_broken_config_file_is_moved_aside(self):
        os.makedirs(config.config_dir(), exist_ok=True)
        with open(config.config_path(), "w") as fh:
            fh.write("{not json")
        code, out, _ = self.setup("--no-ping", "--no-hooks")
        self.assertEqual(code, 0, out)
        self.assertIn("was not valid JSON", out)
        self.assertEqual(self.saved()["mac"], "AA-BB-CC-DD-EE-01")
        moved = [n for n in os.listdir(config.config_dir()) if n.startswith("config.json.bak-")]
        self.assertEqual(len(moved), 1)


class SetupRequirementsTest(SetupCase):
    def assert_nothing_changed(self):
        self.assertFalse(config.file_exists())
        self.assertFalse(os.path.exists(self.settings))
        self.assertEqual(self.compiler.calls, [])
        self.assertEqual(self.device_log, [])

    def test_missing_pillow_stops_first(self):
        self.patch(wizard, "pillow_version", lambda: None)
        code, out, _ = self.setup("--yes")
        self.assertEqual(code, 1)
        self.assertIn("Pillow is not installed for %s" % sys.executable, out)
        self.assertIn("-m pip install Pillow", out)
        self.assertIn("pipx install git+https://github.com/cortinadev/minitoo-clawdmeter", out)
        self.assertIn("Setup stopped at step 1 (Requirements)", out)
        self.assert_nothing_changed()

    def test_old_python_stops_first(self):
        self.patch(wizard, "MIN_PYTHON", (99, 0))
        code, out, _ = self.setup("--yes")
        self.assertEqual(code, 1)
        self.assertIn("is too old (99.0 or newer is needed)", out)
        self.assert_nothing_changed()

    def test_missing_compiler_stops_with_the_xcode_hint(self):
        self.swiftc_found = (None, "no developer tools installed")
        code, out, _ = self.setup("--yes")
        self.assertEqual(code, 1)
        self.assertIn("Swift compiler not found (no developer tools installed)", out)
        self.assertIn("xcode-select --install", out)
        self.assert_nothing_changed()

    def test_compiler_only_needed_when_something_must_be_built(self):
        native.build(swiftc=["swiftc"])
        self.swiftc_found = (None, "no developer tools installed")
        code, out, _ = self.setup("--yes", "--no-ping")
        self.assertEqual(code, 0, out)
        self.assertIn("Swift compiler: not needed", out)

    def test_stale_helper_is_kept_when_there_is_no_compiler(self):
        native.build(swiftc=["swiftc"])
        self.write_source("// v2\n")
        self.swiftc_found = (None, "no developer tools installed")
        code, out, _ = self.setup("--yes", "--no-ping")
        self.assertEqual(code, 0, out)
        self.assertIn("keeping the existing helper", out)
        self.assertIn("out of date, kept:", out)
        self.assertEqual(len(self.compiler.calls), 1)

    def test_helper_rebuilt_when_its_source_changed_or_asked(self):
        self.setup("--yes", "--no-ping")
        self.write_source("// v2\n")
        code, out, _ = self.setup("--yes", "--no-ping")
        self.assertEqual(code, 0, out)
        self.assertIn("built from another version", out)
        self.assertEqual(len(self.compiler.calls), 2)
        code, out, _ = self.setup("--yes", "--no-ping", "--rebuild")
        self.assertIn("rebuild requested", out)
        self.assertEqual(len(self.compiler.calls), 3)

    def test_compile_error_shows_the_output_and_stops(self):
        self.compiler.returncode, self.compiler.stderr = 1, "minitoo_send.swift:9: error: no such module 'IOBluetooth'"
        code, out, _ = self.setup("--yes")
        self.assertEqual(code, 1)
        self.assertIn("swiftc failed (exit 1)", out)
        self.assertIn("no such module 'IOBluetooth'", out)
        self.assertIn("xcode-select --install", out)
        self.assertIn("Setup stopped at step 2 (Bluetooth helper)", out)
        self.assertFalse(config.file_exists())

    def test_transport_that_cannot_work_here(self):
        code, out, _ = self.setup("--transport", "rfcomm", "--yes")
        self.assertEqual(code, 1)
        self.assertIn("the rfcomm transport does not work on FakeOS", out)
        self.assertIn("--transport macos", out)

    def test_platform_without_helper_skips_the_build(self):
        self.platform.transport, self.platform.transports = "rfcomm", ("rfcomm",)
        self.swiftc_found = (None, "never asked")
        code, out, _ = self.setup("--yes", "--no-ping")
        self.assertEqual(code, 0, out)
        self.assertIn("[skip] not needed with the rfcomm transport", out)
        self.assertEqual(self.compiler.calls, [])
        self.assertEqual(self.saved()["transport"], "rfcomm")

    def test_macos_transport_outside_macos(self):
        self.patch(native, "supported", lambda: False)
        code, out, _ = self.setup("--yes")
        self.assertEqual(code, 1)
        self.assertIn("only works on macOS", out)


# ---------------------------------------------------------------------------
# other commands point to setup
# ---------------------------------------------------------------------------
class PointsToSetupTest(SetupCase):
    def test_device_commands_without_a_mac(self):
        for argv in (("show", "idle"), ("brightness", "10"), ("test", "--delay", "0")):
            code, _, err = self.run_cli(*argv)
            self.assertEqual(code, 1, argv)
            self.assertIn("minitoo-clawdmeter setup", err)

    def test_sync_without_a_mac(self):
        code, _, err = self.run_cli("sync")
        self.assertEqual(code, 1)
        self.assertIn("minitoo-clawdmeter setup", err)

    def test_status_and_doctor(self):
        code, out, _ = self.run_cli("status")
        self.assertIn("NOT CONFIGURED (run: minitoo-clawdmeter setup)", out)
        self.assertIn("not created yet; run: minitoo-clawdmeter setup", out)
        code, out, _ = self.run_cli("doctor", "--no-ping")
        self.assertEqual(code, 1)
        self.assertIn("native helper", out)
        self.assertIn("missing (run: minitoo-clawdmeter setup)", out)
        self.assertIn("device MAC", out)
        self.assertNotIn("tools/build_native.sh", out)
        for line in out.splitlines():
            if "[FAIL]" in line or "[WARN]" in line:
                self.assertIn("setup", line)

    def test_doctor_reports_the_helper_and_hooks_of_another_copy(self):
        native.build(swiftc=["swiftc"])
        hooks.update_hooks(command="/usr/bin/python3 /old/clone/minitoo-clawdmeter hook")
        code, out, _ = self.run_cli("doctor", "--no-ping")
        self.assertIn("[OK  ] native helper: %s" % native.user_helper_path(), out)
        self.assertIn("[WARN] hook command: the hooks do not run this copy", out)
        hooks.update_hooks()
        code, out, _ = self.run_cli("doctor", "--no-ping")
        self.assertNotIn("hook command", out)
        self.write_source("// v2\n")
        code, out, _ = self.run_cli("doctor", "--no-ping")
        self.assertIn("[WARN] native helper", out)
        self.assertIn("rebuild it: minitoo-clawdmeter setup", out)

    def test_missing_pillow_message(self):
        exc = ModuleNotFoundError("No module named 'PIL'", name="PIL")
        self.assertTrue(cli._missing_pillow(exc))  # noqa: SLF001
        self.assertFalse(cli._missing_pillow(ModuleNotFoundError("x", name="numpy")))  # noqa: SLF001

        def action():
            raise exc
        err = io.StringIO()
        with contextlib.redirect_stderr(err), self.assertRaises(SystemExit):
            cli._run_device(action, "show")  # noqa: SLF001
        self.assertIn("Pillow is not installed", err.getvalue())
        self.assertIn("-m pip install Pillow", err.getvalue())

    def test_list_devices_suggests_setup(self):
        with mock.patch.object(cli, "_bluetooth_devices", return_value=[MOUSE, MINITOO]):
            code, out, _ = self.run_cli("list-devices")
        self.assertIn("minitoo-clawdmeter setup --mac AA-BB-CC-DD-EE-01", out)
        self.assertIn("configure --mac AA-BB-CC-DD-EE-01", out)

    def test_list_devices_discovery_error_is_one_line(self):
        self.platform.error = "system_profiler failed: boom"
        code, _, err = self.run_cli("list-devices")
        self.assertEqual(code, 1)
        self.assertIn("system_profiler failed: boom", err)
        self.assertIn("--mac", err)

    def test_build_helper_command(self):
        code, out, err = self.run_cli("build-helper")
        self.assertEqual(code, 0, err)
        self.assertIn("Built %s" % native.user_helper_path(), out)
        code, out, _ = self.run_cli("build-helper")
        self.assertIn("Helper up to date", out)
        self.assertEqual(len(self.compiler.calls), 1)
        code, out, _ = self.run_cli("build-helper", "--force")
        self.assertEqual(len(self.compiler.calls), 2)
        self.compiler.returncode, self.compiler.stderr = 1, "error: nope"
        code, _, err = self.run_cli("build-helper", "--force")
        self.assertEqual(code, 1)
        self.assertIn("error: nope", err)
        self.assertIn("setup", err)
        self.patch(native, "supported", lambda: False)
        code, _, err = self.run_cli("build-helper")
        self.assertEqual(code, 1)
        self.assertIn("only used on macOS", err)


# ---------------------------------------------------------------------------
# packaging
# ---------------------------------------------------------------------------
class PackagingTest(unittest.TestCase):
    def read(self, *parts):
        with open(os.path.join(ROOT, *parts)) as fh:
            return fh.read()

    def test_pyproject(self):
        text = self.read("pyproject.toml")
        try:
            import tomllib
        except ImportError:  # Python < 3.11: a plain text check is enough
            self.assertIn('minitoo-clawdmeter = "minitoo_clawdmeter.cli:main"', text)
            self.assertRegex(text, r'minitoo_clawdmeter = \["minitoo_send\.swift"\]')
            return
        data = tomllib.loads(text)
        self.assertEqual(data["project"]["scripts"]["minitoo-clawdmeter"], "minitoo_clawdmeter.cli:main")
        self.assertTrue(any(re.match(r"Pillow\b", d) for d in data["project"]["dependencies"]))
        setuptools_cfg = data["tool"]["setuptools"]
        self.assertIn(native.SOURCE_NAME, setuptools_cfg["package-data"]["minitoo_clawdmeter"])
        excluded = setuptools_cfg["exclude-package-data"]["minitoo_clawdmeter"]
        self.assertIn("clawd_animations.json", excluded)
        self.assertIn("bin/*", excluded)

    def test_the_swift_source_lives_inside_the_package(self):
        self.assertEqual(native.source_path(), os.path.join(ROOT, "minitoo_clawdmeter", native.SOURCE_NAME))
        self.assertTrue(os.path.isfile(native.source_path()))
        self.assertFalse(os.path.exists(os.path.join(ROOT, "tools", native.SOURCE_NAME)))  # one copy only

    def test_build_native_script_delegates_to_the_cli(self):
        script = self.read("tools", "build_native.sh")
        self.assertIn("build-helper --force", script)
        mode = os.stat(os.path.join(ROOT, "tools", "build_native.sh")).st_mode
        self.assertTrue(mode & stat.S_IXUSR)


if __name__ == "__main__":
    unittest.main()
