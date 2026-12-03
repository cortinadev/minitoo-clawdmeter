"""Per-session state store and aggregation across all Claude Code sessions.

Each Claude Code session gets one small JSON file in
<config_dir>/sessions/<session_id>.json, written atomically by the hook:

    {"session_id": "...", "state": "working", "ts": 1733200000.0,
     "cwd": "/path/to/project", "attention": null, "event": "PostToolUse"}

The aggregate over all live sessions decides what the MiniToo shows:
any waiting -> "waiting"; else any working -> "working"; else any idle ->
"idle"; no sessions -> "sleep". Sessions not updated for `stale_hours` are
considered dead and are deleted when the store is read. So are sessions whose
Claude Code process is known (see find_owner_pid) and has exited.

SessionEnd deletes the file and leaves a short-lived tombstone
(<session_id>.ended) so a late Stop/PostToolUse hook of the same session
cannot bring it back.

This module is on the hook fast path (runs on every tool call): stdlib only,
no network, no Pillow.
"""

from __future__ import annotations

import json
import os
import time

from . import config, oscompat

SESSION_STATES = ("working", "waiting", "idle")

# Claude Code hook event -> new session state. None = delete the session.
# Events not listed here (SubagentStop, PreCompact, ...) leave the state alone.
# Only some of these are installed by install-hooks; the others are mapped so
# that they behave sensibly if they ever reach us.
EVENT_STATES: dict = {
    "SessionStart": "idle",
    "UserPromptSubmit": "working",
    "PreToolUse": "working",
    "PostToolUse": "working",
    "PostToolUseFailure": "working",
    "Notification": "waiting",
    "PermissionRequest": "waiting",
    "Elicitation": "waiting",
    "Stop": "idle",
    "StopFailure": "idle",
    "SessionEnd": None,
}

# Notification.notification_type -> short message for the screen.
ATTENTION_MESSAGES = {
    "permission_prompt": "Permission needed!",
    "elicitation_dialog": "Question for you",
}
# Events that are themselves a request for attention.
EVENT_ATTENTION = {
    "PermissionRequest": "Permission needed!",
    "Elicitation": "Question for you",
}
DEFAULT_ATTENTION = "Needs attention"
# Purely informational notifications: they do not mean Claude is waiting.
IGNORED_NOTIFICATIONS = {"auth_success"}
# "Claude is waiting for your input": sent ~60 s after every Stop, so it must
# NOT ask for attention (every stopped session would end up waiting and hide
# the working ones). It means "idle": it keeps an idle session idle and moves
# a working one to idle -- the signal Stop never sends after an Esc interrupt.
IDLE_NOTIFICATIONS = {"idle_prompt"}

# A session file is rewritten when nothing changed only if it is this old
# (keeps `ts` fresh for stale detection without a write on every tool call).
TOUCH_INTERVAL = 60.0

# After SessionEnd, other events of that session are ignored for this long.
TOMBSTONE_S = 30.0
TOMBSTONE_EXT = ".ended"

# A session whose Claude Code process has exited is only dropped once it has
# also been silent this long (never while its events are still arriving).
PID_GRACE_S = 60.0

# Allowed file-name characters for session ids (no `re`: keep the hook import-light).
_SAFE_CHARS = frozenset("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789._-")
_MAX_ID = 100

# Process names between the hook and Claude Code that are skipped when looking
# for the Claude Code process, and the names accepted as Claude Code itself.
_WRAPPERS = frozenset({"sh", "bash", "zsh", "dash", "ksh", "fish", "env", "timeout", "nice",
                       "nohup", "caffeinate"})
# Windows only (names without .exe): Claude Code runs hooks through Git Bash
# (whose bin\bash.exe starts usr\bin\bash.exe) or cmd; a venv's python.exe
# and the py launcher start the real interpreter as a child process.
_WINDOWS_WRAPPERS = frozenset({"cmd", "powershell", "pwsh", "python", "pythonw", "py"})
_CLAUDE_NAMES = frozenset({"claude", "claude-code", "node", "bun"})


