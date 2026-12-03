"""`minitoo-clawdmeter setup`: from a fresh install to a working screen in one
guided command that can be run again at any time.

Steps (each says what it does and, when it fails, exactly what to do next):

  1. requirements  Python version, Pillow, the install location, the
                   transport for this system (and its Bluetooth sockets on
                   Linux/Windows), and the Swift compiler when the helper
                   has to be built
  2. helper        build the native Bluetooth helper if it is missing or was
                   built from another version of its source (macOS only;
                   skipped on Linux and Windows, whose transports are Python
                   sockets)
  3. device        --mac, else the paired MiniToo (asks when there are several)
  4. config        write transport, MAC and channel to the config file
  5. check         read-only ping of the device (--no-ping skips it)
  6. hooks         add our Claude Code hooks, only after an explicit yes
                   (--yes accepts, --no-hooks skips)

Running it again changes nothing that is already right: a current helper is
not rebuilt, the configured MiniToo is kept, and hooks already in place are
neither rewritten nor asked about.

A failure in steps 1-4 stops setup (later steps would be pointless); a failed
ping or hooks step is reported and setup finishes with exit status 1.

What differs per operating system (transport, device discovery, hints)
comes from platforms.py; the helper from native.py.
"""

from __future__ import annotations

import json
import os
import platform as _pyplatform
import shlex
import sys
import tempfile
import time

from . import config, hooks, launch, native, oscompat, platforms

PIPX_SPEC = "git+https://github.com/cortinadev/minitoo-clawdmeter"
MIN_PYTHON = (3, 9)

# Path fragments (lower case, forward slashes) of environments that get
# deleted on their own: `pipx run` caches (old layout, macOS, XDG, Windows)
# and uv's cache (uvx).
_EPHEMERAL_MARKERS = ("/pipx/.cache/", "/caches/pipx/", "/.cache/pipx/", "/pipx/pipx/cache/",
                      "/.cache/uv/", "/caches/uv/", "/uv/archive-v", "/uv/cache/")


class Abort(Exception):
    """A step failed and the next ones would be pointless."""

    def __init__(self, message: str, fix=None, output: str = ""):
        super().__init__(message)
        self.fix = list(fix or [])
        self.output = output


class Console:
    """Terminal I/O; tests replace it. Not interactive unless stdin is a terminal."""

    def __init__(self, interactive: bool | None = None):
        if interactive is None:
            stdin = sys.stdin
            interactive = bool(stdin is not None and hasattr(stdin, "isatty") and stdin.isatty())
        self.interactive = interactive

    def say(self, text: str = "") -> None:
        print(text, flush=True)

    def ask(self, prompt: str) -> str | None:
        """The answer, or None when nobody can answer (no terminal, EOF)."""
        if not self.interactive:
            return None
        try:
            return input(prompt)
        except EOFError:
            print()
            return None


# ---------------------------------------------------------------------------
# small helpers (module level so tests can replace them)
# ---------------------------------------------------------------------------
def pillow_version() -> str | None:
    try:
        import PIL
    except ImportError:
        return None
    return getattr(PIL, "__version__", "?")


def _shell_path(path: str) -> str:
    """A path as the user would type it in this system's shell."""
    if oscompat.is_windows():
        return '"%s"' % path if " " in path else path
    return shlex.quote(path)


def _as_mac(text) -> str | None:
    """config.normalize_mac, or None for what is not an address."""
    try:
        return config.normalize_mac(text)
    except ValueError:
        return None


def pillow_fix() -> list:
    python = _shell_path(sys.executable or "python3")
    return [
        "Install it for this Python:  %s -m pip install Pillow" % python,
        "If pip refuses (\"externally-managed-environment\"), install minitoo-clawdmeter with pipx "
        "instead, which brings Pillow along:",
        "  pipx install %s" % PIPX_SPEC,
        "then run `minitoo-clawdmeter setup` again.",
    ]


