"""Release checks for 1.0.0: the real hook -> detached sync -> macOS transport
chain, and the hook command of a pip/pipx install, run as Claude Code runs it.

Everything runs in temporary folders: a temporary MINITOO_CONFIG_DIR and HOME,
a placeholder MAC, and a FAKE native helper (a Python script that records its
runs and answers like the real one). No Bluetooth, never the real
~/.claude/settings.json. No network either, except PipInstallTest, which is
skipped unless MINITOO_TEST_PIP_INSTALL=1 (pip may download setuptools).

The defects these checks found while validating 1.0.0 (a pip/pipx install
importing modules from the project folder; uninstall-hooks deleting empty
event lists and an empty "hooks" it had not created) are fixed; the tests now
guard against them.
"""

import json
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
import textwrap
import time
import unittest
import venv

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from minitoo_clawdmeter import hooks  # noqa: E402

PLACEHOLDER_MAC = "AA-BB-CC-DD-EE-FF"
POSIX_ONLY = unittest.skipIf(sys.platform == "win32", "POSIX only (sh, #! helper); Windows is simulated in test_windows.py")

try:
    import PIL  # noqa: F401
    HAVE_PIL = True
except ImportError:
    HAVE_PIL = False

# Answers like minitoo_send after a successful animation job; records argv,
# the capture env var and timing next to itself. Never touches Bluetooth.
FAKE_HELPER = textwrap.dedent('''\
    #!{python}
    import json, os, sys, time
    here = os.path.dirname(os.path.abspath(__file__))
    start = time.time()
    time.sleep(0.05)
    with open(os.path.join(here, "runs.jsonl"), "a") as fh:
        fh.write(json.dumps({{"argv": sys.argv[1:], "start": start, "end": time.time(),
                              "capture": os.environ.get("MINITOO_SEND_CAPTURE")}}) + "\\n")
    print("RX 010700048b550001ec0002")
    print("RX 01090004bd5513010500380102")
    print("RESULT ok=1 code=0 stage=done packets=3 attempts=1 open_ms=1 sent=3 "
          "announce_ack=1 final_ack=1 keepalives=0 total_ms=5", flush=True)
''')


def _minimal_env(**extra):
    """The environment of a hook run: PATH and HOME only, plus ours."""
    env = {"PATH": "/usr/bin:/bin", "MINITOO_USAGE": "0", "MINITOO_CLAWDMETER_ANIMATIONS": "off"}
    env.update(extra)
    return env


class TempDirCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="minitoo-release-")
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def path(self, *parts):
        return os.path.join(self.tmp, *parts)

    def write(self, path, text):
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(text)
        return path


