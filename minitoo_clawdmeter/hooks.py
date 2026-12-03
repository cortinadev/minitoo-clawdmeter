"""Install/remove our Claude Code hooks in ~/.claude/settings.json.

Wires EVENTS to `minitoo-clawdmeter hook`, which records the event and, when
the screen should change, starts a detached sync. Everything else in the
settings file -- including other tools' hooks -- is preserved as-is (the
file is only re-serialised with the same 2-space JSON layout Claude Code
uses). A timestamped backup is written next to it before any change, and
the new file replaces the old one atomically.

The settings path can be redirected with the `settings_path` argument or the
MINITOO_CLAUDE_SETTINGS environment variable (used by the tests).

uninstall-hooks gives back the file as it was: it removes our entries, the
groups that held only them, and the event lists and "hooks" object that the
installation created. Claude Code (or the user) may leave an event as an
empty list, or "hooks" as an empty object; after we add our entry to one of
those, nothing in the file tells it apart from one we created. So install
remembers which of them were already there and empty, in EMPTY_RECORD in the
config folder (only when there are any), and uninstall keeps those. Limit:
without that record (hooks installed by an earlier version, or with another
MINITOO_CONFIG_DIR, or the config folder deleted meanwhile) such an empty list
or object is removed too, which Claude Code treats the same as a missing one.
"""

from __future__ import annotations

import codecs
import errno
import json
import os
import re
import shlex
import shutil
import sys
import tempfile
import time
from typing import Any, Dict, List, Optional, Tuple

from . import config, launch, oscompat

EVENTS = ["SessionStart", "UserPromptSubmit", "PostToolUse", "Notification", "Stop", "SessionEnd"]
HOOK_TIMEOUT_S = 10

# Per settings file (by real path): the events whose list, and whether the
# "hooks" object, were already there and empty before we installed.
EMPTY_RECORD = "hooks_empty_before.json"

BOM = "\ufeff"  # a UTF-8 byte order mark, decoded

# Recognise ONLY our own hook commands: the launcher or console script (by
# file name, quoted or not, at any path, with a Windows .exe or backslashes)
# or `-m minitoo_clawdmeter` (`-I -m` now; plain `-m` as written by earlier
# versions, so reinstalling replaces it), followed by the `hook` subcommand.
# Deliberately does not match `ditoo-clawdmeter`, Clawd on Desk or anything
# else that merely mentions "clawd".
_OURS_RE = re.compile(
    r"""(?:^|[\s/\\"'])minitoo-clawdmeter(?:\.exe)?["']?\s+hook(?:\s|$)"""
    r"""|\s-m\s+["']?minitoo_clawdmeter["']?\s+hook(?:\s|$)"""
)

# Windows: Claude Code may run a hook command through cmd.exe or through Git
# Bash. Double quotes work in both, but inside them cmd.exe still expands
# %VAR% and bash expands $VAR and `...`, and neither can hold a literal ".
# Paths with those characters are refused rather than written half-working.
_WINDOWS_UNSAFE = frozenset('"%$`\r\n')


class SettingsError(RuntimeError):
    pass


def settings_path(path: Optional[str] = None) -> str:
    return path or os.environ.get("MINITOO_CLAUDE_SETTINGS") or os.path.join(
        os.path.expanduser("~"), ".claude", "settings.json")


def is_ours(hook: Any) -> bool:
    if not isinstance(hook, dict) or hook.get("type", "command") != "command":
        return False
    command = hook.get("command")
    return isinstance(command, str) and bool(_OURS_RE.search(command))


def _stable_python() -> str:
    """sys.executable, or a stable alias of the very same binary.

    Homebrew reports sys.executable as .../opt/python@3.14/bin/python3.14,
    which disappears when Homebrew moves to the next minor version; the
    /opt/homebrew/bin/python3 symlink survives upgrades. Only used when it
    resolves to the same file at install time.

    Never inside a virtual environment (pipx, venv): its bin/python is a
    symlink to that same Homebrew binary, but only the venv's own path sees
    the venv's packages, and it stays put for as long as the venv exists.
    Never on Windows either: there are no such aliases there.
    """
    exe = sys.executable
    if oscompat.is_windows() or sys.prefix != getattr(sys, "base_prefix", sys.prefix):
        return exe
    try:
        real = os.path.realpath(exe)
        for alias in ("/opt/homebrew/bin/python3", "/usr/local/bin/python3"):
            if os.path.exists(alias) and os.path.realpath(alias) == real:
                return alias
    except OSError:
        pass
    return exe