def temporary_location(paths) -> str | None:
    """The first of `paths` inside a temporary or self-deleting environment
    (temp dirs, `pipx run` and `uvx` caches), or None. Hooks must not point
    there: they would break when it is cleaned up.

    Compared with forward slashes and in lower case, so that Windows paths
    (C:\\Users\\...\\AppData\\Local\\Temp, ...\\pipx\\pipx\\Cache) match too."""
    def comparable(text: str) -> str:
        return text.replace("\\", "/").rstrip("/").lower()

    roots = {"/tmp", "/private/tmp", "/var/tmp", "/private/var/tmp"}
    try:
        roots.add(os.path.realpath(tempfile.gettempdir()))
    except OSError:
        pass
    roots = {comparable(r) for r in roots}
    for path in paths:
        if not path:
            continue
        for candidate in {comparable(os.path.abspath(path)), comparable(os.path.realpath(path))}:
            if any(candidate == r or candidate.startswith(r + "/") for r in roots):
                return path
            if any(marker in candidate + "/" for marker in _EPHEMERAL_MARKERS):
                return path
    return None


def install_kind() -> str:
    """One line about where this copy runs from."""
    if launch.clone_launcher():
        return "clone at %s" % launch.package_root()
    if sys.prefix != getattr(sys, "base_prefix", sys.prefix):
        return "package in the virtual environment %s" % sys.prefix
    return "package in %s" % native.package_dir()


def ping(cfg: dict) -> tuple:
    """(volume or None, seconds): the read-only volume query `doctor` uses."""
    from . import sync
    with sync.device_lock(on_wait=lambda: print("  waiting for the device (a sync is in progress)...",
                                                flush=True)):
        start = time.time()
        with sync.open_device(cfg) as dev:
            volume = dev.get_volume()
        return volume, time.time() - start


def _read_text(path: str) -> str | None:
    try:
        with open(path, encoding="utf-8") as fh:
            return fh.read()
    except OSError:
        return None