# ---------------------------------------------------------------------------
# hook -> detached sync -> MacSwiftTransport -> (fake) helper, end to end
# ---------------------------------------------------------------------------
@POSIX_ONLY
@unittest.skipUnless(HAVE_PIL, "the real sync renders with Pillow")
class EndToEndFakeHelperTest(TempDirCase):
    """What runs in real use on macOS, from the hook command down to the helper
    process, with only the helper replaced. Covers both helper locations: the
    config folder (setup / build-helper) and the old one inside a clone."""

    def make_clone(self, name):
        clone = self.path(name)
        shutil.copytree(os.path.join(ROOT, "minitoo_clawdmeter"), os.path.join(clone, "minitoo_clawdmeter"),
                        ignore=shutil.ignore_patterns("__pycache__", "bin", "clawd_animations.json"))
        shutil.copy2(os.path.join(ROOT, "minitoo-clawdmeter"), clone)
        return clone

    def install_fake_helper(self, folder):
        helper = self.write(os.path.join(folder, "minitoo_send"), FAKE_HELPER.format(python=sys.executable))
        os.chmod(helper, 0o755)
        return os.path.join(folder, "runs.jsonl")

    def run_flow(self, clone, cfg, runs_file):
        os.makedirs(cfg, exist_ok=True)
        with open(os.path.join(cfg, "config.json"), "w") as fh:
            json.dump({"transport": "macos", "mac": PLACEHOLDER_MAC, "usage": False}, fh)
        # exactly the shape install-hooks writes for a clone (quoted: the folder has spaces)
        command = "%s %s hook" % (sys.executable, "'%s'" % os.path.join(clone, "minitoo-clawdmeter"))
        env = _minimal_env(HOME=self.path("home"), MINITOO_CONFIG_DIR=cfg)
        project = self.path("project")
        os.makedirs(project, exist_ok=True)
        payload = json.dumps({"hook_event_name": "UserPromptSubmit", "session_id": "e2e-1", "cwd": project})
        start = time.monotonic()
        proc = subprocess.run(["/bin/sh", "-c", command], input=payload.encode(), env=env, cwd=project,
                              capture_output=True, timeout=30)
        hook_s = time.monotonic() - start
        self.assertEqual((proc.returncode, proc.stdout, proc.stderr), (0, b"", b""))
        self.assertLess(hook_s, 5, "the hook must not wait for the send")
        state_file = os.path.join(cfg, "sync_state.json")
        deadline = time.time() + 30
        while time.time() < deadline:
            try:
                with open(state_file) as fh:
                    sent = json.load(fh)
                if sent.get("scene"):
                    break
            except (OSError, ValueError):
                pass
            time.sleep(0.05)
        else:
            log = os.path.join(cfg, "minitoo-clawdmeter.log")
            self.fail("nothing was sent; log: %s" % (open(log).read() if os.path.exists(log) else "(none)"))
        self.assertEqual(sent["scene"]["state"], "working")
        self.assertEqual(sent["scene"]["counts"], {"working": 1, "waiting": 0, "idle": 0})
        self.assertNotIn("error", sent)
        with open(runs_file) as fh:
            runs = [json.loads(line) for line in fh]
        self.assertEqual(len(runs), 1)
        self.assertEqual(runs[0]["argv"][0], PLACEHOLDER_MAC)
        self.assertIsNone(runs[0]["capture"], "a normal send must not ask the helper for capture mode")

    def test_helper_in_the_config_folder(self):
        clone = self.make_clone("clone with spaces")
        cfg = self.path("cfg")
        runs = self.install_fake_helper(os.path.join(cfg, "bin"))
        self.run_flow(clone, cfg, runs)

    def test_old_helper_inside_a_clone_still_works(self):
        """A clone set up before `setup` existed: binary in minitoo_clawdmeter/bin,
        nothing in <config>/bin."""
        clone = self.make_clone("old clone")
        runs = self.install_fake_helper(os.path.join(clone, "minitoo_clawdmeter", "bin"))
        cfg = self.path("cfg")
        self.run_flow(clone, cfg, runs)
        self.assertFalse(os.path.exists(os.path.join(cfg, "bin")))


# ---------------------------------------------------------------------------
# the hook command of a clone, wherever the clone lives
# ---------------------------------------------------------------------------
@POSIX_ONLY
class CloneHookCommandTest(TempDirCase):
    """The quoting of a clone's hook command, in folders with spaces and other
    awkward characters built on purpose (test_hooks only checks the checkout
    the tests run from, wherever it is)."""

    def test_command_runs_from_awkward_folders(self):
        for name in ("Divoom Minitoo Clawdmeter", "it's here", "ñandú dir", "$HOME and `x`"):
            with self.subTest(folder=name):
                clone = self.path(name)
                os.makedirs(clone)
                os.symlink(os.path.join(ROOT, "minitoo_clawdmeter"), os.path.join(clone, "minitoo_clawdmeter"))
                shutil.copy2(os.path.join(ROOT, "minitoo-clawdmeter"), clone)
                out = subprocess.run(
                    [sys.executable, "-c", "import sys; sys.path.insert(0, sys.argv[1]); "
                     "from minitoo_clawdmeter import hooks; print(hooks.hook_command())", clone],
                    capture_output=True, text=True, check=True, cwd=self.tmp)
                command = out.stdout.strip()
                self.assertTrue(hooks.is_ours({"type": "command", "command": command}), command)
                cfg = self.path("cfg-%d" % len(os.listdir(self.tmp)))
                payload = json.dumps({"hook_event_name": "SessionStart", "session_id": "q1", "cwd": "/x"})
                proc = subprocess.run(["/bin/sh", "-c", command], input=payload.encode(), capture_output=True,
                                      cwd=self.tmp, timeout=30,
                                      env=_minimal_env(HOME=self.path("home"), MINITOO_CONFIG_DIR=cfg))
                self.assertEqual((proc.returncode, proc.stderr), (0, b""))
                self.assertTrue(os.path.isfile(os.path.join(cfg, "sessions", "q1.json")), command)