# ---------------------------------------------------------------------------
# small helpers
# ---------------------------------------------------------------------------
def write_json_atomic(path: str, data: object) -> None:
    """Write JSON to `path` atomically (temp file in the same dir + rename)."""
    directory = os.path.dirname(path)
    os.makedirs(directory, exist_ok=True)
    tmp = os.path.join(directory, ".%s.%d.tmp" % (os.path.basename(path), os.getpid()))
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(data, fh, separators=(",", ":"))
    oscompat.replace_file(tmp, path)


def read_json(path: str) -> object:
    try:
        return json.loads(oscompat.read_text(path))
    except (OSError, ValueError):
        return None


def session_id_of(payload: dict) -> str | None:
    """The payload's session id as a non-empty string, or None."""
    sid = payload.get("session_id")
    if sid is None or isinstance(sid, bool):
        return None
    sid = str(sid).strip()
    return sid or None


def safe_session_id(session_id: object) -> str:
    """File-name-safe id. Ids that need changing get a short hash suffix, so two
    different ids can never end up in the same file (Claude's UUIDs pass as-is)."""
    raw = str(session_id if session_id is not None else "").strip()
    if raw and len(raw) <= _MAX_ID and not raw.startswith(".") and all(c in _SAFE_CHARS for c in raw):
        return raw
    import hashlib  # only for unusual ids: keeps the common hook path import-light
    digest = hashlib.sha1(raw.encode("utf-8", "surrogatepass")).hexdigest()[:12]
    cleaned = "".join(c if c in _SAFE_CHARS else "_" for c in raw[:_MAX_ID]).lstrip(".")
    return "%s-%s" % (cleaned or "id", digest)


def session_path(session_id: object) -> str:
    return os.path.join(config.sessions_dir(), safe_session_id(session_id) + ".json")


def tombstone_path(session_id: object) -> str:
    return os.path.join(config.sessions_dir(), safe_session_id(session_id) + TOMBSTONE_EXT)


# ---------------------------------------------------------------------------
# which process owns a session
# ---------------------------------------------------------------------------
def _ps_entry(pid: int):
    """(ppid, process name) of `pid` via ps, or None."""
    import subprocess  # rare path (new session / SessionStart): keep it out of the import cost
    try:
        out = subprocess.run(["ps", "-o", "ppid=,comm=", "-p", str(int(pid))],
                             capture_output=True, text=True, timeout=2)
    except (OSError, subprocess.SubprocessError, ValueError):
        return None
    parts = out.stdout.strip().split(None, 1)
    if out.returncode != 0 or len(parts) != 2 or not parts[0].isdigit():
        return None
    return int(parts[0]), os.path.basename(parts[1].strip())


def find_owner_pid(start: int | None = None, lookup=None) -> int:
    """PID of the Claude Code process that ran this hook, or 0 if unsure.

    Walks up from the hook's parent, skipping shells/wrappers (Claude Code runs
    hooks through `sh -c`, which may or may not exec us), and accepts the first
    other ancestor only if it is named like Claude Code (`claude`, or `node`/
    `bun` running it). Anything else -> 0, and the session then relies on
    `stale_hours` alone: a wrong PID must never make a live session vanish.

    On Windows the ancestry comes from one process snapshot (no `ps` there)
    and a few more names count as wrappers (_WINDOWS_WRAPPERS).
    """
    wrappers = _WRAPPERS
    if oscompat.is_windows():
        wrappers = _WRAPPERS | _WINDOWS_WRAPPERS
        if lookup is None:
            lookup = oscompat.process_table().get
    lookup = lookup or _ps_entry
    pid = os.getppid() if start is None else start
    for _ in range(6):
        if pid <= 1:
            return 0
        entry = lookup(pid)
        if not entry:
            return 0
        ppid, name = entry
        name = name.lower().lstrip("-")
        if name in wrappers:
            pid = ppid
            continue
        return pid if name in _CLAUDE_NAMES else 0
    return 0


