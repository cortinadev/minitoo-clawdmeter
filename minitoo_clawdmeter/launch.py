"""How to start this copy of the CLI in a new process.

Used for the Claude Code hook command (hooks.hook_command) and for the
detached `sync` / `sync --retry` processes the hook starts
(sync._cli_command): both go through cli_argv().

Claude Code runs hook commands with the open project's folder as working
directory, and `python -m ...` (like `python -c ...`) puts the working
directory FIRST on sys.path. A `json.py` or a `minitoo_clawdmeter/` folder in
whatever project is open would then be imported instead of this code: the
hook would fail on every event, or run that project's code. So this copy is
started through a file of its own, with an explicit interpreter in front;
Python then puts that file's folder on sys.path, never the working directory:

* a clone: the zero-install launcher next to the package,
  `<python> <clone>/minitoo-clawdmeter`;
* installed by pip, pipx or uv: the console script that installation wrote
  (`<env>/bin/minitoo-clawdmeter`, `<env>\\Scripts\\minitoo-clawdmeter.exe`
  on Windows), as listed in the RECORD of the package's .dist-info. It is
  run with the interpreter in front, exactly as its own `#!` line or .exe
  launcher would (a Windows launcher is a zip archive appended to a small
  .exe, and runs `python.exe <itself>`): one shape for every case, no
  launcher process in between, and the detached sync stays windowless on
  Windows. Its path does not change on `pipx upgrade` or `pipx reinstall`;
* neither (a package copied into site-packages by hand, an installer that
  wrote no script): `<python> -I -m minitoo_clawdmeter`. Isolated mode keeps
  the working directory off sys.path, but it also ignores the PYTHON*
  variables and the user site-packages: such a copy must live in the
  interpreter's own site-packages. Our MINITOO_* variables are read from
  os.environ and are not affected.

Imported on the hook fast path: only os (and oscompat) at module level; csv
is imported lazily, and only for an installed copy.
"""

from __future__ import annotations

import os

from . import oscompat

LAUNCHER_NAME = "minitoo-clawdmeter"  # the clone's launcher; also the console script's name
MODULE_NAME = "minitoo_clawdmeter"


def package_root() -> str:
    """The folder that holds the package: a clone, or site-packages."""
    return os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def clone_launcher() -> str | None:
    """The zero-install launcher next to the package (a clone), or None."""
    launcher = os.path.join(package_root(), LAUNCHER_NAME)
    return launcher if os.path.isfile(launcher) else None


def _record_paths(record: str) -> list:
    """The file paths listed in a .dist-info/RECORD (CSV: path,hash,size)."""
    import csv  # only for installed copies; json has already imported re
    try:
        with open(record, encoding="utf-8", newline="") as fh:
            return [row[0] for row in csv.reader(fh) if row]
    except (OSError, ValueError, csv.Error):
        return []


def console_script() -> str | None:
    """The `minitoo-clawdmeter` console script installed together with this
    copy, as recorded in the RECORD of its .dist-info next to the package
    (pip, pipx and uv all write one), if it exists and `python <script>`
    can run it; else None."""
    root = package_root()
    name = LAUNCHER_NAME + (".exe" if oscompat.is_windows() else "")
    try:
        entries = os.listdir(root)
    except OSError:
        return None
    for entry in sorted(entries):
        # <project>-<version>.dist-info: minitoo_clawdmeter-1.0.0.dist-info
        # (the project name normalised; older tools may have kept the dash)
        if not entry.endswith(".dist-info"):
            continue
        project = entry[:-len(".dist-info")].rsplit("-", 1)[0]
        if project.lower().replace("-", "_").replace(".", "_") != MODULE_NAME:
            continue
        for path in _record_paths(os.path.join(root, entry, "RECORD")):
            # relative to site-packages (../../../bin/...), or absolute; "/" or "\"
            if path.replace("\\", "/").rsplit("/", 1)[-1].lower() != name:
                continue
            script = os.path.normpath(os.path.join(root, path))
            if _python_can_run(script):
                return script
    return None


def _python_can_run(script: str) -> bool:
    """Whether `python <script>` runs it: on POSIX a Python script for this
    package (`#!` line, then an import of it); on Windows an .exe launcher
    with its script appended as a zip archive (pip's and uv's launchers; an
    old setuptools .exe that runs a separate -script.py file is not)."""
    try:
        with open(script, "rb") as fh:
            if oscompat.is_windows():
                fh.seek(0, os.SEEK_END)
                fh.seek(max(0, fh.tell() - 70000))  # the zip's end record: 22 bytes + comment
                return b"PK\x05\x06" in fh.read()
            head = fh.read(4096)
    except OSError:
        return False
    return head.startswith(b"#!") and MODULE_NAME.encode() in head


def cli_argv(python: str, *args: str) -> list:
    """argv that runs this copy's CLI with `args` through `python`, without
    ever importing from the working directory (see the module docstring)."""
    script = clone_launcher() or console_script()
    if script:
        return [python, script] + list(args)
    return [python, "-I", "-m", MODULE_NAME] + list(args)