# ---------------------------------------------------------------------------
# the wizard
# ---------------------------------------------------------------------------
class Setup:
    def __init__(self, args, console: Console | None = None, platform: platforms.Platform | None = None):
        self.args = args
        self.console = console or Console()
        self.platform = platform or platforms.current()
        self.problems: list = []
        self.transport = None
        self.swiftc = None
        self.mac = None
        self.hooks_state = None  # "installed" | "current" | "skipped" | "failed"

    # -- output ---------------------------------------------------------------
    def say(self, text: str = "") -> None:
        self.console.say(text)

    def line(self, level: str, text: str) -> None:
        self.say("  [%-4s] %s" % (level, text))

    def detail(self, lines) -> None:
        for text in lines:
            self.say("         %s" % text)

    def problem(self, message: str, fix=None) -> None:
        """A failure that does not stop setup (reported at the end)."""
        self.line("FAIL", message)
        self.detail(fix or [])
        self.problems.append(message)

    # -- flow -----------------------------------------------------------------
    def steps(self) -> list:
        return [
            ("Requirements", self.step_requirements),
            ("Bluetooth helper", self.step_helper),
            ("Device", self.step_device),
            ("Config", self.step_config),
            ("Device check", self.step_ping),
            ("Claude Code hooks", self.step_hooks),
        ]

    def run(self) -> int:
        steps = self.steps()
        self.say("minitoo-clawdmeter setup (%s)" % self.platform.label)
        for number, (title, step) in enumerate(steps, 1):
            self.say("\n[%d/%d] %s" % (number, len(steps), title))
            try:
                step()
            except Abort as exc:
                self.line("FAIL", str(exc))
                if exc.output:
                    self.detail(exc.output.splitlines())
                self.detail(exc.fix)
                self.say("\nSetup stopped at step %d (%s). Fix the problem above and run "
                         "`minitoo-clawdmeter setup` again: it picks up where it left off."
                         % (number, title))
                return 1
        return self.summary()

    def summary(self) -> int:
        self.say("")
        if self.problems:
            self.say("Setup finished with %d problem(s): %s." % (len(self.problems), "; ".join(self.problems)))
        else:
            self.say("Setup complete.")
        if self.hooks_state == "installed":
            self.say("  Restart running Claude Code sessions (or open /hooks) so they pick up the hooks.")
        elif self.hooks_state == "skipped":
            self.say("  The screen only follows Claude Code once the hooks are installed: "
                     "minitoo-clawdmeter install-hooks")
        self.say("  Check everything at any time:  minitoo-clawdmeter doctor")
        self.say("  Cycle through every screen:    minitoo-clawdmeter test")
        return 1 if self.problems else 0

    # -- 1. requirements --------------------------------------------------------
    def step_requirements(self) -> None:
        if sys.version_info < MIN_PYTHON:
            raise Abort("Python %s is too old (%d.%d or newer is needed)" % (
                _pyplatform.python_version(), MIN_PYTHON[0], MIN_PYTHON[1]),
                fix=["Install Python %d.%d or newer (macOS: brew install python), then run setup with it."
                     % MIN_PYTHON])
        self.line("OK", "Python %s (%s)" % (_pyplatform.python_version(), sys.executable))

        version = pillow_version()
        if version is None:
            raise Abort("Pillow is not installed for %s" % sys.executable, fix=pillow_fix())
        self.line("OK", "Pillow %s" % version)

        self.line("info", "running from the %s" % install_kind())
        temp = temporary_location([native.package_dir(), sys.executable])
        if temp:
            self.line("WARN", "this copy runs from a temporary location (%s); "
                              "hooks will not be installed from it" % temp)

        self.transport = self.args.transport or self.platform.transport or config.load()["transport"]
        problem = self.platform.transport_problem(self.transport)
        if problem:
            raise Abort(problem, fix=["Use --transport %s (or leave --transport out)."
                                      % " / ".join(self.platform.transports or ())])
        if native.needs_helper(self.transport) and not native.supported():
            raise Abort("the %s transport only works on macOS" % self.transport,
                        fix=["Pass the transport for this system with --transport."])
        self.line("OK", "transport: %s" % self.transport)
        if self.transport in platforms.SOCKET_TRANSPORTS and not platforms.bluetooth_sockets():
            # Not fatal here (the config can still be written); the ping says so again.
            self.line("WARN", "this Python has no Bluetooth sockets (socket.AF_BLUETOOTH / BTPROTO_RFCOMM): "
                              "the %s transport cannot connect with it" % self.transport)
            self.detail(["Use a CPython 3.9 or newer that has them (on Windows: the python.org installer), "
                         "then run setup with it."])

        if not native.needs_helper(self.transport):
            return
        st = native.status()
        if st["state"] == "ok" and not self.args.rebuild:
            self.line("info", "Swift compiler: not needed (the helper is up to date)")
            return
        swiftc, detail = native.find_swiftc()
        if swiftc:
            self.swiftc = swiftc
            self.line("OK", "Swift compiler: %s" % detail)
        elif st["state"] == "stale":
            self.line("WARN", "Swift compiler not found (%s); keeping the existing helper (%s)"
                      % (detail, st["detail"]))
            self.detail(["To update it: xcode-select --install, then run setup again."])
        else:
            raise Abort("Swift compiler not found (%s); it is needed once, to build the Bluetooth helper"
                        % detail, fix=native.SWIFTC_FIX)

    # -- 2. helper --------------------------------------------------------------
    def step_helper(self) -> None:
        if not native.needs_helper(self.transport):
            self.line("skip", "not needed with the %s transport" % self.transport)
            return
        st = native.status()
        if not self.args.rebuild and (st["state"] == "ok" or (st["state"] == "stale" and not self.swiftc)):
            where = " (old location inside the package)" if st["legacy"] else ""
            self.line("OK" if st["state"] == "ok" else "WARN",
                      "%s %s%s" % ("up to date:" if st["state"] == "ok" else "out of date, kept:",
                                   st["path"], where))
            return
        reason = "rebuild requested" if self.args.rebuild and st["state"] == "ok" else st["detail"]
        self.say("  building %s (%s); this can take a minute..." % (native.user_helper_path(), reason))
        try:
            built = native.build(swiftc=self.swiftc)
        except native.BuildError as exc:
            raise Abort(str(exc), fix=exc.fix, output=exc.output) from None
        self.line("OK", "built %s" % built["path"])

    # -- 3. device --------------------------------------------------------------
    def step_device(self) -> None:
        if self.args.mac:
            mac = _as_mac(self.args.mac)
            if not mac:
                raise Abort("%r is not a Bluetooth address" % self.args.mac,
                            fix=["Use the form AA-BB-CC-DD-EE-FF (see: minitoo-clawdmeter list-devices)."])
            self.mac = mac
            self.line("OK", "MiniToo %s (from --mac)" % mac)
            return

        configured = _as_mac(config.load().get("mac"))
        devices = None
        if self.platform.can_discover:
            self.say("  looking for paired MiniToo devices...")
            try:
                devices = self.platform.discover()
            except platforms.DiscoveryError as exc:
                self.line("WARN", "could not list paired devices: %s" % exc)
        found = platforms.minitoos(devices)

        keep = next((d for d in found if d.mac == configured), None)
        if keep is not None:
            self.mac = keep.mac
            self.line("OK", "%s %s (already configured)" % (keep.name, keep.mac))
        elif len(found) == 1:
            self.mac = found[0].mac
            replaced = " (replaces %s)" % configured if configured else ""
            self.line("OK", "%s %s%s" % (found[0].name, found[0].mac, replaced))
        elif found:
            self.mac = self.choose(found, "%d MiniToo devices are paired:" % len(found))
        elif configured:
            self.mac = configured
            self.line("WARN", "no paired MiniToo found; keeping the configured %s" % configured)
        else:
            self.mac = self.choose_unnamed(devices)

    def _device_lines(self, devices) -> list:
        return ["%d) %-30s %s%s" % (i, d.name, d.mac, "  connected" if d.connected else "")
                for i, d in enumerate(devices, 1)]

    def choose(self, devices, title: str) -> str:
        if not self.console.interactive:
            raise Abort("%d MiniToo devices are paired; setup cannot choose for you" % len(devices),
                        fix=["Pick one with --mac:"] +
                            ["  minitoo-clawdmeter setup --mac %s   (%s)" % (d.mac, d.name) for d in devices])
        self.say("  " + title)
        for text in self._device_lines(devices):
            self.say("    " + text)
        for _ in range(3):
            answer = self.console.ask("  Which one should show Claude Code? [1-%d] " % len(devices))
            picked = self._pick(answer, devices)
            if picked:
                self.line("OK", "MiniToo %s" % picked)
                return picked
            if not (answer or "").strip():
                break
            self.say("  Please type a number from 1 to %d, or a MAC address." % len(devices))
        raise Abort("no device chosen", fix=["Run setup again, or pass the address: "
                                             "minitoo-clawdmeter setup --mac AA-BB-CC-DD-EE-FF"])

    def choose_unnamed(self, devices) -> str:
        """No paired device is named like a MiniToo: let the user point at one."""
        fix = [self.platform.pair_hint,
               "then run `minitoo-clawdmeter setup` again, or give its address:",
               "  minitoo-clawdmeter setup --mac AA-BB-CC-DD-EE-FF"]
        if self.platform.address_hint:
            fix.append(self.platform.address_hint)
        if devices is None and self.platform.can_discover:
            message = "the paired devices could not be listed"
        elif devices is None:
            message = "cannot look for the MiniToo on %s without its address" % self.platform.label
        else:
            message = "no paired Bluetooth device is named MiniToo"
        if not self.console.interactive:
            raise Abort(message, fix=fix)
        self.line("WARN", message)
        if devices:
            self.say("  Paired devices:")
            for text in self._device_lines(devices):
                self.say("    " + text)
            prompt = "  If one of them is the MiniToo, type its number (or its MAC); Enter to stop: "
        else:
            prompt = "  Type the MiniToo's MAC (AA-BB-CC-DD-EE-FF), or press Enter to stop: "
        for _ in range(3):
            answer = self.console.ask(prompt)
            picked = self._pick(answer, devices or [])
            if picked:
                self.line("OK", "MiniToo %s" % picked)
                return picked
            if not (answer or "").strip():
                break
            self.say("  That is neither a number from the list nor a MAC address.")
        raise Abort("no device chosen", fix=fix)

    @staticmethod
    def _pick(answer, devices) -> str | None:
        text = (answer or "").strip()
        if text.isdigit() and 1 <= int(text) <= len(devices):
            return devices[int(text) - 1].mac
        return _as_mac(text)

    # -- 4. config --------------------------------------------------------------
    def step_config(self) -> None:
        path = config.config_path()
        before = _read_text(path)
        if before is not None and before.strip():
            try:
                valid = isinstance(json.loads(before), dict)
            except ValueError:
                valid = False
            if not valid:
                backup = "%s.bak-%s" % (path, time.strftime("%Y%m%d%H%M%S"))
                try:
                    oscompat.replace_file(path, backup)
                except OSError as exc:
                    raise Abort("%s is not valid JSON and could not be moved aside: %s" % (path, exc),
                                fix=["Fix or delete that file, then run setup again."]) from None
                self.line("WARN", "%s was not valid JSON; moved it to %s" % (path, backup))
                before = None
        values = {"transport": self.transport, "mac": self.mac}
        if self.args.channel is not None:
            values["channel"] = self.args.channel
        try:
            cfg = config.save(**values)
        except OSError as exc:
            raise Abort("could not write %s: %s" % (path, exc),
                        fix=["Make %s writable, or set MINITOO_CONFIG_DIR to a folder you own."
                             % os.path.dirname(path)]) from None
        changed = _read_text(path) != before
        self.line("OK", "%s %s" % ("saved" if changed else "unchanged:", path))
        self.detail(["transport=%s  mac=%s  channel=%s" % (cfg["transport"], cfg["mac"], cfg["channel"])])

    # -- 5. ping ----------------------------------------------------------------
    def step_ping(self) -> None:
        if self.args.no_ping:
            self.line("skip", "--no-ping (check later with: minitoo-clawdmeter doctor)")
            return
        cfg = config.load({"transport": self.transport, "mac": self.mac, "channel": self.args.channel})
        self.say("  asking the MiniToo for its volume (read-only; takes a few seconds)...")
        hints = ["Make sure the MiniToo is on and near this computer, and that the Divoom app is not "
                 "connected to it (it accepts one client at a time)."] + list(self.platform.ping_hints) + \
                ["Then check again with:  minitoo-clawdmeter doctor"]
        try:
            volume, elapsed = ping(cfg)
        except KeyboardInterrupt:
            raise
        except Exception as exc:  # noqa: BLE001 -- report it, never a traceback
            self.problem("the MiniToo did not answer: %s" % (str(exc) or exc.__class__.__name__), hints)
            return
        if volume is None:
            self.problem("connected, but the MiniToo sent no answer", hints)
        else:
            self.line("OK", "the MiniToo answered in %.1fs (volume %s)" % (elapsed, volume))

    # -- 6. hooks ---------------------------------------------------------------
    def step_hooks(self) -> None:
        later = "add them later with:  minitoo-clawdmeter install-hooks"
        if self.args.no_hooks:
            self.hooks_state = "skipped"
            self.line("skip", "--no-hooks; " + later)
            return
        temp = temporary_location([native.package_dir(), sys.executable])
        if temp:
            self.hooks_state = "failed"
            self.problem("not installing hooks that point to a temporary location (%s)" % temp,
                         ["Install minitoo-clawdmeter for good first:  pipx install %s" % PIPX_SPEC,
                          "then run:  minitoo-clawdmeter setup"])
            return
        path = hooks.settings_path(self.args.settings)
        try:
            command = hooks.hook_command()
        except hooks.SettingsError as exc:  # Windows: a path no hook command can hold
            self.hooks_state = "failed"
            self.problem(str(exc), ["Then run setup again with that Python."])
            return
        try:
            # Nothing is written; this only finds a settings file we must not touch.
            plan = hooks.update_hooks(path=self.args.settings, command=command, dry_run=True)
        except (hooks.SettingsError, OSError) as exc:
            self.hooks_state = "failed"
            self.problem(str(exc), ["Fix that file (or move it away), then run setup again."])
            return
        if not plan["changed"] or hooks.is_current(command, self.args.settings):
            self.hooks_state = "current"
            self.line("OK", "already installed in %s" % path)
            return

        self.say("  settings: %s" % path)
        self.say("  command : %s" % command)
        self.say("  events  : %s" % ", ".join(hooks.EVENTS))
        if plan["removed"]:
            self.say("  (replaces %d minitoo-clawdmeter hook(s) that run a different command)" % plan["removed"])
        if not self.args.yes:
            if not self.console.interactive:
                self.hooks_state = "skipped"
                self.line("skip", "not confirmed (no terminal to ask); re-run with --yes, or " + later)
                return
            answer = self.console.ask("  Add these hooks to %s? Other settings are kept and a backup is "
                                      "made first. [y/N] " % path)
            if (answer or "").strip().lower() not in ("y", "yes"):
                self.hooks_state = "skipped"
                self.line("skip", "left untouched; " + later)
                return
        try:
            result = hooks.update_hooks(path=self.args.settings, command=command)
        except (hooks.SettingsError, OSError) as exc:
            self.hooks_state = "failed"
            self.problem(str(exc), ["Fix that file (or move it away), then run setup again."])
            return
        self.hooks_state = "installed"
        self.line("OK", "installed in %s" % path)
        if result["backup"]:
            self.detail(["backup: %s" % result["backup"]])


def run(args, console: Console | None = None, platform: platforms.Platform | None = None) -> int:
    return Setup(args, console=console, platform=platform).run()