def hook_command() -> str:
    """The command our hooks run: an explicit interpreter, then this copy.

    Claude Code runs hook commands through a shell with a minimal PATH, with
    the open project's folder as working directory. So `#!/usr/bin/env
    python3` could resolve to Apple's Python without Pillow, and a bare
    `minitoo-clawdmeter` might not be found at all: the interpreter that runs
    install-hooks / setup is pinned (see _stable_python). And `python -m`
    would import a `json.py` or `minitoo_clawdmeter/` of that project before
    this code: this copy is started through a file of its own instead (see
    launch.py, shared with the detached sync). One shape, three cases:

    * a clone: `<python> <clone>/minitoo-clawdmeter hook`, the launcher next
      to the package;
    * installed by pip, pipx or uv: `<python> <env>/bin/minitoo-clawdmeter
      hook`, the console script of that installation, with the environment's
      own interpreter; both paths survive `pipx upgrade` and `pipx reinstall`;
    * installed without a console script: `<python> -I -m minitoo_clawdmeter
      hook` (isolated mode: the working directory is not on sys.path).

    On Windows the same forms, each path in double quotes with forward
    slashes (_quote_windows), which cmd.exe and Git Bash both run (the
    console script is `Scripts/minitoo-clawdmeter.exe`). POSIX paths are
    quoted with shlex.quote, which keeps spaces (this project lives in
    "Divoom Minitoo Clawdmeter") intact. On Windows a path a shell would
    expand even inside quotes raises SettingsError.
    """
    return " ".join(_quote_arg(arg) for arg in launch.cli_argv(_stable_python(), "hook"))


def _quote_arg(arg: str) -> str:
    """One word of the hook command: paths quoted; flags, the module name
    and the subcommand as they are."""
    if oscompat.is_windows():
        return arg if re.fullmatch(r"[A-Za-z0-9_-]+", arg) else _quote_windows(arg)
    return shlex.quote(arg)


def _quote_windows(path: str) -> str:
    """A path for a Windows hook command: in double quotes, with forward
    slashes (understood by Windows itself, cmd.exe and Git Bash alike, and
    free of bash's backslash escapes, e.g. the leading \\\\ of a UNC path)."""
    bad = sorted(set(path) & _WINDOWS_UNSAFE)
    if bad:
        raise SettingsError(
            "cannot write a hook command for %r: it contains %s, which cmd.exe or Git Bash would "
            "interpret even inside quotes. Use a Python (or a copy of this project) in a path "
            "without those characters." % (path, " ".join(repr(c) for c in bad)))
    return '"%s"' % path.replace("\\", "/")


def _our_group(command: str) -> Dict[str, Any]:
    return {"hooks": [{"type": "command", "command": command, "timeout": HOOK_TIMEOUT_S}]}


def _strip_ours(groups: Any) -> Tuple[Any, int]:
    """Remove our hook entries from an event's group list -> (groups, removed)."""
    if not isinstance(groups, list):
        return groups, 0
    cleaned: List[Any] = []
    removed = 0
    for group in groups:
        hooks = group.get("hooks") if isinstance(group, dict) else None
        if not isinstance(hooks, list):
            cleaned.append(group)
            continue
        kept = [h for h in hooks if not is_ours(h)]
        removed += len(hooks) - len(kept)
        if len(kept) == len(hooks):
            cleaned.append(group)  # untouched, same object
        elif kept:
            group = dict(group)  # same key order; only "hooks" shrinks
            group["hooks"] = kept
            cleaned.append(group)
    return cleaned, removed


def _read(path: str) -> Tuple[Dict[str, Any], bool, bool]:
    """(settings, the file exists, it starts with a UTF-8 BOM).

    Some Windows editors save UTF-8 with a byte order mark; it is skipped
    here and written back by update_hooks, so the file keeps its encoding."""
    if not os.path.exists(path):
        return {}, False, False
    with open(path, "rb") as fh:
        data = fh.read()
    try:
        raw = data.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise SettingsError("%s is not UTF-8 text (%s); refusing to touch it" % (path, exc)) from None
    bom = data.startswith(codecs.BOM_UTF8)
    if not raw.strip():
        return {}, True, bom
    try:
        settings = json.loads(raw)
    except ValueError as exc:
        raise SettingsError("%s is not valid JSON (%s); refusing to touch it" % (path, exc)) from None
    if not isinstance(settings, dict):
        raise SettingsError("%s does not contain a JSON object; refusing to touch it" % path)
    return settings, True, bom


def _serialize(settings: Dict[str, Any]) -> str:
    # Same layout as Claude Code writes: indent 2, raw UTF-8, trailing newline.
    return json.dumps(settings, indent=2, ensure_ascii=False) + "\n"


