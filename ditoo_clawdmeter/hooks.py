"""Install/remove Claude Code hooks in ~/.claude/settings.json.

Wires a subset of events to `ditoo-clawdmeter hook`, which reads the event on
stdin and updates the device. Existing unrelated hooks are preserved.
"""

from __future__ import annotations

import json
import os
import sys

SETTINGS_PATH = os.path.expanduser("~/.claude/settings.json")
# Match either the console-script/launcher name or the `-m` module name, so
# uninstall works regardless of how the hook command was generated.
MARKERS = ("ditoo-clawdmeter", "ditoo_clawdmeter")
EVENTS = ["UserPromptSubmit", "Notification", "Stop", "SessionStart", "SessionEnd"]


def _is_ours(command: str) -> bool:
    return any(marker in command for marker in MARKERS)


def _command() -> str:
    """Build the hook command as an explicit interpreter + explicit script path.

    Claude Code runs hook commands with a minimal PATH (no Homebrew, etc.), so
    anything relying on `env python3` resolving to a Python with Pillow
    installed (e.g. this project's own `#!/usr/bin/env python3` launcher
    script executed bare) silently crashes at import time -- Apple's system
    Python at /usr/bin/python3 doesn't have it. Pinning both `sys.executable`
    (the interpreter that ran `install-hooks`, guaranteed to have our deps)
    and the launcher's absolute path sidesteps PATH entirely.
    """
    launcher = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "ditoo-clawdmeter")
    if os.path.exists(launcher):
        return f'"{sys.executable}" "{launcher}" hook'
    return f'"{sys.executable}" -m ditoo_clawdmeter hook'


def _load_settings() -> dict:
    if os.path.exists(SETTINGS_PATH):
        try:
            with open(SETTINGS_PATH) as fh:
                return json.load(fh)
        except (json.JSONDecodeError, OSError):
            pass
    return {}


def _strip_ours(groups):
    """Drop hook groups that reference our command; return cleaned list."""
    cleaned = []
    for group in groups:
        hooks = [h for h in group.get("hooks", []) if not _is_ours(h.get("command", ""))]
        if hooks:
            group = dict(group)
            group["hooks"] = hooks
            cleaned.append(group)
    return cleaned


def install_hooks(remove: bool = False):
    settings = _load_settings()
    hooks = settings.get("hooks", {})
    command = _command()

    for event in EVENTS:
        groups = _strip_ours(hooks.get(event, []))
        if not remove:
            groups.append({"hooks": [{"type": "command", "command": command}]})
        if groups:
            hooks[event] = groups
        elif event in hooks:
            del hooks[event]

    if hooks:
        settings["hooks"] = hooks
    elif "hooks" in settings:
        del settings["hooks"]

    os.makedirs(os.path.dirname(SETTINGS_PATH), exist_ok=True)
    with open(SETTINGS_PATH, "w") as fh:
        json.dump(settings, fh, indent=2)

    action = "Removed" if remove else "Installed"
    print(f"{action} Ditoo hooks in {SETTINGS_PATH}")
    if not remove:
        print(f"  command: {command}")
        print("  events : " + ", ".join(EVENTS))
        print("Restart Claude Code (or start a new session) for hooks to take effect.")
