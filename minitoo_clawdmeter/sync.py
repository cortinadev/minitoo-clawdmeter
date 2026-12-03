"""Keep the MiniToo in step with the session store.

Entry points:

* run_hook()  -- `minitoo-clawdmeter hook`, run by Claude Code on every hook
  event. Records the event in the session store and, only when what the
  screen should show differs from what was last sent successfully, spawns a
  detached `sync` process. Never talks to the device, never touches the
  network, never writes to stdout, always exits 0.

* run_sync()  -- `minitoo-clawdmeter sync`. Serialises device access with a
  blocking file lock (the MiniToo accepts a single client at a time), waits a
  moment to coalesce bursts, builds the scene and sends it only if its
  signature differs from the last one sent successfully; then re-reads the
  store and repeats until what it sent is what the store says.

* run_retrier() -- `minitoo-clawdmeter sync --retry`, started detached after
  a failed send: a few more attempts (30 s, 2 min, 10 min later), at most one
  retrier at a time, never holding the device lock while it waits.

Why no change can be lost (the A-B-A case: the state goes back to what was
last recorded while a send of something else is in flight):

  hook:  (1) write the session file      (2) compare with the recorded scene
  sync:  (a) send X  (b) record X        (c) re-read the store, loop if != X

If (c) sees the hook's write, the sync sends it. If it does not, the write
finished after (c) began, hence after (b), so (2) sees X recorded and the
hook spawns a sync whenever the store differs from X. A queued sync reads the
store only after it gets the device lock, so a hook that finds one queued may
rely on it. A sync that is still seeing changes after MAX_ROUNDS sends hands
over to a freshly spawned sync instead of stopping.

Locking: `device.lock` is the blocking device lock. `sync.queue` lets at most
one sync wait behind the running one: a sync that cannot take it knows another
sync is already queued. `sync.retry` is held by the pending retrier.

Signature: json.dumps(scene, sort_keys=True) of the scene actually sent. The
usage meters (5H, 7D, per-model) are quantised to what the screen can show
(see quantize_usage), so ticking reset countdowns, painted or not, do not
cause resends, but a visible change does (as does a percentage of a meter
that is not painted: it decides which meters are).

Locks, detached processes and deadlines are the platform's (oscompat): flock,
posix_spawn and SIGALRM on POSIX; msvcrt.locking, DETACHED_PROCESS and a
timer thread on Windows.

Imports of usage (urllib), render (Pillow) and the device layer are lazy:
the hook path must stay stdlib-light.
"""

from __future__ import annotations

import json
import math
import os
import sys
import time

from . import config, launch, oscompat, state

DEVICE_LOCK = "device.lock"
QUEUE_LOCK = "sync.queue"
SYNC_STATE = "sync_state.json"
LOG_NAME = "minitoo-clawdmeter.log"
LOG_MAX_BYTES = 256 * 1024

DEBOUNCE_S = 0.2          # coalesce hook bursts before reading the store
RETRY_BACKOFF_S = 60.0    # after a failed send, wait this long before the hook retries the same scene
# A transport job retries internally and is bounded at roughly 70 s worst case
# (3 helper runs x ~23 s); brightness + frames fit well inside these caps.
WORK_DEADLINE_S = 180     # hard cap for one send round once a sync holds the device lock
LOCK_WAIT_MAX_S = 420     # hard cap for waiting on the device lock
MAX_ROUNDS = 5            # sends per sync while the state keeps changing, then hand over

RETRY_LOCK = "sync.retry"
RETRY_SCHEDULE_S = (30, 120, 600)  # pauses before each retry of a failed send


# ---------------------------------------------------------------------------
# logging (never stdout: the hook's stdout goes into Claude's context)
# ---------------------------------------------------------------------------
def log(component: str, message: str) -> None:
    try:
        path = config.data_path(LOG_NAME)
        os.makedirs(config.config_dir(), exist_ok=True)
        try:
            if os.path.getsize(path) > LOG_MAX_BYTES:
                os.replace(path, path + ".1")
        except OSError:
            pass
        stamp = time.strftime("%Y-%m-%d %H:%M:%S")
        with open(path, "a", encoding="utf-8") as fh:
            fh.write("%s [%s %d] %s\n" % (stamp, component, os.getpid(), message))
    except Exception:  # noqa: BLE001 -- logging must never raise
        pass


