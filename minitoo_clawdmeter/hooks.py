"""Install/remove our Claude Code hooks in ~/.claude/settings.json.

Wires EVENTS to `minitoo-clawdmeter hook`, which records the event and, when
the screen should change, starts a detached sync. Everything else in the
settings file -- including other tools' hooks -- is preserved as-is (the
file is only re-serialised with the same 2-space JSON layout Claude Code
uses). A timestamped backup is written next to it before any change, and
the new file replaces the old one atomically.

The settings path can be redirected with the `settings_path` argument or the
MINITOO_CLAUDE_SETTINGS environment variable (used by the tests).
"""

from __future__ import annotations

import json
import os
import re
import shlex
import shutil
import sys
import tempfile
import time
from typing import Any, Dict, List, Optional, Tuple

EVENTS = ["SessionStart", "UserPromptSubmit", "PostToolUse", "Notification", "Stop", "SessionEnd"]
HOOK_TIMEOUT_S = 10

LAUNCHER_NAME = "minitoo-clawdmeter"
MODULE_NAME = "minitoo_clawdmeter"

# Recognise ONLY our own hook commands: the launcher (by file name, quoted or
# not, possibly at another path) or `-m minitoo_clawdmeter`, followed by the
# `hook` subcommand. Deliberately does not match `ditoo-clawdmeter`, Clawd on
# Desk or anything else that merely mentions "clawd".
_OURS_RE = re.compile(
    r"""(?:^|[\s/"'])minitoo-clawdmeter["']?\s+hook(?:\s|$)"""
    r"""|\s-m\s+["']?minitoo_clawdmeter["']?\s+hook(?:\s|$)"""
)


class SettingsError(RuntimeError):
    pass


def settings_path(path: Optional[str] = None) -> str:
    return path or os.environ.get("MINITOO_CLAUDE_SETTINGS") or os.path.expanduser("~/.claude/settings.json")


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
    """
    exe = sys.executable
    try:
        real = os.path.realpath(exe)
        for alias in ("/opt/homebrew/bin/python3", "/usr/local/bin/python3"):
            if os.path.exists(alias) and os.path.realpath(alias) == real:
                return alias
    except OSError:
        pass
    return exe


def hook_command() -> str:
    """Explicit interpreter + explicit launcher path, shell-quoted.

    Claude Code runs hook commands through a shell with a minimal PATH, so
    `#!/usr/bin/env python3` could resolve to Apple's Python without Pillow.
    Pinning `sys.executable` (the interpreter running install-hooks) and the
    launcher's absolute path sidesteps PATH entirely. shlex.quote keeps paths
    with spaces (this project lives in "Divoom Minitoo Clawdmeter") intact.
    """
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    launcher = os.path.join(root, LAUNCHER_NAME)
    python = shlex.quote(_stable_python())
    if os.path.isfile(launcher):
        return "%s %s hook" % (python, shlex.quote(launcher))
    return "%s -m %s hook" % (python, MODULE_NAME)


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


def _read(path: str) -> Tuple[Dict[str, Any], Optional[str]]:
    if not os.path.exists(path):
        return {}, None
    with open(path, encoding="utf-8") as fh:
        raw = fh.read()
    if not raw.strip():
        return {}, raw
    try:
        data = json.loads(raw)
    except ValueError as exc:
        raise SettingsError("%s is not valid JSON (%s); refusing to touch it" % (path, exc)) from None
    if not isinstance(data, dict):
        raise SettingsError("%s does not contain a JSON object; refusing to touch it" % path)
    return data, raw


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
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        os.chmod(tmp, mode if mode is not None else 0o644)
        os.replace(tmp, target)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def update_hooks(remove: bool = False, path: Optional[str] = None,
                 command: Optional[str] = None) -> Dict[str, Any]:
    """Install (or remove) our hooks. Returns a summary dict; no printing.

    Only our own entries are added/removed; if the resulting JSON is identical
    nothing is written (and no backup is made).
    """
    path = settings_path(path)
    target = os.path.realpath(path)  # write through a symlinked settings file
    settings, raw = _read(target)
    original = json.loads(json.dumps(settings))  # deep copy for change detection
    command = command or hook_command()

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

    removed = 0
    for event in list(hooks.keys()):
        groups, n = _strip_ours(hooks[event])
        removed += n
        if n:
            if groups:
                hooks[event] = groups
            else:
                del hooks[event]
    if not remove:
        for event in EVENTS:
            groups = hooks.get(event, [])
            groups.append(_our_group(command))
            hooks[event] = groups

    if hooks:
        settings["hooks"] = hooks
    elif "hooks" in settings:
        del settings["hooks"]

    changed = settings != original
    backup = None
    if changed:
        if raw is not None:
            backup = _backup(target)
        _write_atomic(target, _serialize(settings))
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
        settings, _ = _read(os.path.realpath(settings_path(path)))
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
