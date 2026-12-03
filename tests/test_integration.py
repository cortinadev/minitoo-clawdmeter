"""Integration tests across hook -> session store -> sync -> device (no Bluetooth, no network).

Written by the tester after integrating the device, view and app layers. They
look at what happens BETWEEN the parts: a hook event arriving while a send is
in flight, the real launcher fed hostile stdin through `sh -c`, the generated
hook command run exactly as Claude Code runs it, install-hooks on odd settings
files, and the rendered counts staying on screen.

Tests marked ``expectedFailure`` reproduce bugs that are still open; each one
says what is wrong. When the bug is fixed the test reports an "unexpected
success": remove the decorator then, so it guards against the bug coming back.

Run with `python3 -m unittest discover -s tests` (or pytest).
"""

import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from minitoo_clawdmeter import config, hooks, state, sync  # noqa: E402

LAUNCHER = os.path.join(ROOT, "minitoo-clawdmeter")
POSIX_ONLY = unittest.skipIf(sys.platform == "win32", "POSIX only; Windows is simulated in test_windows.py")

try:
    import PIL  # noqa: F401
    HAVE_PIL = True
except ImportError:
    HAVE_PIL = False


class IsolatedCase(unittest.TestCase):
    """Temporary MINITOO_CONFIG_DIR and settings path; restores the environment."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="minitoo-integ-")
        self._saved_env = {k: v for k, v in os.environ.items() if k.startswith("MINITOO_")}
        for key in self._saved_env:
            del os.environ[key]
        self.cfgdir = os.path.join(self.tmp, "cfg")
        os.environ["MINITOO_CONFIG_DIR"] = self.cfgdir
        os.environ["MINITOO_CLAUDE_SETTINGS"] = os.path.join(self.tmp, "settings.json")

    def tearDown(self):
        for key in [k for k in os.environ if k.startswith("MINITOO_")]:
            del os.environ[key]
        os.environ.update(self._saved_env)
        shutil.rmtree(self.tmp, ignore_errors=True)


# ---------------------------------------------------------------------------
# hook events arriving while a send is in flight
# ---------------------------------------------------------------------------
class _GatedDevice:
    """Fake MiniToo whose show_frames blocks until the test opens the gate."""

    def __init__(self, owner):
        self.owner = owner

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def show_frames(self, frames, frame_ms=500):
        self.owner.sending.set()
        if not self.owner.gate.wait(10):
            raise RuntimeError("test gate never opened")
        return {"ok": True, "payload_bytes": 1, "elapsed_s": 0.0}

    def set_brightness(self, value):  # pragma: no cover - brightness is never configured here
        raise AssertionError("brightness must not be sent by these tests")


class InFlightRaceTest(IsolatedCase):
    """A send takes ~4 s on the real device. Hooks keep arriving meanwhile.

    The screen must end up showing the final state once every sync the hooks
    asked for has run (the real hook spawns a detached sync; here every spawn
    request is executed after the in-flight send completes).
    """

    def setUp(self):
        super().setUp()
        os.environ["MINITOO_MAC"] = "00-00-00-00-00-00"
        os.environ["MINITOO_USAGE"] = "0"
        self.gate = threading.Event()
        self.sending = threading.Event()
        self.spawn_requests = 0

    # -- helpers -----------------------------------------------------------
    def renderer(self, scene):
        return ["frame"], 500

    def plain_factory(self, cfg):
        gate = threading.Event()
        gate.set()
        owner = type("Owner", (), {"gate": gate, "sending": threading.Event()})()
        return _GatedDevice(owner)

    def gated_factory(self, cfg):
        return _GatedDevice(self)

    def run_sync(self, factory):
        return sync.run_sync(debounce=0, renderer=self.renderer, device_factory=factory)

    def hook(self, sid, event, **extra):
        payload = {"session_id": sid, "hook_event_name": event, "cwd": "/w/" + sid}
        payload.update(extra)

        def spawn():
            self.spawn_requests += 1
        return sync.handle_hook_payload(payload, spawn=spawn)

    def screen_core(self):
        return sync.core_of(sync.read_sync_state().get("scene"))

    def live_core(self):
        return state.current_core(config.load())

    def run_with_change_during_send(self, change):
        """Start a sync that blocks inside show_frames, apply `change`, finish everything.

        Only spawn requests made by `change` count: the sync started here is
        the one the earlier events asked for.
        """
        self.spawn_requests = 0
        results = []
        worker = threading.Thread(target=lambda: results.append(self.run_sync(self.gated_factory)))
        worker.start()
        try:
            self.assertTrue(self.sending.wait(5), "the in-flight sync never reached the device")
            change()
        finally:
            self.gate.set()
            worker.join(10)
        self.assertFalse(worker.is_alive())
        self.assertEqual(results[0]["action"], "sent")
        # Every sync the hooks asked for now runs (the real ones are detached processes).
        pending, self.spawn_requests = self.spawn_requests, 0
        for _ in range(pending):
            self.run_sync(self.plain_factory)

    # -- control: a change to a NEW state is picked up ---------------------
    def test_new_state_during_send_is_sent_afterwards(self):
        self.hook("a", "SessionStart", source="startup")
        self.run_sync(self.plain_factory)                     # screen: idle
        self.hook("a", "UserPromptSubmit")                    # -> working, send in flight
        self.run_with_change_during_send(
            lambda: self.hook("a", "Notification", notification_type="permission_prompt"))
        self.assertEqual(self.screen_core(), self.live_core())
        self.assertEqual(self.screen_core()["state"], "waiting")

    # -- A-B-A: state returns to what was last RECORDED while a send runs ----
    def test_quick_turn_during_send_is_not_lost(self):
        """BUG (sync.needs_sync): idle on screen -> prompt (sync sends 'working') ->
        Stop while that send is in flight. The hook compares with the last
        RECORDED scene (still idle), sees no difference and spawns nothing; the
        in-flight sync then records 'working'. Screen: working; truth: idle.
        Reproduced on the real MiniToo (Stop 1 s after the prompt)."""
        self.hook("a", "SessionStart", source="startup")
        self.run_sync(self.plain_factory)                     # screen: idle
        self.hook("a", "UserPromptSubmit")
        self.run_with_change_during_send(lambda: self.hook("a", "Stop"))
        self.assertEqual(self.live_core()["state"], "idle")
        self.assertEqual(self.screen_core(), self.live_core())

    def test_permission_granted_during_send_is_not_lost(self):
        """BUG: working on screen -> permission prompt (sync sends 'waiting') ->
        granted (PostToolUse) during that send. Screen stays on
        'Permission needed!' until some later hook event."""
        self.hook("a", "UserPromptSubmit")
        self.run_sync(self.plain_factory)                     # screen: working
        self.hook("a", "Notification", notification_type="permission_prompt")
        self.run_with_change_during_send(lambda: self.hook("a", "PostToolUse"))
        self.assertEqual(self.live_core()["state"], "working")
        self.assertEqual(self.screen_core(), self.live_core())

    def test_session_opened_and_closed_during_send_ends_in_sleep(self):
        """BUG: sleep on screen -> SessionStart (sync sends idle 1) -> SessionEnd
        during that send (a short `claude -p`). No session is left, so no hook
        will ever fire again: the screen shows an idle session forever."""
        self.run_sync(self.plain_factory)                     # screen: sleep
        self.hook("q", "SessionStart", source="startup")
        self.run_with_change_during_send(lambda: self.hook("q", "SessionEnd"))
        self.assertEqual(self.live_core()["state"], "sleep")
        self.assertEqual(self.screen_core(), self.live_core())



class InterleavingTest(IsolatedCase):
    """F1, exhaustively: a hook event is injected at EVERY step of a sync (before
    and after each read of the session store, each read/write of the recorded
    scene and each device send), then every sync the hooks asked for is run.
    Whatever the interleaving, the recorded screen must end equal to the truth.
    Deterministic: one thread, the injection point is a counter."""

    SCENARIOS = {
        # name: (setup events, recorded screen built after them, trigger event, injected events)
        "prompt then quick stop": ([("a", "Stop", {})], [("a", "UserPromptSubmit", {})], [("a", "Stop", {})]),
        "permission then granted": ([("a", "UserPromptSubmit", {})],
                                    [("a", "Notification", {"notification_type": "permission_prompt"})],
                                    [("a", "PostToolUse", {})]),
        "start then end (claude -p)": ([], [("q", "SessionStart", {"source": "startup"})], [("q", "SessionEnd", {})]),
        "prompt then permission": ([("a", "Stop", {})], [("a", "UserPromptSubmit", {})],
                                   [("a", "Notification", {"notification_type": "permission_prompt"})]),
        "second session comes and goes": ([("a", "UserPromptSubmit", {})], [("b", "SessionStart", {})],
                                          [("b", "SessionEnd", {})]),
        "A-B-A-B": ([("a", "Stop", {})], [("a", "UserPromptSubmit", {})],
                    [("a", "Stop", {}), ("a", "UserPromptSubmit", {})]),
    }

    def setUp(self):
        super().setUp()
        os.environ["MINITOO_MAC"] = "AA-BB-CC-DD-EE-FF"
        os.environ["MINITOO_USAGE"] = "0"
        from unittest import mock
        p = mock.patch.object(state, "owner_pid_finder", lambda: 0)
        p.start()
        self.addCleanup(p.stop)

    def run_case(self, setup, trigger, injected, points):
        """`points[i]` = step at which injected[i] lands (steps are counted per run)."""
        from unittest import mock
        shutil.rmtree(self.cfgdir, ignore_errors=True)
        pending = []
        in_hook = []
        step = [0]
        queue = sorted(zip(points, range(len(injected))))

        def hook(sid, event, extra):
            in_hook.append(1)
            try:
                payload = dict({"session_id": sid, "hook_event_name": event, "cwd": "/w"}, **extra)
                sync.handle_hook_payload(payload, spawn=lambda: pending.append(1))
            finally:
                in_hook.pop()

        def tick():
            if in_hook:
                return
            step[0] += 1
            while queue and queue[0][0] == step[0]:
                _, i = queue.pop(0)
                hook(*injected[i])

        def wrap(fn):
            def inner(*a, **kw):
                tick()
                try:
                    return fn(*a, **kw)
                finally:
                    tick()
            return inner

        class Dev:
            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

            def show_frames(self, frames, frame_ms=500):
                tick()
                tick()
                return {"ok": True, "payload_bytes": 1, "elapsed_s": 0.0}

        def plain_sync():
            return sync.run_sync(debounce=0, renderer=lambda sc: (["f"], 500), device_factory=lambda cfg: Dev())

        for sid, event, extra in setup:
            hook(sid, event, extra)
        pending.clear()
        in_hook.append(1)          # the initial screen: no injection while building it
        plain_sync()
        in_hook.pop()
        for sid, event, extra in trigger:
            hook(sid, event, extra)
        self.assertTrue(pending, "the trigger must ask for a sync")
        pending.clear()            # ...and this is that sync:
        with mock.patch.object(state, "load_sessions", wrap(state.load_sessions)), \
                mock.patch.object(sync, "record_sent", wrap(sync.record_sent)), \
                mock.patch.object(sync, "read_sync_state", wrap(sync.read_sync_state)):
            plain_sync()
            # injections scheduled past the end of the sync land now, as ordinary hooks
            while queue:
                _, i = queue.pop(0)
                hook(*injected[i])
            # every sync the hooks asked for runs (detached processes in real life)
            runs = 0
            while pending:
                pending.pop()
                plain_sync()
                runs += 1
                self.assertLess(runs, 50)
        recorded = sync.core_of(sync.read_sync_state().get("scene"))
        live = state.current_core(config.load())
        return recorded, live, step[0]

    def test_every_injection_point(self):
        checked = 0
        for name, (setup, trigger, injected) in self.SCENARIOS.items():
            # learn how many steps one sync takes for this scenario
            _, _, total = self.run_case(setup, trigger, injected, [10 ** 6] * len(injected))
            if len(injected) == 1:
                combos = [[k] for k in range(1, total + 2)]
            else:
                combos = [[k1, k2] for k1 in range(1, total + 2) for k2 in range(k1, total + 2)]
            for points in combos:
                recorded, live, _ = self.run_case(setup, trigger, injected, points)
                with self.subTest(scenario=name, points=points):
                    self.assertEqual(recorded, live)
                checked += 1
        self.assertGreater(checked, 100)



@unittest.skipUnless(HAVE_PIL, "the device layer encodes frames with Pillow")
@POSIX_ONLY  # a shell-script helper and SIGALRM
class DeadlineKillsHelperTest(IsolatedCase):
    """F6: when the sync's SIGALRM deadline fires during a send, the native
    helper is killed (not orphaned) and the failure is recorded. Uses the real
    MiniToo + MacSwiftTransport with a fake helper script that just hangs."""

    def setUp(self):
        super().setUp()
        os.environ["MINITOO_MAC"] = "AA-BB-CC-DD-EE-FF"
        os.environ["MINITOO_USAGE"] = "0"
        self.pidfile = os.path.join(self.tmp, "helper.pid")
        self.helper = os.path.join(self.tmp, "fake_helper")
        with open(self.helper, "w") as fh:
            fh.write("#!/bin/sh\necho $$ > '%s'\nexec sleep 60\n" % self.pidfile)
        os.chmod(self.helper, 0o755)
        self.retries = []
        from unittest import mock
        for target, name, value in ((state, "owner_pid_finder", lambda: 0),
                                    (sync, "spawn_retrier", lambda: self.retries.append(1) or True)):
            p = mock.patch.object(target, name, value)
            p.start()
            self.addCleanup(p.stop)

    def factory(self, cfg):
        from minitoo_clawdmeter.device import MiniToo
        from minitoo_clawdmeter.transport import MacSwiftTransport
        return MiniToo(MacSwiftTransport(cfg["mac"], binary=self.helper))

    @staticmethod
    def renderer(scene):
        from PIL import Image
        return [Image.new("RGB", (160, 128))], 500

    def helper_pid(self):
        deadline = time.time() + 5
        while time.time() < deadline:
            try:
                with open(self.pidfile) as fh:
                    return int(fh.read().strip())
            except (OSError, ValueError):
                time.sleep(0.02)
        self.fail("fake helper never started")

    def test_deadline_kills_the_helper_and_records_the_failure(self):
        from unittest import mock
        state.apply_event({"session_id": "a", "hook_event_name": "UserPromptSubmit"})
        with mock.patch.object(sync, "WORK_DEADLINE_S", 1):
            t0 = time.time()
            r = sync.run_sync(debounce=0, renderer=self.renderer, device_factory=self.factory,
                              use_alarm=True, schedule_retry=True)
        self.assertLess(time.time() - t0, 10)
        self.assertEqual(r["action"], "failed")
        pid = self.helper_pid()
        self.assertFalse(state.pid_alive(pid), "the native helper was left running")
        st = sync.read_sync_state()
        self.assertEqual(st["failed_core"]["state"], "working")
        self.assertIn("timed out", st["error"])
        self.assertEqual(self.retries, [1])
        self.assertTrue(sync.lock_free(sync.DEVICE_LOCK))


# ---------------------------------------------------------------------------
# the real launcher, fed like Claude Code feeds it
# ---------------------------------------------------------------------------
class HookProcessTest(IsolatedCase):
    """Real `minitoo-clawdmeter hook` processes. No MAC is configured, so no
    sync is ever spawned and nothing can reach Bluetooth."""

    def run_hook(self, data: bytes, env=None, argv=None):
        argv = argv or [sys.executable, LAUNCHER, "hook"]
        t0 = time.perf_counter()
        out = subprocess.run(argv, input=data, capture_output=True, env=env or dict(os.environ),
                             cwd=self.tmp, timeout=30)
        return out, time.perf_counter() - t0

    def test_hostile_stdin_is_silent_fast_and_exits_0(self):
        cases = {
            "empty": b"",
            "garbage": b"hello {",
            "invalid utf-8": bytes(range(256)),
            "json null": b"null",
            "json list": b"[1, 2]",
            "no fields": b"{}",
            "unknown event": json.dumps({"session_id": "u", "hook_event_name": "Bogus"}).encode(),
            "event not a string": json.dumps({"session_id": "u", "hook_event_name": ["Stop"]}).encode(),
            "path traversal id": json.dumps({"session_id": "../../../escape", "hook_event_name": "Stop"}).encode(),
            "id with spaces": json.dumps({"session_id": "a b c", "hook_event_name": "Stop"}).encode(),
            "id '..'": json.dumps({"session_id": "..", "hook_event_name": "Stop"}).encode(),
            "very long id": json.dumps({"session_id": "x" * 100000, "hook_event_name": "Stop"}).encode(),
            "id is a dict": json.dumps({"session_id": {"a": 1}, "hook_event_name": "Stop"}).encode(),
            "fields of wrong types": json.dumps({"session_id": "m", "hook_event_name": "Notification",
                                                 "cwd": {"x": 1}, "message": ["a"],
                                                 "notification_type": 7}).encode(),
            "lone surrogate": b'{"session_id": "\\ud800", "hook_event_name": "Stop"}',
            "deep nesting": b"[" * 50000 + b"]" * 50000,
            "2 MB payload": json.dumps({"session_id": "big", "hook_event_name": "PostToolUse",
                                        "tool_response": "y" * 2_000_000}).encode(),
        }
        for label, data in cases.items():
            with self.subTest(label):
                out, elapsed = self.run_hook(data)
                self.assertEqual(out.returncode, 0)
                self.assertEqual(out.stdout, b"")
                self.assertEqual(out.stderr, b"")
                self.assertLess(elapsed, 2.0)
        # every session file stayed inside the sessions dir
        for dirpath, _, files in os.walk(self.tmp):
            for name in files:
                path = os.path.join(dirpath, name)
                self.assertTrue(path.startswith(self.cfgdir + os.sep), path)
        for name in os.listdir(config.sessions_dir()):
            self.assertLessEqual(len(name), 128 + len(".json"))

    def test_broken_config_dir_never_breaks_the_hook(self):
        payload = json.dumps({"session_id": "c1", "hook_event_name": "UserPromptSubmit"}).encode()
        # corrupt config, sync state and session files
        os.makedirs(config.sessions_dir())
        with open(config.config_path(), "w") as fh:
            fh.write("{not json")
        with open(config.data_path(sync.SYNC_STATE), "w") as fh:
            fh.write("[[[")
        with open(os.path.join(config.sessions_dir(), "zz.json"), "w") as fh:
            fh.write("garbage")
        out, _ = self.run_hook(payload)
        self.assertEqual((out.returncode, out.stdout, out.stderr), (0, b"", b""))
        # config dir is a regular file
        env = dict(os.environ, MINITOO_CONFIG_DIR=os.path.join(self.tmp, "a-file"))
        with open(env["MINITOO_CONFIG_DIR"], "w") as fh:
            fh.write("x")
        out, _ = self.run_hook(payload, env=env)
        self.assertEqual((out.returncode, out.stdout, out.stderr), (0, b"", b""))
        # config dir not writable
        ro = os.path.join(self.tmp, "ro")
        os.makedirs(ro)
        os.chmod(ro, 0o555)
        try:
            out, _ = self.run_hook(payload, env=dict(os.environ, MINITOO_CONFIG_DIR=ro))
        finally:
            os.chmod(ro, 0o755)
        self.assertEqual((out.returncode, out.stdout, out.stderr), (0, b"", b""))

    @POSIX_ONLY  # /bin/sh
    def test_generated_command_works_through_sh_with_minimal_path(self):
        """The exact string install-hooks writes, run as Claude Code does:
        `sh -c <command>`, minimal PATH, unrelated cwd, event on stdin. The
        repo path contains spaces."""
        command = hooks.hook_command()
        env = dict(os.environ, PATH="/usr/bin:/bin")
        payload = json.dumps({"session_id": "sh-1", "hook_event_name": "UserPromptSubmit", "cwd": "/w"}).encode()
        out, elapsed = self.run_hook(payload, env=env, argv=["/bin/sh", "-c", command])
        self.assertEqual((out.returncode, out.stdout, out.stderr), (0, b"", b""))
        self.assertLess(elapsed, 2.0)
        written = state.read_json(state.session_path("sh-1"))
        self.assertEqual(written["state"], "working")
        # and the installed entry is recognised as ours (uninstall can find it)
        self.assertTrue(hooks.is_ours({"type": "command", "command": command}))


# ---------------------------------------------------------------------------
# install-hooks on settings files Claude Code would not write itself
# ---------------------------------------------------------------------------
class InstallEdgeTest(IsolatedCase):
    def write(self, text):
        path = os.environ["MINITOO_CLAUDE_SETTINGS"]
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(text)
        return path

    def test_foreign_event_value_that_is_not_a_list_is_not_dropped(self):
        """BUG (hooks.update_hooks): a non-list value under an event is silently
        replaced by our group, losing it, while a non-object "hooks" is refused.
        Either refuse ("refusing to touch it") or keep the foreign value."""
        path = self.write(json.dumps({"hooks": {"Stop": {"foreign": True}}}))
        try:
            hooks.update_hooks(path=path, command="/usr/bin/python3 /x/minitoo-clawdmeter hook")
        except hooks.SettingsError:
            return  # refusing is acceptable
        with open(path) as fh:
            data = json.load(fh)
        self.assertIn({"foreign": True}, [data["hooks"]["Stop"]] + list(data["hooks"]["Stop"]))

    def test_roundtrip_restores_original_bytes_with_unicode_and_foreign_hooks(self):
        original = json.dumps({
            "model": "opus", "unicode": "café ☃",
            "hooks": {"Stop": [{"hooks": [{"type": "command", "command": "echo hi"}]}],
                      "PermissionRequest": [{"matcher": "*", "hooks": [{"type": "http", "url": "http://x"}]}]},
        }, indent=2, ensure_ascii=False) + "\n"
        path = self.write(original)
        hooks.update_hooks(path=path)
        hooks.update_hooks(path=path)                 # idempotent
        hooks.update_hooks(remove=True, path=path)
        with open(path, encoding="utf-8") as fh:
            self.assertEqual(fh.read(), original)


# ---------------------------------------------------------------------------
# what the screen shows
# ---------------------------------------------------------------------------
@unittest.skipUnless(HAVE_PIL, "rendering needs Pillow")
class RenderedCountsTest(unittest.TestCase):
    @staticmethod
    def rightmost_lit_column(img, y0, y1):
        img = img.convert("RGB")
        lit = [x for x in range(img.width) if any(sum(img.getpixel((x, y))) > 120 for y in range(y0, y1))]
        return max(lit) if lit else None

    def test_two_digit_session_counts_fit_on_screen(self):
        """BUG (render._draw_counts / _COUNTS_X=128): with 10+ sessions in a
        state the number is drawn up to x=159 and its last column is cut off."""
        from minitoo_clawdmeter import render
        for state_name, band in (("working", (8, 72)), ("waiting", (66, 128))):
            scene = {"state": state_name, "counts": {"working": 12, "waiting": 3, "idle": 10},
                     "attention": "Permission needed!" if state_name == "waiting" else None,
                     "usage": None, "animation": "off"}
            frames, _ = render.render_scene(scene)
            # the counts column starts at x=128; nothing may touch the last pixel column
            crop = frames[0].crop((128, 0, 160, 128))
            right = self.rightmost_lit_column(crop, *band)
            with self.subTest(state_name):
                self.assertIsNotNone(right)
                self.assertLess(128 + right, 159)

    def test_three_digit_counts_are_capped_at_99(self):
        from minitoo_clawdmeter import render
        base = {"state": "working", "attention": None, "usage": None, "animation": "off"}
        big, _ = render.render_scene(dict(base, counts={"working": 150, "waiting": 0, "idle": 1000}))
        cap, _ = render.render_scene(dict(base, counts={"working": 99, "waiting": 0, "idle": 99}))
        self.assertEqual(big[0].tobytes(), cap[0].tobytes())
        right = self.rightmost_lit_column(big[0].crop((128, 0, 160, 128)), 0, 128)
        self.assertLess(128 + right, 159)


if __name__ == "__main__":
    unittest.main()