# ---------------------------------------------------------------------------
# the hook command of a pip / pipx install
# ---------------------------------------------------------------------------
# What pip writes as a console script when the interpreter's path has spaces
# (otherwise just `#!<python>`): a shell line that re-runs the file with that
# interpreter, and that is also valid Python.
PIP_CONSOLE_SCRIPT = textwrap.dedent("""\
    #!/bin/sh
    '''exec' "{python}" "$0" "$@"
    ' '''
    # -*- coding: utf-8 -*-
    import re
    import sys
    from minitoo_clawdmeter.cli import main
    if __name__ == '__main__':
        sys.argv[0] = re.sub(r'(-script\\.pyw|\\.exe)?$', '', sys.argv[0])
        sys.exit(main())
""")


class InstalledCopyCase(TempDirCase):
    """An installed copy (pipx, pip in a venv) has no launcher next to the
    package. Claude Code runs hooks with the project folder as working
    directory, and `python -m` puts the working directory FIRST on sys.path:
    a project that contains a `json.py` (or `typing.py`, `random.py`, ...) or
    a `minitoo_clawdmeter/` folder (this repository itself, any fork, an old
    clone) would replace modules the hook imports, and the detached sync
    inherits that working directory. Here the project folder holds both traps;
    importing either one leaves a marker file and exits."""

    python = None  # the environment's interpreter (set by subclasses)

    def setUp(self):
        super().setUp()
        self.marker = self.path("SHADOWED")
        self.project = self.path("some project")
        shadow = "open(%r, 'a').write(__name__ + '\\n')\nraise SystemExit('project module imported')\n" % self.marker
        self.write(os.path.join(self.project, "json.py"), shadow)
        self.write(os.path.join(self.project, "minitoo_clawdmeter", "__init__.py"), shadow)
        self.cfg = self.path("cfg")

    def installed(self, expression):
        """Evaluate `expression` (hooks / sync imported) in the environment, from a neutral folder."""
        code = "import json; from minitoo_clawdmeter import hooks, sync; print(json.dumps(%s))" % expression
        out = subprocess.run([self.python, "-c", code], capture_output=True, text=True, check=True,
                             cwd=self.tmp, env=_minimal_env(HOME=self.path("home")))
        return json.loads(out.stdout)

    def check_hook_runs_from_the_project_folder(self):
        """The generated hook command, run as Claude Code runs it: sh -c, a
        minimal environment, the project folder as working directory."""
        command = self.installed("hooks.hook_command()")
        self.assertTrue(hooks.is_ours({"type": "command", "command": command}), command)
        payload = json.dumps({"hook_event_name": "SessionStart", "session_id": "p1", "cwd": self.project})
        proc = subprocess.run(["/bin/sh", "-c", command], input=payload.encode(), cwd=self.project,
                              env=_minimal_env(HOME=self.path("home"), MINITOO_CONFIG_DIR=self.cfg),
                              capture_output=True, timeout=30)
        self.assertFalse(os.path.exists(self.marker), "the hook imported a module from the project folder")
        self.assertEqual((proc.returncode, proc.stderr), (0, b""))
        self.assertTrue(os.path.isfile(os.path.join(self.cfg, "sessions", "p1.json")))
        return command

    def check_sync_runs_from_the_project_folder(self):
        """The detached sync inherits the hook's working directory. No MAC is
        configured, so it stops before any device access."""
        argv, env = self.installed("sync._cli_command('sync')")
        env = dict(_minimal_env(HOME=self.path("home"), MINITOO_CONFIG_DIR=self.cfg),
                   **{k: v for k, v in env.items() if k == "PYTHONPATH"})
        proc = subprocess.run(argv, cwd=self.project, env=env, capture_output=True, timeout=60)
        self.assertFalse(os.path.exists(self.marker), "the sync imported a module from the project folder")
        self.assertNotIn(b"project module imported", proc.stderr)
        return argv


class VenvCase(InstalledCopyCase):
    """A throwaway virtual environment (no pip: fast) with this package
    "installed": linked into its site-packages, with no launcher next to it.
    Pillow is not needed on the hook path."""

    @classmethod
    def setUpClass(cls):
        cls.env_dir = tempfile.mkdtemp(prefix="minitoo-release-venv-")
        try:
            venv.EnvBuilder(with_pip=False, symlinks=True).create(cls.env_dir)
            cls.python = os.path.join(cls.env_dir, "bin", "python")
            cls.purelib = subprocess.run(
                [cls.python, "-c", "import sysconfig; print(sysconfig.get_paths()['purelib'])"],
                capture_output=True, text=True, check=True).stdout.strip()
        except Exception as exc:  # noqa: BLE001
            shutil.rmtree(cls.env_dir, ignore_errors=True)
            raise unittest.SkipTest("cannot create a virtual environment here: %s" % exc)
        os.symlink(os.path.join(ROOT, "minitoo_clawdmeter"), os.path.join(cls.purelib, "minitoo_clawdmeter"))

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.env_dir, ignore_errors=True)