def _backup(target: str) -> str:
    stamp = time.strftime("%Y%m%d%H%M%S")
    backup = "%s.bak-%s" % (target, stamp)
    n = 1
    while os.path.exists(backup):
        backup = "%s.bak-%s-%d" % (target, stamp, n)
        n += 1
    shutil.copy2(target, backup)
    return backup


def _write_atomic(target: str, text: str) -> None:
    directory = os.path.dirname(target) or "."
    os.makedirs(directory, exist_ok=True)
    mode = None
    try:
        mode = os.stat(target).st_mode & 0o7777
    except FileNotFoundError:
        pass
    fd, tmp = tempfile.mkstemp(prefix=".settings.", suffix=".tmp", dir=directory)
    try:
        # newline="\n": LF line ends like Claude Code writes, also on Windows.
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        os.chmod(tmp, mode if mode is not None else 0o644)
        oscompat.replace_file(tmp, target)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _cannot_write(target: str, exc: OSError) -> str:
    """What to tell the user when the settings file cannot be written."""
    reason = exc.strerror or str(exc)
    folder = os.path.dirname(target) or "."
    existing = folder
    while not os.path.isdir(existing) and os.path.dirname(existing) != existing:
        existing = os.path.dirname(existing)  # the folder may not exist yet
    if existing != folder:
        return ("cannot create the folder %s for the settings file (%s in %s). Check the permissions "
                "of %s" % (folder, reason, existing, existing))
    if exc.errno == errno.EROFS or not os.access(folder, os.W_OK | os.X_OK):
        return ("cannot write in the folder %s (%s): the settings are saved as a new file in that "
                "folder (after a backup, also there) which then replaces the old one, so the folder "
                "must be writable, not just the file. Check that folder's permissions" % (folder, reason))
    return "cannot replace %s (%s); check the permissions of that file and of its folder" % (target, reason)


# ---------------------------------------------------------------------------
# empty event lists / "hooks" object that were there before we installed
# ---------------------------------------------------------------------------
def _empty_records() -> Dict[str, Any]:
    try:
        records = json.loads(oscompat.read_text(config.data_path(EMPTY_RECORD)))
    except (OSError, ValueError):
        return {}
    return records if isinstance(records, dict) else {}


def _empty_before(key: str) -> Tuple[set, bool]:
    """(events whose list was empty, "hooks" was an empty object) before we installed."""
    entry = _empty_records().get(key)
    if not isinstance(entry, dict):
        return set(), False
    events = entry.get("events")
    return {e for e in events if isinstance(e, str)} if isinstance(events, list) else set(), \
        entry.get("hooks") is True


def _remember_empty_before(key: str, events: List[str], hooks_empty: bool) -> None:
    """Store (nothing to store: forget) what was empty in one settings file.

    Best effort: without the record, uninstall removes those empty
    containers as well (see the module docstring)."""
    records = _empty_records()
    if events or hooks_empty:
        entry = {"events": sorted(events), "hooks": hooks_empty}
        if records.get(key) == entry:
            return
        records[key] = entry
    elif key in records:
        del records[key]
    else:
        return
    path = config.data_path(EMPTY_RECORD)
    try:
        if records:
            _write_atomic(path, json.dumps(records, indent=2, sort_keys=True) + "\n")
        else:
            oscompat.remove_file(path)
    except OSError:
        pass