def pid_alive(pid: int) -> bool:
    """False only if process `pid` is known to have exited (see oscompat.pid_alive)."""
    return oscompat.pid_alive(pid)


def attention_message(payload: dict) -> str:
    """Short on-screen text for a Notification payload."""
    kind = str(payload.get("notification_type") or "").strip().lower()
    if kind in ATTENTION_MESSAGES:
        return ATTENTION_MESSAGES[kind]
    text = str(payload.get("message") or "").lower()
    if "permission" in text:
        return ATTENTION_MESSAGES["permission_prompt"]
    if "question" in text or "elicitation" in text:
        return ATTENTION_MESSAGES["elicitation_dialog"]
    return DEFAULT_ATTENTION


def is_idle_prompt(payload: dict) -> bool:
    """The 'waiting for your input' notification (by type, or by text if untyped)."""
    kind = str(payload.get("notification_type") or "").strip().lower()
    if kind:
        return kind in IDLE_NOTIFICATIONS
    text = str(payload.get("message") or "").lower()
    return "waiting for your input" in text or "waiting for input" in text


# ---------------------------------------------------------------------------
# applying hook events
# ---------------------------------------------------------------------------
def apply_event(payload: dict, now: float | None = None) -> bool:
    """Update the session store from one hook payload.

    Returns True if a session file was written or deleted. Cheap no-op when
    the event does not change anything (e.g. PostToolUse on a working session).
    """
    now = time.time() if now is None else now
    event = payload.get("hook_event_name")
    if not isinstance(event, str) or event not in EVENT_STATES:
        return False  # SubagentStop and friends: no state change
    sid = session_id_of(payload)
    if sid is None:
        return False  # no session to attach it to: a phantom session would pin the screen
    path = session_path(sid)
    new_state = EVENT_STATES[event]

    if new_state is None:  # SessionEnd
        _touch(tombstone_path(sid), now)
        try:
            oscompat.remove_file(path)  # Windows: retried while a sync is reading it
            return True
        except FileNotFoundError:
            return False

    if event != "SessionStart" and _recently_ended(sid, now):
        return False  # a straggler of a session that has just ended

    if event == "Notification" and \
            str(payload.get("notification_type") or "").lower() in IGNORED_NOTIFICATIONS:
        return False

    current = read_json(path)
    if not isinstance(current, dict):
        current = None
    if event == "SessionStart" and current and payload.get("source") == "compact":
        return False  # auto-compaction mid-turn: keep whatever state we had

    attention = None
    if event == "Notification":
        if is_idle_prompt(payload):
            if current and current.get("state") == "waiting":
                # a real question/permission is still pending: keep it on screen
                new_state, attention = "waiting", current.get("attention")
            else:
                new_state = "idle"  # idle stays idle (ts refresh), working -> idle
        else:
            attention = attention_message(payload)
    elif event in EVENT_ATTENTION:
        attention = EVENT_ATTENTION[event]

    cwd = payload.get("cwd") if isinstance(payload.get("cwd"), str) else None
    cwd = cwd or (current or {}).get("cwd")
    if (
        current
        and current.get("state") == new_state
        and current.get("attention") == attention
        and current.get("cwd") == cwd
        and event != "SessionStart"
        and 0 <= now - _ts(current) < TOUCH_INTERVAL
    ):
        return False

    if event == "SessionStart":
        _unlink(tombstone_path(sid))
    # Look up the owning Claude Code process once per session (and again on
    # SessionStart, e.g. a resume in a new process): costs a few ms of `ps`.
    pid = (current or {}).get("pid")
    if current is None or event == "SessionStart" or not isinstance(pid, int):
        pid = owner_pid_finder()

    write_json_atomic(path, {
        "session_id": sid,
        "state": new_state,
        "ts": now,
        "cwd": cwd,
        "attention": attention,
        "event": event,
        "pid": pid,
    })
    return True