@POSIX_ONLY
class InstalledHookCommandTest(VenvCase):
    """Installed without a console script (none recorded for it): the hook
    runs `<venv python> -I -m minitoo_clawdmeter hook`, and the sync the same
    way; isolated mode keeps the working directory off sys.path."""

    def test_precondition_installed_form(self):
        self.assertIn(" -I -m minitoo_clawdmeter hook", self.installed("hooks.hook_command()"))

    def test_hook_command_ignores_modules_in_the_project_folder(self):
        self.check_hook_runs_from_the_project_folder()

    def test_spawned_sync_ignores_modules_in_the_project_folder(self):
        argv = self.check_sync_runs_from_the_project_folder()
        self.assertEqual(argv[1:], ["-I", "-m", "minitoo_clawdmeter", "sync"])


@POSIX_ONLY
class ConsoleScriptHookCommandTest(VenvCase):
    """Installed the way pip, pipx and uv install it: a console script in the
    environment's bin folder, listed in the RECORD of the package's
    .dist-info. The hook runs `<venv python> <venv>/bin/minitoo-clawdmeter
    hook` (the script's folder goes on sys.path, not the working directory)."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.script = os.path.join(cls.env_dir, "bin", "minitoo-clawdmeter")
        with open(cls.script, "w", encoding="utf-8") as fh:
            fh.write(PIP_CONSOLE_SCRIPT.format(python=cls.python))
        os.chmod(cls.script, 0o755)
        dist_info = os.path.join(cls.purelib, "minitoo_clawdmeter-1.0.0.dist-info")
        os.makedirs(dist_info)
        with open(os.path.join(dist_info, "RECORD"), "w", encoding="utf-8") as fh:
            fh.write("%s,sha256=x,1\nminitoo_clawdmeter/__init__.py,sha256=y,2\n"
                     "minitoo_clawdmeter-1.0.0.dist-info/RECORD,,\n" % os.path.relpath(cls.script, cls.purelib))

    def test_command_runs_the_console_script(self):
        argv = shlex.split(self.installed("hooks.hook_command()"))
        self.assertEqual([os.path.realpath(a) for a in argv[:2]] + argv[2:],
                         [os.path.realpath(self.python), os.path.realpath(self.script), "hook"])
        # the venv's own interpreter path, not the one its bin/python links to
        self.assertEqual(os.path.realpath(os.path.dirname(argv[0])), os.path.realpath(os.path.dirname(self.python)))

    def test_hook_command_ignores_modules_in_the_project_folder(self):
        self.check_hook_runs_from_the_project_folder()

    def test_spawned_sync_ignores_modules_in_the_project_folder(self):
        argv = self.check_sync_runs_from_the_project_folder()
        self.assertEqual(argv[1:], [self.script, "sync"])

    def test_hooks_of_the_old_dash_m_form_are_replaced(self):
        """Hooks written by an earlier version (`python -m ...`) are ours: a
        reinstall swaps them for the new command instead of adding a second one."""
        old = "%s -m minitoo_clawdmeter hook" % shlex.quote(self.python)
        settings = self.write(self.path("claude", "settings.json"), json.dumps(
            {"hooks": {e: [{"hooks": [{"type": "command", "command": old}]}] for e in hooks.EVENTS}}))
        command = self.installed("hooks.hook_command()")
        saved = os.environ.get("MINITOO_CONFIG_DIR")
        os.environ["MINITOO_CONFIG_DIR"] = self.cfg
        try:
            result = hooks.update_hooks(path=settings, command=command)
        finally:
            os.environ.pop("MINITOO_CONFIG_DIR")
            if saved is not None:
                os.environ["MINITOO_CONFIG_DIR"] = saved
        self.assertEqual(result["removed"], len(hooks.EVENTS))
        self.assertEqual(hooks.installed_commands(settings), {e: [command] for e in hooks.EVENTS})


@POSIX_ONLY
@unittest.skipUnless(os.environ.get("MINITOO_TEST_PIP_INSTALL") == "1",
                     "slow and may download setuptools: set MINITOO_TEST_PIP_INSTALL=1 to pip install "
                     "the package into a temporary virtual environment")
class PipInstallTest(InstalledCopyCase):
    """A real `pip install` into a temporary virtual environment: the build
    gives no deprecation warning, and the hook command and the sync of that
    installation never import from the project folder."""

    @classmethod
    def setUpClass(cls):
        cls.work = tempfile.mkdtemp(prefix="minitoo-release-pip-")
        cls.env_dir = os.path.join(cls.work, "venv with spaces")
        venv.EnvBuilder(with_pip=True, symlinks=True).create(cls.env_dir)
        cls.python = os.path.join(cls.env_dir, "bin", "python")
        # a copy: pip would leave build/ and *.egg-info in the checkout
        src = os.path.join(cls.work, "src")
        shutil.copytree(os.path.join(ROOT, "minitoo_clawdmeter"), os.path.join(src, "minitoo_clawdmeter"),
                        ignore=shutil.ignore_patterns("__pycache__", "bin", "clawd_animations.json"))
        for name in ("pyproject.toml", "README.md", "LICENSE"):
            shutil.copy2(os.path.join(ROOT, name), src)
        cls.pip = subprocess.run(
            [cls.python, "-m", "pip", "install", "-v", "--no-deps", "--no-cache-dir", src],
            capture_output=True, text=True, timeout=600, cwd=cls.work,
            env=dict(os.environ, PIP_DISABLE_PIP_VERSION_CHECK="1"))

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.work, ignore_errors=True)

    def test_build_has_no_deprecation_warning(self):
        output = self.pip.stdout + self.pip.stderr
        self.assertEqual(self.pip.returncode, 0, output[-4000:])
        self.assertNotIn("DeprecationWarning", output)

    def test_hook_and_sync_ignore_modules_in_the_project_folder(self):
        self.assertEqual(self.pip.returncode, 0, (self.pip.stdout + self.pip.stderr)[-4000:])
        command = self.check_hook_runs_from_the_project_folder()
        script = os.path.join(self.env_dir, "bin", "minitoo-clawdmeter")
        self.assertEqual(shlex.split(command), [self.python, script, "hook"])
        self.assertEqual(self.check_sync_runs_from_the_project_folder(), [self.python, script, "sync"])


# ---------------------------------------------------------------------------
# uninstall-hooks gives back the settings as they were
# ---------------------------------------------------------------------------
class UninstallRoundTripTest(TempDirCase):
    def setUp(self):
        super().setUp()
        # install remembers empty event lists in the config folder: a temporary one
        saved = os.environ.get("MINITOO_CONFIG_DIR")
        os.environ["MINITOO_CONFIG_DIR"] = self.path("cfg")

        def restore():
            os.environ.pop("MINITOO_CONFIG_DIR", None)
            if saved is not None:
                os.environ["MINITOO_CONFIG_DIR"] = saved
        self.addCleanup(restore)

    def test_empty_event_lists_and_empty_hooks_survive_install_and_uninstall(self):
        """An event Claude Code (or the user) left as an empty list, here
        Notification, gets our hook appended on install; uninstall gives it
        back as [] instead of deleting it. Same for "hooks": {}. Also through
        a reinstall with another command (setup run from another copy)."""
        command = "/usr/bin/python3 '/opt/minitoo clone/minitoo-clawdmeter' hook"
        other = "/usr/bin/python3 '/opt/other clone/minitoo-clawdmeter' hook"
        for original in ({"model": "opus", "hooks": {"Notification": [], "Stop": [
                             {"hooks": [{"type": "command", "command": "echo done"}]}]}},
                         {"model": "opus", "hooks": {}},
                         {"model": "opus"}):
            for commands in ([command], [command, other]):
                with self.subTest(original=original, commands=len(commands)):
                    path = self.write(self.path("settings-%d.json" % len(os.listdir(self.tmp))),
                                      json.dumps(original, indent=2) + "\n")
                    for cmd in commands:
                        hooks.update_hooks(path=path, command=cmd)
                    self.assertEqual(hooks.installed_commands(path), {e: [commands[-1]] for e in hooks.EVENTS})
                    hooks.update_hooks(remove=True, path=path)
                    with open(path, encoding="utf-8") as fh:
                        self.assertEqual(json.load(fh), original)
        # nothing left behind in the config folder once everything is uninstalled
        self.assertFalse(os.path.exists(os.path.join(self.path("cfg"), hooks.EMPTY_RECORD)))


if __name__ == "__main__":
    unittest.main()