# ---------------------------------------------------------------------------
# scene + signature
# ---------------------------------------------------------------------------
def _ceil_to(value: int, step: int) -> int:
    return -(-int(value) // step) * step


def _quantize_reset(minutes) -> int | None:
    """Reset countdown rounded UP to the step the screen shows for it: 5 min
    below 1 h ("45m"), 15 min below 5 h ("2h15"), whole hours below a day
    ("18h"), 6 h above ("3d6h"). Rounding up means the screen never promises
    a reset sooner than the real one."""
    if minutes is None:
        return None
    value = max(0, math.ceil(minutes))  # exact minutes may be fractional
    if value < 60:
        return _ceil_to(value, 5)
    if value < 5 * 60:
        return _ceil_to(value, 15)
    if value < 24 * 60:
        return _ceil_to(value, 60)
    return _ceil_to(value, 6 * 60)


def quantize_usage(usage: list | None) -> list | None:
    """Reduce the meters (usage.get_usage()) to what the screen will show.

    The scene, and so the signature, changes only when the picture would:

    * labels as drawn (meters.label); a meter without a drawable label or a
      percentage is dropped;
    * pct -> the whole 0..100 shown;
    * the painted meters are chosen here exactly as render chooses them
      (meters.pick, on those whole percentages); the others stay in the list
      with their pct, which decides what is painted, but with reset_min None,
      so their countdowns ticking cannot cause resends;
    * the one decision about a shared countdown: if both painted meters reset
      at most config.SAME_RESET_MIN apart, judged on the exact minutes given
      (never on rounded ones, which would flap around the threshold), both
      get the later reset and ``"shared_reset": True``; render obeys that
      mark and does not judge again;
    * reset_min -> rounded up, see _quantize_reset; a countdown past
      config.MAX_RESET_MIN is unknown (None).

    None if no meter is left.
    """
    if not isinstance(usage, list):
        return None
    from . import meters as rules  # lazy: the hook path never quantizes

    out = []
    for meter in usage:
        if not isinstance(meter, dict):
            continue
        label, pct = rules.label(meter.get("label")), rules.number(meter.get("pct"))
        if label and pct is not None:
            out.append({"label": label, "pct": rules.display_pct(pct),
                        "reset_min": rules.reset_minutes(meter.get("reset_min"))})
    if not out:
        return None
    painted = rules.pick([(m["label"], m["pct"]) for m in out])
    for i, meter in enumerate(out):
        if i not in painted:
            meter["reset_min"] = None
    if len(painted) == 2:
        a, b = (out[i] for i in painted)
        if rules.same_reset(a["reset_min"], b["reset_min"]):
            a["reset_min"] = b["reset_min"] = max(a["reset_min"], b["reset_min"])
            a["shared_reset"] = b["shared_reset"] = True
    for meter in out:
        meter["reset_min"] = _quantize_reset(meter["reset_min"])
    return out


def build_scene(cfg: dict, usage_data: dict | None = None,
                now: float | None = None) -> dict:
    scene = state.current_core(cfg, now=now)
    scene["usage"] = quantize_usage(usage_data)
    return scene


def signature(scene: dict) -> str:
    return json.dumps(scene, sort_keys=True, separators=(",", ":"))


def core_of(scene: dict | None) -> dict | None:
    if not isinstance(scene, dict):
        return None
    return {k: scene.get(k) for k in ("state", "counts", "attention", "animation")}


# ---------------------------------------------------------------------------
# sync state file: what was last sent successfully, and the last failure
# ---------------------------------------------------------------------------
def read_sync_state() -> dict:
    data = state.read_json(config.data_path(SYNC_STATE))
    return data if isinstance(data, dict) else {}


def write_sync_state(data: dict) -> None:
    state.write_json_atomic(config.data_path(SYNC_STATE), data)


def record_sent(scene: dict | None, brightness: int | None = None,
                stats: dict | None = None) -> None:
    """Remember what the screen shows now (call after a successful send)."""
    data = read_sync_state()
    if scene is not None:
        data["scene"] = scene
        data["signature"] = signature(scene)
        data["sent_at"] = time.time()
        if stats:
            data["stats"] = {k: v for k, v in stats.items() if isinstance(v, (int, float, str, bool, type(None)))}
    if brightness is not None:
        data["brightness"] = int(brightness)
    for key in ("failed_core", "failed_at", "failed_pid", "error"):
        data.pop(key, None)
    write_sync_state(data)


def record_failure(scene: dict, error: str) -> None:
    data = read_sync_state()
    data["failed_core"] = core_of(scene)
    data["failed_at"] = time.time()
    data["failed_pid"] = os.getpid()
    data["error"] = error[:300]
    write_sync_state(data)


# ---------------------------------------------------------------------------
# locks
# ---------------------------------------------------------------------------
def _open_lock(name: str) -> int:
    os.makedirs(config.config_dir(), exist_ok=True)
    # O_BINARY only exists (and only matters) on Windows; 0 elsewhere.
    return os.open(config.data_path(name), os.O_RDWR | os.O_CREAT | getattr(os, "O_BINARY", 0), 0o644)


def try_lock(name: str, attempts: int = 1, pause: float = 0.01) -> int | None:
    """Non-blocking exclusive lock; returns the fd or None if held elsewhere."""
    fd = _open_lock(name)
    for i in range(attempts):
        try:
            if oscompat.try_lock_fd(fd):
                return fd
        except OSError:
            os.close(fd)
            raise
        if i + 1 < attempts:
            time.sleep(pause)
    os.close(fd)
    return None


def release(fd: int | None) -> None:
    if fd is None:
        return
    try:
        oscompat.unlock_fd(fd)
    finally:
        os.close(fd)


class device_lock:
    """Blocking exclusive device lock (context manager).

    `on_wait` is called once if the lock is busy (CLI uses it to say so).
    """

    def __init__(self, on_wait: callable | None = None):
        self.on_wait = on_wait
        self.fd = None

    def __enter__(self):
        fd = try_lock(DEVICE_LOCK)
        if fd is None:
            if self.on_wait:
                self.on_wait()
            fd = _open_lock(DEVICE_LOCK)
            oscompat.lock_fd(fd)  # blocks; released by the holder or at its exit
        self.fd = fd
        return self

    def __exit__(self, *exc):
        release(self.fd)
        self.fd = None


def lock_free(name: str) -> bool:
    """True if nobody holds lock `name` right now (probe: take and drop it)."""
    try:
        fd = try_lock(name)
    except OSError:
        return True
    if fd is None:
        return False
    release(fd)
    return True


def queue_probe_free() -> bool:
    """True if no sync is currently queued (the queue lock is free)."""
    return lock_free(QUEUE_LOCK)


# ---------------------------------------------------------------------------
# device access (lazy imports)
# ---------------------------------------------------------------------------
def render_frames(scene):
    """scene -> (frames, frame_ms) via render (imports Pillow)."""
    from . import render
    return render.render_scene(scene)


def open_device(cfg):
    """A MiniToo context manager for `cfg` (single entry point; tests replace it)."""
    from .device import MiniToo
    return MiniToo.from_config(cfg)


def transport_errors() -> tuple:
    try:
        from .transport import TransportError
        return (TransportError,)
    except Exception:  # noqa: BLE001
        return ()


def send_scene(scene: dict, cfg: dict, *, brightness: int | None = None,
               renderer: callable | None = None,
               device_factory: callable | None = None) -> dict:
    """Render and push one scene (+ optional brightness). Caller holds the lock.

    Returns {"stats": show_frames() result or None, "brightness_applied": int|None,
    "brightness_error": str|None}. Raises on transport failure of the frames.
    """
    renderer = renderer or render_frames
    device_factory = device_factory or open_device
    frames, frame_ms = renderer(scene)
    result: dict = {"stats": None, "brightness_applied": None, "brightness_error": None}
    with device_factory(cfg) as dev:
        if brightness is not None:
            try:
                dev.set_brightness(int(brightness))
                result["brightness_applied"] = int(brightness)
            except Exception as exc:  # noqa: BLE001 -- retried on the next send
                result["brightness_error"] = str(exc)
        stats = dev.show_frames(frames, frame_ms=frame_ms)
        result["stats"] = stats if isinstance(stats, dict) else None
    return result


# ---------------------------------------------------------------------------
# sync
# ---------------------------------------------------------------------------
class _Deadline(BaseException):
    """Raised by the deadline (SIGALRM; a timer thread on Windows).
    BaseException so no `except Exception` swallows it."""


def _stuck() -> None:
    log("sync", "still stuck long after its deadline; exiting")


def _alarm(seconds: int) -> None:
    oscompat.set_deadline(seconds, _Deadline, on_stuck=_stuck)


def _alarm_off() -> None:
    oscompat.clear_deadline()


def run_sync(force: bool = False, cfg: dict | None = None, *,
             debounce: float = DEBOUNCE_S,
             renderer: callable | None = None,
             device_factory: callable | None = None,
             usage_fetch: callable | None = None,
             use_alarm: bool = False,
             schedule_retry: bool = False,
             max_rounds: int | None = None) -> dict:
    """Bring the screen in line with the session store.

    Returns a result dict: {"action": "queued-elsewhere" | "unchanged" |
    "sent" | "brightness" | "failed", "scene", "error", "rounds", ...}.

    After every successful send, and with the device lock still held, the
    store is read again and the new scene is sent if it differs, up to
    `max_rounds` sends; past that a fresh sync is spawned to carry on. With
    the hook's order (write the session, THEN compare with the recorded
    scene) and ours (record the sent scene, THEN re-read the sessions), a
    change can never fall between the two: see the module docstring.

    `force` skips the queue, the debounce and the first signature check.
    `use_alarm` (CLI only, main thread) arms deadlines (SIGALRM; a timer
    thread on Windows, see oscompat.set_deadline) so a stuck transport can
    never leave a sync hanging. `schedule_retry` (CLI) starts
    the detached retrier after a failed send.
    """
    queue_fd = None
    if not force:
        # Two short retries: a hook probing the queue holds it for microseconds.
        queue_fd = try_lock(QUEUE_LOCK, attempts=3, pause=0.01)
        if queue_fd is None:
            return {"action": "queued-elsewhere"}
    ctx = {"scene": None}
    try:
        if use_alarm:
            _alarm(LOCK_WAIT_MAX_S)
        with device_lock():
            release(queue_fd)  # let the next event queue one more sync behind us
            queue_fd = None
            if use_alarm:
                _alarm(WORK_DEADLINE_S)
            try:
                if debounce and not force:
                    time.sleep(debounce)
                result = _sync_rounds(force, cfg, renderer, device_factory, usage_fetch, ctx,
                                      use_alarm, max_rounds or MAX_ROUNDS)
            except _Deadline as exc:
                # Still holding the lock: record it so status shows it and a retry follows.
                error = "sync %s" % exc
                if ctx["scene"] is not None:
                    record_failure(ctx["scene"], error)
                log("sync", "aborted: %s" % error)
                result = {"action": "failed", "scene": ctx["scene"], "error": error, "retry": True}
    except _Deadline as exc:  # never got the device lock
        log("sync", "gave up waiting for the device lock: %s" % exc)
        result = {"action": "failed", "error": "waiting for the device lock %s" % exc}
    finally:
        release(queue_fd)
        if use_alarm:
            _alarm_off()
    if result.get("successor"):
        spawn_sync()
    if result.get("action") == "failed" and result.get("retry") and schedule_retry:
        try:
            spawn_retrier()
        except Exception as exc:  # noqa: BLE001
            log("sync", "could not start the retrier: %s" % exc)
    return result


def _sync_rounds(force, cfg_arg, renderer, device_factory, usage_fetch, ctx, use_alarm,
                 max_rounds) -> dict:
    result = None
    for rnd in range(max_rounds + 1):
        cfg = cfg_arg or config.load()
        usage_data = None
        if cfg.get("usage"):
            from . import usage
            usage_data = usage.get_usage(cfg, fetch=usage_fetch)
        scene = build_scene(cfg, usage_data)
        sig = signature(scene)
        prev = read_sync_state()

        first = rnd == 0
        want_brightness = cfg.get("brightness")
        brightness = None
        # Brightness is tried once per sync (first round); a failure is retried next time.
        if first and want_brightness is not None and (force or prev.get("brightness") != want_brightness):
            brightness = int(want_brightness)
        frames_needed = (force and first) or prev.get("signature") != sig

        if not frames_needed and brightness is None:
            if prev.get("failed_at"):
                _clear_failure()  # what failed is no longer wanted: nothing to retry
            return result or {"action": "unchanged", "scene": scene, "signature": sig, "rounds": 0}

        if rnd == max_rounds:
            # The state kept changing during every send: let a fresh process take
            # over (it queues behind us) instead of holding the device forever.
            log("sync", "state still changing after %d sends; handing over" % max_rounds)
            out = dict(result or {"action": "sent"})
            out["successor"] = True
            return out

        if not cfg.get("mac"):
            error = ("no device configured (run: minitoo-clawdmeter setup, "
                     "or configure --mac AA-BB-CC-DD-EE-FF)")
            record_failure(scene, error)
            log("sync", error)
            return {"action": "failed", "scene": scene, "error": error}

        ctx["scene"] = scene
        if not frames_needed:
            # Only the brightness setting changed.
            try:
                with (device_factory or open_device)(cfg) as dev:
                    dev.set_brightness(brightness)
            except Exception as exc:  # noqa: BLE001
                log("sync", "brightness failed: %s" % exc)
                return {"action": "failed", "scene": scene, "error": str(exc)}
            record_sent(None, brightness=brightness)
            log("sync", "brightness %s" % brightness)
            result = {"action": "brightness", "scene": scene, "brightness": brightness, "rounds": rnd + 1}
        else:
            try:
                sent = send_scene(scene, cfg, brightness=brightness, renderer=renderer,
                                  device_factory=device_factory)
            except Exception as exc:  # noqa: BLE001 -- transport or render failure: keep old signature
                error = str(exc) or exc.__class__.__name__
                record_failure(scene, error)
                log("sync", "send failed (%s): %s" % (exc.__class__.__name__, error))
                return {"action": "failed", "scene": scene, "error": error, "retry": True}
            # Record FIRST, then re-read the store on the next round (see run_sync).
            record_sent(scene, brightness=sent["brightness_applied"], stats=sent["stats"])
            if sent["brightness_error"]:
                log("sync", "brightness failed (will retry): %s" % sent["brightness_error"])
            stats = sent["stats"] or {}
            log("sync", "sent %s counts=%s usage=%s (%s bytes, %.1fs)" % (
                scene["state"], scene["counts"], scene["usage"],
                stats.get("payload_bytes", "?"), float(stats.get("elapsed_s") or 0)))
            result = {"action": "sent", "scene": scene, "signature": sig, "stats": sent["stats"],
                      "brightness": sent["brightness_applied"], "rounds": rnd + 1}
        ctx["scene"] = None
        if use_alarm:
            _alarm(WORK_DEADLINE_S)  # every round gets its own budget
    raise AssertionError("unreachable")  # pragma: no cover


def _clear_failure() -> None:
    data = read_sync_state()
    for key in ("failed_core", "failed_at", "failed_pid", "error"):
        data.pop(key, None)
    write_sync_state(data)


# ---------------------------------------------------------------------------
# bounded retry after a failed send (no hook event may ever come again)
# ---------------------------------------------------------------------------
def spawn_retrier() -> bool:
    """Start the detached retrier unless one is already pending."""
    if not lock_free(RETRY_LOCK):
        return False
    argv, env = _cli_command("sync", "--retry")
    _spawn_detached(argv, env)
    return True


def run_retrier(schedule=None, sleep=time.sleep, **sync_kwargs) -> dict:
    """Retry a failed send a few times with growing pauses, then give up.

    Holds `sync.retry` (so at most one retrier exists) but never the device
    lock while it waits. Each attempt is an ordinary run_sync(); if some other
    sync has already succeeded in the meantime it exits without doing anything.
    """
    fd = try_lock(RETRY_LOCK)
    if fd is None:
        return {"action": "retry-pending-elsewhere"}
    me = os.getpid()
    try:
        os.ftruncate(fd, 0)
        os.write(fd, str(me).encode())
    except OSError:
        pass
    last_end = time.time()
    result = {"action": "gave-up"}
    try:
        for delay in (RETRY_SCHEDULE_S if schedule is None else schedule):
            sleep(delay)
            if not read_sync_state().get("failed_at"):
                result = {"action": "resolved"}
                break
            attempt = run_sync(schedule_retry=False, **sync_kwargs)
            last_end = time.time()
            if attempt.get("action") in ("sent", "unchanged", "brightness"):
                result = attempt
                break
            result = dict(attempt, action="gave-up", last=attempt.get("action"))
    finally:
        release(fd)
    if result["action"] == "gave-up":
        log("retry", "giving up after %d attempts" % len(RETRY_SCHEDULE_S if schedule is None else schedule))
    # Hand-over: a failure recorded by ANOTHER process after our last attempt
    # could not start its own retrier while we held the lock.
    st = read_sync_state()
    if (st.get("failed_at") and st.get("failed_pid") not in (None, me)
            and float(st["failed_at"]) >= last_end):
        spawn_retrier()
    return result


# ---------------------------------------------------------------------------
# hook fast path
# ---------------------------------------------------------------------------
def _cli_command(*args):
    """argv + env to run this CLI in a fresh interpreter, whatever launched us.

    The same entry point as the hook command (launch.cli_argv): the detached
    sync inherits the hook's working directory, the open project's folder,
    which must never end up on its sys.path."""
    return launch.cli_argv(sys.executable, *args), dict(os.environ)


def _sync_command():
    return _cli_command("sync")


def _spawn_detached(argv, env) -> None:
    """Start a process fully detached: new session (a detached, windowless
    process on Windows), stdio on the null device, no wait."""
    if not sys.executable:
        raise RuntimeError("cannot locate the Python interpreter")
    oscompat.spawn_detached(argv, env)


def spawn_sync() -> None:
    """Start `sync` fully detached."""
    argv, env = _sync_command()
    _spawn_detached(argv, env)


def _usage_refresh_due(cfg: dict, now: float) -> bool:
    if not cfg.get("usage"):
        return False
    try:
        mtime = os.path.getmtime(config.data_path(config.USAGE_CACHE))
    except OSError:
        return True
    return now - mtime >= max(config.MIN_USAGE_TTL, float(cfg.get("usage_ttl") or 0))


def needs_sync(cfg: dict, now: float | None = None) -> str | None:
    """Decide (cheaply) whether the screen needs a sync. Returns a reason or None."""
    now = time.time() if now is None else now
    if not cfg.get("mac"):
        return None  # nothing to talk to
    core = state.current_core(cfg, now=now)
    sent = read_sync_state()
    if core != core_of(sent.get("scene")):
        if sent.get("failed_core") == core and now - float(sent.get("failed_at") or 0) < RETRY_BACKOFF_S:
            return None  # this very scene just failed; let the device rest a bit
        return "state"
    if _usage_refresh_due(cfg, now):
        return "usage"
    return None


def handle_hook_payload(payload: dict, spawn: callable | None = None,
                        now: float | None = None) -> str | None:
    """Apply one hook event; spawn a sync if needed. Returns the spawn reason."""
    spawn = spawn or spawn_sync  # looked up at call time so tests can replace it
    now = time.time() if now is None else now
    cfg = config.load()
    state.apply_event(payload, now=now)
    reason = needs_sync(cfg, now=now)
    if reason and queue_probe_free():
        spawn()
        return reason
    return None


def _read_payload(stream) -> str:
    """The hook's stdin as text. Claude Code writes UTF-8 whatever the locale,
    so the bytes are decoded as UTF-8 here: a text stdin would use the locale's
    encoding (cp1252 on most Windows setups) and could fail on, or garble, a
    prompt or tool output in another script."""
    buffer = getattr(stream, "buffer", None)
    if buffer is None:
        return stream.read()  # already text (tests pass a StringIO)
    return buffer.read().decode("utf-8", "replace")


def run_hook(stdin=None) -> int:
    """Entry point of `minitoo-clawdmeter hook`. Silent; always returns 0."""
    try:
        stream = stdin if stdin is not None else sys.stdin
        raw = "" if stream is None or stream.isatty() else _read_payload(stream)
        payload = json.loads(raw) if raw.strip() else {}
        if not isinstance(payload, dict):
            payload = {}
        handle_hook_payload(payload)
    except Exception as exc:  # noqa: BLE001 -- never disrupt Claude Code
        log("hook", "error: %s: %s" % (exc.__class__.__name__, exc))
    return 0