def owner_pid_finder() -> int:
    """Indirection so tests can stub the process lookup."""
    try:
        return find_owner_pid()
    except Exception:  # noqa: BLE001 -- never let this break the hook
        return 0


def _touch(path: str, now: float) -> None:
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w"):
            pass
        os.utime(path, (now, now))
    except OSError:
        pass


def _recently_ended(sid: str, now: float) -> bool:
    try:
        ended = os.path.getmtime(tombstone_path(sid))
    except OSError:
        return False
    return 0 <= now - ended < TOMBSTONE_S


# ---------------------------------------------------------------------------
# reading / aggregating
# ---------------------------------------------------------------------------
def load_sessions(cfg: dict | None = None, now: float | None = None,
                  cleanup: bool = True) -> tuple[list[dict], list[dict]]:
    """Return (live, stale) sessions. With cleanup, stale files are deleted."""
    cfg = cfg or config.load()
    now = time.time() if now is None else now
    max_age = float(cfg.get("stale_hours") or config.DEFAULTS["stale_hours"]) * 3600.0
    directory = config.sessions_dir()
    try:
        names = os.listdir(directory)
    except OSError:
        return [], []
    live, stale = [], []
    for name in names:
        if name.endswith(TOMBSTONE_EXT) and cleanup:
            tomb = os.path.join(directory, name)
            try:
                if now - os.path.getmtime(tomb) > TOMBSTONE_S:
                    _unlink(tomb)
            except OSError:
                pass
            continue
        if name.startswith(".") or not name.endswith(".json"):
            continue
        path = os.path.join(directory, name)
        data = read_json(path)
        if not isinstance(data, dict) or data.get("state") not in SESSION_STATES:
            # corrupt/foreign file: only drop it once it is old enough
            try:
                is_old = now - os.path.getmtime(path) > max_age
            except OSError:
                continue
            if is_old and cleanup:
                _unlink(path)
            continue
        data["session_id"] = data.get("session_id") or name[:-5]
        ts = data["ts"] = _ts(data)
        pid = data.get("pid")
        owner_gone = (isinstance(pid, int) and pid > 1 and now - ts > PID_GRACE_S
                      and not pid_alive(pid))
        if owner_gone:
            data["dead"] = True
        if now - ts > max_age or owner_gone:
            stale.append(data)
            if cleanup:
                _unlink(path)
        else:
            live.append(data)
    live.sort(key=lambda s: s["ts"], reverse=True)
    return live, stale


def _ts(data: dict) -> float:
    try:
        return float(data.get("ts") or 0)
    except (TypeError, ValueError):
        return 0.0


def _unlink(path: str) -> None:
    try:
        os.unlink(path)
    except OSError:
        pass


def aggregate(sessions: list[dict]) -> dict:
    """Collapse sessions into {"state", "counts", "attention"}."""
    counts = {s: 0 for s in SESSION_STATES}
    for sess in sessions:
        if sess.get("state") in counts:
            counts[sess["state"]] += 1
    attention = None
    if counts["waiting"]:
        state = "waiting"
        waiting = [s for s in sessions if s.get("state") == "waiting"]
        newest = max(waiting, key=_ts)
        attention = newest.get("attention") or DEFAULT_ATTENTION
    elif counts["working"]:
        state = "working"
    elif counts["idle"]:
        state = "idle"
    else:
        state = "sleep"
    return {"state": state, "counts": counts, "attention": attention}


def scene_core(agg: dict, cfg: dict) -> dict:
    """The session-derived part of the scene (everything except usage)."""
    return {
        "state": agg["state"],
        "counts": dict(agg["counts"]),
        "attention": agg["attention"],
        "animation": cfg.get("animation") or config.DEFAULTS["animation"],
    }


def current_core(cfg: dict | None = None, now: float | None = None) -> dict:
    cfg = cfg or config.load()
    live, _ = load_sessions(cfg, now=now, cleanup=True)
    return scene_core(aggregate(live), cfg)