def update_hooks(remove: bool = False, path: Optional[str] = None,
                 command: Optional[str] = None, dry_run: bool = False) -> Dict[str, Any]:
    """Install (or remove) our hooks. Returns a summary dict; no printing.

    Only our own entries are added/removed; if the resulting JSON is identical
    nothing is written (and no backup is made). `dry_run` computes the same
    summary ("changed": whether it would write) without writing anything.
    Removing also drops the event lists and the "hooks" object the
    installation created, but not the ones that were already there and
    empty (see the module docstring for how, and its limit).
    """
    path = settings_path(path)
    target = os.path.realpath(path)  # write through a symlinked settings file
    settings, existed, bom = _read(target)
    original = json.loads(json.dumps(settings))  # deep copy for change detection
    if not remove:
        command = command or hook_command()  # (may refuse a Windows path: never needed to remove)

    hooks = settings.get("hooks")
    if hooks is None:
        hooks = {}
    if not isinstance(hooks, dict):
        raise SettingsError("%s: \"hooks\" is not an object; refusing to touch it" % path)
    # Claude Code expects a list of hook groups per event. Anything else is a
    # file we do not understand: never replace or drop it silently.
    odd = sorted(event for event, groups in hooks.items() if not isinstance(groups, list))
    if odd:
        raise SettingsError("%s: hooks for %s %s not a list; refusing to touch it" % (
            path, ", ".join('"%s"' % e for e in odd), "is" if len(odd) == 1 else "are"))

    key = os.path.normcase(target)
    kept_events, kept_hooks = _empty_before(key)  # recorded by an earlier install
    empty_events = {event for event, groups in hooks.items() if groups == []}
    hooks_empty = settings.get("hooks") == {}

    removed = 0
    emptied = set()  # events whose list held nothing but our entries
    for event in list(hooks.keys()):
        groups, n = _strip_ours(hooks[event])
        removed += n
        if n:
            if not groups:
                emptied.add(event)
            if groups or event in kept_events:
                hooks[event] = groups
            else:
                del hooks[event]  # we created it
    if removed and not hooks and kept_hooks:
        hooks_empty = True  # emptied by us, and it was empty before we installed
    if not remove:
        for event in EVENTS:
            groups = hooks.get(event, [])
            groups.append(_our_group(command))
            hooks[event] = groups

    if hooks:
        settings["hooks"] = hooks
    elif "hooks" in settings and removed and not kept_hooks:
        del settings["hooks"]  # we emptied it, and we created it

    changed = settings != original
    backup = None
    if changed and not dry_run:
        try:
            if existed:
                backup = _backup(target)
            _write_atomic(target, (BOM if bom else "") + _serialize(settings))
        except OSError as exc:
            if isinstance(exc, PermissionError) or exc.errno == errno.EROFS:
                raise SettingsError(_cannot_write(target, exc)) from None
            raise
    if not dry_run and (changed or remove):
        if remove:
            _remember_empty_before(key, [], False)
        else:
            _remember_empty_before(key, [e for e in EVENTS if e in empty_events
                                         or (e in emptied and e in kept_events)], hooks_empty)
    return {
        "path": path,
        "changed": changed,
        "backup": backup,
        "removed": removed,
        "installed": [] if remove else list(EVENTS),
        "command": None if remove else command,
    }


def installed_events(path: Optional[str] = None) -> List[str]:
    """Events that currently have one of our hooks (read-only)."""
    try:
        settings = _read(os.path.realpath(settings_path(path)))[0]
    except (OSError, SettingsError):
        return []
    hooks = settings.get("hooks")
    if not isinstance(hooks, dict):
        return []
    found = []
    for event, groups in hooks.items():
        if not isinstance(groups, list):
            continue
        for group in groups:
            entries = group.get("hooks") if isinstance(group, dict) else None
            if isinstance(entries, list) and any(is_ours(h) for h in entries):
                found.append(event)
                break
    return found


def installed_commands(path: Optional[str] = None) -> Dict[str, List[str]]:
    """Our hook commands per event, in file order (read-only; {} if unreadable)."""
    try:
        settings = _read(os.path.realpath(settings_path(path)))[0]
    except (OSError, SettingsError):
        return {}
    hooks = settings.get("hooks")
    found: Dict[str, List[str]] = {}
    if not isinstance(hooks, dict):
        return found
    for event, groups in hooks.items():
        for group in groups if isinstance(groups, list) else []:
            entries = group.get("hooks") if isinstance(group, dict) else None
            for hook in entries if isinstance(entries, list) else []:
                if is_ours(hook):
                    found.setdefault(event, []).append(hook["command"])
    return found


def is_current(command: Optional[str] = None, path: Optional[str] = None) -> bool:
    """True if every EVENT runs exactly our `command` once (default: this copy's).

    Unlike a dry-run of update_hooks, the position of our entry among other
    tools' hooks does not matter.
    """
    command = command or hook_command()
    found = installed_commands(path)
    return all(found.get(event) == [command] for event in EVENTS)


def install_hooks(remove: bool = False, path: Optional[str] = None) -> Dict[str, Any]:
    """CLI wrapper: update and print a short report."""
    result = update_hooks(remove=remove, path=path)
    where = result["path"]
    if remove:
        if result["changed"]:
            print("Removed %d minitoo-clawdmeter hook(s) from %s" % (result["removed"], where))
        else:
            print("No minitoo-clawdmeter hooks found in %s (nothing changed)" % where)
    else:
        if result["changed"]:
            print("Installed minitoo-clawdmeter hooks in %s" % where)
        else:
            print("Hooks already installed in %s (nothing changed)" % where)
        print("  command: %s" % result["command"])
        print("  events : %s" % ", ".join(EVENTS))
    if result["backup"]:
        print("  backup : %s" % result["backup"])
    if result["changed"]:
        print("Restart Claude Code (or start a new session) for hooks to take effect.")
    return result
