"""The native Bluetooth helper (macOS): where it lives, whether it is current,
and how to build it.

The Swift source ships inside the package (``minitoo_send.swift``, next to
this module), so an installed copy (pipx, pip) can compile it. The binary is
always built into a folder we can write to, the config folder:
``~/.config/minitoo-clawdmeter/bin/minitoo_send`` (``$MINITOO_CONFIG_DIR/bin``),
never into site-packages. Next to it, ``minitoo_send.stamp`` records the
SHA-256 of the source it was built from: a binary left over from another
version is detected as out of date even though file times say nothing useful
(pip does not keep them, git checkouts reset them).

Clones set up before ``setup`` existed built the helper into
``minitoo_clawdmeter/bin/minitoo_send``. That binary is still used while
there is none in the config folder; it has no stamp, so it is judged by
modification time, as before.

Stdlib only and cheap: the transport resolves the helper path on every send.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import sys
import time

from . import config

HELPER_NAME = "minitoo_send"
SOURCE_NAME = "minitoo_send.swift"
STAMP_SUFFIX = ".stamp"
FRAMEWORKS = ("IOBluetooth",)
BUILD_TIMEOUT_S = 900

# Transports that run this helper (the others talk to the OS directly).
HELPER_TRANSPORTS = ("macos",)

SWIFTC_FIX = [
    "Install the Xcode Command Line Tools:  xcode-select --install",
    "then run `minitoo-clawdmeter setup` again.",
]


class BuildError(RuntimeError):
    """The helper could not be built. ``fix``: lines telling the user what to
    do; ``output``: the tail of the compiler output, if any."""

    def __init__(self, message: str, fix=None, output: str = ""):
        super().__init__(message)
        self.fix = list(fix or [])
        self.output = output


# ---------------------------------------------------------------------------
# paths
# ---------------------------------------------------------------------------
def package_dir() -> str:
    return os.path.dirname(os.path.abspath(__file__))


def source_path() -> str:
    return os.path.join(package_dir(), SOURCE_NAME)


def user_helper_path() -> str:
    """Where `setup` / `build-helper` put the binary."""
    return os.path.join(config.config_dir(), "bin", HELPER_NAME)


def legacy_helper_path() -> str:
    """Where tools/build_native.sh used to put it (inside a clone)."""
    return os.path.join(package_dir(), "bin", HELPER_NAME)


def stamp_path(helper: str) -> str:
    return helper + STAMP_SUFFIX


def needs_helper(transport) -> bool:
    return transport in HELPER_TRANSPORTS


def supported() -> bool:
    """The helper is an IOBluetooth (macOS) program."""
    return sys.platform == "darwin"


def helper_path() -> str:
    """The helper to run: the one in the config folder, else a legacy build
    inside the package, else the config-folder path (where it should be)."""
    user = user_helper_path()
    if os.path.exists(user):
        return user
    legacy = legacy_helper_path()
    if os.path.exists(legacy):
        return legacy
    return user


# ---------------------------------------------------------------------------
# status
# ---------------------------------------------------------------------------
def source_digest(path: str | None = None) -> str | None:
    try:
        with open(path or source_path(), "rb") as fh:
            return hashlib.sha256(fh.read()).hexdigest()
    except OSError:
        return None


def _read_stamp(helper: str) -> dict:
    try:
        with open(stamp_path(helper)) as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def status() -> dict:
    """What the transport would run, and whether it is usable and current.

    Returns {"state": "ok" | "missing" | "broken" | "stale", "path", "legacy",
    "detail"}. "stale" binaries still run; they were built from another
    version of the source.
    """
    path = helper_path()
    legacy = path != user_helper_path()
    info = {"path": path, "legacy": legacy, "state": "ok", "detail": ""}
    if not os.path.exists(path):
        return dict(info, state="missing", detail="not built yet")
    if not os.path.isfile(path) or not os.access(path, os.X_OK):
        return dict(info, state="broken", detail="not an executable file")
    source = source_path()
    if not os.path.isfile(source):
        return dict(info, detail="source %s not found; cannot tell whether it is current" % source)
    if legacy:
        if os.path.getmtime(source) > os.path.getmtime(path):
            return dict(info, state="stale", detail="older than %s" % source)
        return info
    if _read_stamp(path).get("source_sha256") != source_digest(source):
        return dict(info, state="stale", detail="built from another version of %s" % SOURCE_NAME)
    return info


# ---------------------------------------------------------------------------
# build
# ---------------------------------------------------------------------------
def find_swiftc(run=subprocess.run, platform: str | None = None) -> tuple:
    """(command to run the compiler as a list, or None; detail: its path or
    why it was not found).

    On macOS /usr/bin/swiftc exists even without the developer tools (running
    it pops up an install dialog), so ask xcode-select and xcrun instead. The
    compiler is then run through `xcrun --sdk macosx`, which hands it the SDK
    (run directly, it cannot find the Swift standard library).
    """
    if (platform or sys.platform) != "darwin":
        path = shutil.which("swiftc")
        return ([path], path) if path else (None, "swiftc is not on PATH")
    try:
        dev = run(["xcode-select", "-p"], capture_output=True, text=True, timeout=30)
        if dev.returncode != 0 or not os.path.isdir(dev.stdout.strip()):
            return None, "no developer tools installed (xcode-select -p: %s)" % (
                (dev.stderr or dev.stdout).strip() or "exit %s" % dev.returncode)
        found = run(["xcrun", "--sdk", "macosx", "--find", "swiftc"], capture_output=True, text=True, timeout=60)
    except (OSError, subprocess.SubprocessError) as exc:
        return None, "could not look for swiftc: %s" % exc
    lines = (found.stdout or "").strip().splitlines()
    path = lines[-1].strip() if lines else ""
    if found.returncode == 0 and path and os.access(path, os.X_OK):
        return ["xcrun", "--sdk", "macosx", "swiftc"], path
    return None, (found.stderr or "").strip() or "xcrun could not find swiftc"


def _tail(text: str, lines: int = 15) -> str:
    return "\n".join((text or "").strip().splitlines()[-lines:])


def build(swiftc=None, run=subprocess.run) -> dict:
    """Compile the helper into user_helper_path() and stamp it.

    ``swiftc``: the compiler command (a list, as find_swiftc returns it, or a
    path); found automatically when None. The binary is written next to its
    final name and moved into place, so a sync running meanwhile never
    executes a half-written file. Raises BuildError with the fix for the user.
    """
    source = source_path()
    digest = source_digest(source)
    if digest is None:
        raise BuildError("the helper source %s is missing" % source,
                         fix=["Reinstall minitoo-clawdmeter (pipx reinstall minitoo-clawdmeter, "
                              "or git checkout the file in a clone)."])
    if swiftc is None:
        swiftc, detail = find_swiftc(run)
        if swiftc is None:
            raise BuildError("Swift compiler not found (%s)" % detail, fix=SWIFTC_FIX)
    compiler = [swiftc] if isinstance(swiftc, str) else list(swiftc)
    out = user_helper_path()
    try:
        os.makedirs(os.path.dirname(out), exist_ok=True)
    except OSError as exc:
        raise BuildError("cannot create %s: %s" % (os.path.dirname(out), exc),
                         fix=["Make that folder writable, or set MINITOO_CONFIG_DIR to another one."])
    tmp = "%s.build-%d" % (out, os.getpid())
    argv = compiler + ["-O"]
    for framework in FRAMEWORKS:
        argv += ["-framework", framework]
    argv += ["-o", tmp, source]
    try:
        try:
            proc = run(argv, capture_output=True, text=True, timeout=BUILD_TIMEOUT_S)
        except subprocess.TimeoutExpired:
            raise BuildError("swiftc did not finish within %d s" % BUILD_TIMEOUT_S,
                             fix=["Run `minitoo-clawdmeter setup` again."]) from None
        except OSError as exc:
            raise BuildError("could not run %s: %s" % (" ".join(compiler), exc), fix=SWIFTC_FIX) from None
        if proc.returncode != 0 or not os.path.isfile(tmp):
            output = _tail((proc.stderr or "") + "\n" + (proc.stdout or ""))
            fix = ["Fix the compiler error above, then run `minitoo-clawdmeter setup` again."]
            if "license" in output.lower():
                fix.insert(0, "Accept the Xcode licence:  sudo xcodebuild -license accept")
            elif "IOBluetooth" in output:
                fix.insert(0, "Reinstall the Xcode Command Line Tools (the macOS SDK is incomplete): "
                              "xcode-select --install")
            raise BuildError("swiftc failed (exit %s)" % proc.returncode, fix=fix, output=output)
        os.chmod(tmp, 0o755)
        os.replace(tmp, out)
    finally:
        if os.path.exists(tmp):
            try:
                os.unlink(tmp)
            except OSError:
                pass
    stamp = {"source_sha256": digest, "source": source, "compiler": compiler, "built_at": int(time.time())}
    stamp_tmp = "%s.%d.tmp" % (stamp_path(out), os.getpid())
    with open(stamp_tmp, "w") as fh:
        json.dump(stamp, fh, indent=2)
        fh.write("\n")
    os.replace(stamp_tmp, stamp_path(out))
    return {"path": out, "compiler": compiler, "argv": argv}


def ensure(force: bool = False, swiftc=None, run=subprocess.run) -> tuple:
    """Build the helper unless it is already usable and current.

    Returns ("current", status()) or ("built", build() result).
    """
    st = status()
    if st["state"] == "ok" and not force:
        return "current", st
    return "built", build(swiftc=swiftc, run=run)
