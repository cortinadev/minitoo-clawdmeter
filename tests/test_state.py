"""Session store, aggregation, scene signature and `sync` (fake device, no Bluetooth).

Runs with `python3 -m pytest tests/` or `python3 -m unittest discover tests`.
Everything lives in a temporary MINITOO_CONFIG_DIR.
"""

import json
import os
import shutil
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from minitoo_clawdmeter import config, state, sync  # noqa: E402
from minitoo_clawdmeter.transport import TransportError  # noqa: E402

POSIX_ONLY = unittest.skipIf(sys.platform == "win32", "POSIX only; Windows is simulated in test_windows.py")


class TempConfigCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="minitoo-test-")
        self._saved_env = {k: v for k, v in os.environ.items() if k.startswith("MINITOO_")}
        for key in self._saved_env:
            del os.environ[key]
        os.environ["MINITOO_CONFIG_DIR"] = os.path.join(self.tmp, "cfg")
        os.environ["MINITOO_CLAUDE_SETTINGS"] = os.path.join(self.tmp, "settings.json")
        # Deterministic and process-free: no `ps` lookups, no detached processes.
        self.spawned = []
        patches = [
            mock.patch.object(state, "owner_pid_finder", lambda: 0),
            mock.patch.object(sync, "spawn_sync", lambda: self.spawned.append("sync")),
            mock.patch.object(sync, "spawn_retrier", lambda: self.spawned.append("retrier") or True),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)

    def tearDown(self):
        for key in [k for k in os.environ if k.startswith("MINITOO_")]:
            del os.environ[key]
        os.environ.update(self._saved_env)
        shutil.rmtree(self.tmp, ignore_errors=True)

    def event(self, sid, name, now=None, **extra):
        payload = {"session_id": sid, "hook_event_name": name, "cwd": "/work/" + sid}
        payload.update(extra)
        return state.apply_event(payload, now=now)

    def session(self, sid):
        return state.read_json(state.session_path(sid))


class FakeDevice:
    """Records calls; optionally fails like the real transport does."""

    def __init__(self, calls, fail_frames=False, fail_brightness=False):
        self.calls = calls
        self.fail_frames = fail_frames
        self.fail_brightness = fail_brightness

    def __enter__(self):
        self.calls.append(("open",))
        return self

    def __exit__(self, *exc):
        self.calls.append(("close",))

    def show_frames(self, frames, frame_ms=500):
        if self.fail_frames:
            raise TransportError("open failed after 3 attempts")
        self.calls.append(("frames", len(frames), frame_ms))
        return {"ok": True, "payload_bytes": 1234, "packets": 3, "elapsed_s": 1.5, "rx": ["0102"]}

    def set_brightness(self, value):
        if self.fail_brightness:
            raise TransportError("brightness failed")
        self.calls.append(("brightness", value))

    def get_volume(self):
        return 7


class Harness:
    """Fake renderer + device factory for run_sync."""

    def __init__(self):
        self.calls = []
        self.scenes = []
        self.fail_frames = False
        self.fail_brightness = False

    def renderer(self, scene):
        self.scenes.append(json.loads(json.dumps(scene)))
        return ["frame-a", "frame-b"], 400

    def device_factory(self, cfg):
        return FakeDevice(self.calls, self.fail_frames, self.fail_brightness)

    def sync(self, **kw):
        kw.setdefault("debounce", 0)
        return sync.run_sync(renderer=self.renderer, device_factory=self.device_factory, **kw)

    def frames_sent(self):
        return [c for c in self.calls if c[0] == "frames"]


# ---------------------------------------------------------------------------
# events -> per-session state
# ---------------------------------------------------------------------------
class EventMappingTest(TempConfigCase):
    def test_event_mapping(self):
        self.event("a", "SessionStart", source="startup")
        self.assertEqual(self.session("a")["state"], "idle")
        self.event("a", "UserPromptSubmit")
        self.assertEqual(self.session("a")["state"], "working")
        self.event("a", "Notification", notification_type="permission_prompt",
                   message="Claude needs your permission to use Bash")
        self.assertEqual(self.session("a")["state"], "waiting")
        self.assertEqual(self.session("a")["attention"], "Permission needed!")
        self.event("a", "PostToolUse", tool_name="Bash")
        self.assertEqual(self.session("a")["state"], "working")
        self.assertIsNone(self.session("a")["attention"])
        self.event("a", "PreToolUse", tool_name="Read")
        self.assertEqual(self.session("a")["state"], "working")
        self.event("a", "Stop")
        self.assertEqual(self.session("a")["state"], "idle")
        self.assertEqual(self.session("a")["cwd"], "/work/a")
        self.assertTrue(self.event("a", "SessionEnd", reason="exit"))
        self.assertIsNone(self.session("a"))
        self.assertFalse(self.event("a", "SessionEnd"))  # already gone: no error

    def test_subagent_stop_does_not_change_state(self):
        self.event("a", "UserPromptSubmit")
        before = self.session("a")
        self.assertFalse(self.event("a", "SubagentStop"))
        self.assertEqual(self.session("a"), before)

    def test_unknown_event_is_ignored(self):
        self.assertFalse(self.event("a", "PreCompact"))
        self.assertIsNone(self.session("a"))

    def test_attention_messages(self):
        cases = [
            ({"notification_type": "permission_prompt"}, "Permission needed!"),
            ({"notification_type": "elicitation_dialog"}, "Question for you"),
            ({"notification_type": "mcp_something_new"}, state.DEFAULT_ATTENTION),
            ({"message": "Claude needs your permission to use Write"}, "Permission needed!"),
            ({"message": "Something else happened"}, state.DEFAULT_ATTENTION),
            ({}, state.DEFAULT_ATTENTION),
        ]
        for payload, expected in cases:
            self.assertEqual(state.attention_message(payload), expected, payload)
        for msg in [m for _, m in cases]:
            self.assertLessEqual(len(msg), 20)

    def test_idle_prompt_never_asks_for_attention(self):
        now = 1000000.0
        # idle stays idle, only the timestamp moves
        self.event("a", "Stop", now=now)
        self.event("a", "Notification", now=now + 61, notification_type="idle_prompt",
                   message="Claude is waiting for your input")
        sess = self.session("a")
        self.assertEqual((sess["state"], sess["attention"]), ("idle", None))
        self.assertEqual(sess["ts"], now + 61)
        # working (Esc interrupt: no Stop) -> idle
        self.event("b", "UserPromptSubmit", now=now)
        self.assertTrue(self.event("b", "Notification", now=now + 5, notification_type="idle_prompt"))
        self.assertEqual(self.session("b")["state"], "idle")
        # untyped notification recognised by its text
        self.event("c", "PostToolUse", now=now)
        self.event("c", "Notification", now=now + 5, message="Claude is waiting for your input")
        self.assertEqual(self.session("c")["state"], "idle")
        # a pending permission request is not cleared by it
        self.event("d", "Notification", now=now, notification_type="permission_prompt")
        self.event("d", "Notification", now=now + 61, notification_type="idle_prompt")
        sess = self.session("d")
        self.assertEqual((sess["state"], sess["attention"]), ("waiting", "Permission needed!"))
        # unknown session: created as idle
        self.event("e", "Notification", now=now, notification_type="idle_prompt")
        self.assertEqual(self.session("e")["state"], "idle")
        live, _ = state.load_sessions(config.load(), now=now + 70)
        self.assertEqual(state.aggregate(live)["state"], "waiting")  # only because of "d"

    def test_other_notifications_still_wait(self):
        for kind in ("permission_prompt", "elicitation_dialog", "mcp_elicitation", None):
            self.event("x", "Stop")
            extra = {"notification_type": kind} if kind else {"message": "Something needs you"}
            self.event("x", "Notification", **extra)
            self.assertEqual(self.session("x")["state"], "waiting", kind)

    def test_auth_success_notification_is_informational(self):
        self.event("a", "Stop")
        self.assertFalse(self.event("a", "Notification", notification_type="auth_success"))
        self.assertEqual(self.session("a")["state"], "idle")

    def test_compact_session_start_keeps_state(self):
        self.event("a", "UserPromptSubmit")
        self.event("a", "SessionStart", source="compact")
        self.assertEqual(self.session("a")["state"], "working")
        self.event("b", "SessionStart", source="compact")  # unknown session: create it
        self.assertEqual(self.session("b")["state"], "idle")

    def test_repeated_post_tool_use_is_cheap_noop(self):
        now = 1000000.0
        self.assertTrue(self.event("a", "UserPromptSubmit", now=now))
        self.assertFalse(self.event("a", "PostToolUse", now=now + 5))
        self.assertEqual(self.session("a")["ts"], now)
        # ...but the timestamp is refreshed now and then for stale detection
        self.assertTrue(self.event("a", "PostToolUse", now=now + state.TOUCH_INTERVAL + 1))
        self.assertEqual(self.session("a")["ts"], now + state.TOUCH_INTERVAL + 1)

    def test_session_id_cannot_escape_sessions_dir(self):
        self.event("../../evil/../x", "UserPromptSubmit")
        self.event("..", "UserPromptSubmit")
        names = os.listdir(config.sessions_dir())
        self.assertEqual(len(names), 2)
        for name in names:
            self.assertNotIn("/", name)
            self.assertFalse(name.startswith("."))
        self.assertFalse(os.path.exists(os.path.join(self.tmp, "evil")))

    def test_atomic_writes_leave_no_temp_files(self):
        for i in range(20):
            self.event("a", "Notification" if i % 2 else "PostToolUse", notification_type="permission_prompt")
        self.assertEqual(os.listdir(config.sessions_dir()), ["a.json"])


# ---------------------------------------------------------------------------
# aggregation
# ---------------------------------------------------------------------------
class AggregateTest(TempConfigCase):
    def agg(self):
        live, _ = state.load_sessions(config.load())
        return state.aggregate(live)

    def test_no_sessions_is_sleep(self):
        agg = self.agg()
        self.assertEqual(agg["state"], "sleep")
        self.assertEqual(agg["counts"], {"working": 0, "waiting": 0, "idle": 0})
        self.assertIsNone(agg["attention"])

    def test_priority_waiting_working_idle(self):
        self.event("a", "Stop")
        self.assertEqual(self.agg()["state"], "idle")
        self.event("b", "UserPromptSubmit")
        self.assertEqual(self.agg()["state"], "working")
        self.event("c", "Notification", notification_type="elicitation_dialog")
        agg = self.agg()
        self.assertEqual(agg["state"], "waiting")
        self.assertEqual(agg["counts"], {"working": 1, "waiting": 1, "idle": 1})
        self.assertEqual(agg["attention"], "Question for you")
        self.event("c", "SessionEnd")
        self.assertEqual(self.agg()["state"], "working")

    def test_attention_comes_from_newest_waiting_session(self):
        now = time.time()
        self.event("a", "Notification", now=now - 10, notification_type="elicitation_dialog")
        self.event("b", "Notification", now=now - 5, notification_type="permission_prompt")
        self.assertEqual(self.agg()["attention"], "Permission needed!")

    def test_stale_sessions_are_removed(self):
        now = time.time()
        self.event("old", "UserPromptSubmit", now=now - 13 * 3600)
        self.event("new", "Stop", now=now - 60)
        live, stale = state.load_sessions(config.load(), now=now)
        self.assertEqual([s["session_id"] for s in live], ["new"])
        self.assertEqual([s["session_id"] for s in stale], ["old"])
        self.assertFalse(os.path.exists(state.session_path("old")))
        self.assertEqual(self.agg()["state"], "idle")

    def test_stale_hours_is_configurable(self):
        now = time.time()
        self.event("a", "UserPromptSubmit", now=now - 2 * 3600)
        os.environ["MINITOO_STALE_HOURS"] = "1"
        live, stale = state.load_sessions(config.load(), now=now, cleanup=False)
        self.assertEqual((len(live), len(stale)), (0, 1))
        self.assertTrue(os.path.exists(state.session_path("a")))  # cleanup=False keeps it
        os.environ["MINITOO_STALE_HOURS"] = "3"
        live, stale = state.load_sessions(config.load(), now=now)
        self.assertEqual((len(live), len(stale)), (1, 0))

    def test_corrupt_files_are_ignored(self):
        os.makedirs(config.sessions_dir(), exist_ok=True)
        with open(os.path.join(config.sessions_dir(), "broken.json"), "w") as fh:
            fh.write("{not json")
        with open(os.path.join(config.sessions_dir(), "weird.json"), "w") as fh:
            json.dump({"state": "dancing", "ts": time.time()}, fh)
        self.event("a", "UserPromptSubmit")
        agg = self.agg()
        self.assertEqual(agg["state"], "working")
        self.assertEqual(sum(agg["counts"].values()), 1)


# ---------------------------------------------------------------------------
# scene + signature
# ---------------------------------------------------------------------------
def _meters(*items):
    return [{"label": label, "pct": pct, "reset_min": reset} for label, pct, reset in items]


class SceneTest(TempConfigCase):
    def test_quantize_usage(self):
        q = sync.quantize_usage(_meters(("5H", 41.6, 131), ("7D", 0.4, 3000), ("FABLE", 51.3, 3081)))
        # 7D is not painted (5H and FABLE are fuller): its countdown is dropped
        self.assertEqual(q, _meters(("5H", 42, 135), ("7D", 0, None), ("FABLE", 51, 3240)))

        def reset(minutes):
            return sync.quantize_usage(_meters(("7D", 1, minutes)))[0]["reset_min"]

        # 5 min below 1 h, 15 min below 5 h, hours below a day, 6 h above; always up
        for minutes, expected in ((0, 0), (41, 45), (45, 45), (59, 60), (60, 60), (61, 75), (299, 300),
                                  (300, 300), (301, 360), (1439, 1440), (1441, 1800), (3000, 3240),
                                  (-5, 0), (None, None)):
            self.assertEqual(reset(minutes), expected, minutes)
        self.assertEqual(sync.quantize_usage(_meters(("FABLE", 130, None)))[0]["pct"], 100)
        self.assertEqual(sync.quantize_usage(_meters(("FABLE", -4, None)))[0]["pct"], 0)
        # meters without a label or percentage are dropped; nothing left -> None
        self.assertEqual(sync.quantize_usage(_meters(("", 5, 10), ("7D", None, 10), ("FABLE", 5, None))),
                         _meters(("FABLE", 5, None)))
        for empty in (None, [], {}, _meters(("7D", None, 30)), ["junk"]):
            self.assertIsNone(sync.quantize_usage(empty), empty)

    def test_resets_that_coincide_round_alike(self):
        """The two painted meters, if <= SAME_RESET_MIN apart, are rounded
        from the latest and marked shared_reset, so a rounding step can never
        split them (render shows them once)."""
        def resets(*minutes):
            usage = [{"label": "M%d" % i, "pct": 1, "reset_min": m} for i, m in enumerate(minutes)]
            return [m["reset_min"] for m in sync.quantize_usage(usage)]

        def shared(*minutes):
            usage = [{"label": "M%d" % i, "pct": 1, "reset_min": m} for i, m in enumerate(minutes)]
            return [m.get("shared_reset", False) for m in sync.quantize_usage(usage)]

        self.assertEqual(resets(3239, 3241), [3600, 3600])    # would be 3240 / 3600 one by one
        self.assertEqual(shared(3239, 3241), [True, True])
        self.assertEqual(resets(30, 34), [35, 35])
        self.assertEqual(resets(30, 36), [30, 40])            # 6 min apart: their own
        self.assertEqual(shared(30, 36), [False, False])
        self.assertEqual(resets(29, 35), [30, 35])            # 6 min apart, 5 once rounded: still their own
        self.assertEqual(shared(29, 35), [False, False])
        # all tied at 1%: M0 and M1 are painted (order given); M2 is not, so no countdown
        self.assertEqual(resets(130, 3081, 3083), [135, 3240, None])
        self.assertEqual(resets(None, 3081), [None, 3240])

    def test_signature_ignores_invisible_changes(self):
        cfg = config.load()
        self.event("a", "UserPromptSubmit")
        s1 = sync.build_scene(cfg, _meters(("7D", 43.8, 3081), ("FABLE", 51.3, 3081)))
        # same percentages once rounded; the resets still reset together and
        # fall in the same 6 h step (resets an hour apart would each show
        # their own countdown: a visible change)
        s2 = sync.build_scene(cfg, _meters(("7D", 44.4, 3060), ("FABLE", 50.6, 3056)))
        self.assertEqual(sync.signature(s1), sync.signature(s2))
        # a visible change of the per-model meter alone is a new signature...
        s3 = sync.build_scene(cfg, _meters(("7D", 43.8, 3081), ("FABLE", 52.6, 3081)))
        self.assertNotEqual(sync.signature(s1), sync.signature(s3))
        # ...and so is a new meter, or one going away
        s4 = sync.build_scene(cfg, _meters(("5H", 3, 200), ("7D", 43.8, 3081), ("FABLE", 51.3, 3081)))
        s5 = sync.build_scene(cfg, _meters(("7D", 43.8, 3081)))
        self.assertEqual(len({sync.signature(s) for s in (s1, s4, s5)}), 3)

    def test_scene_shape_matches_render_contract(self):
        os.environ["MINITOO_ANIMATION"] = "attention"
        self.event("a", "Notification", notification_type="permission_prompt")
        scene = sync.build_scene(config.load(), _meters(("7D", 10, 30), ("FABLE", 20, None)))
        self.assertEqual(set(scene), {"state", "counts", "attention", "usage", "animation"})
        self.assertEqual(scene["state"], "waiting")
        self.assertEqual(scene["animation"], "attention")
        self.assertEqual([set(m) for m in scene["usage"]], [{"label", "pct", "reset_min"}] * 2)
        # animation is part of the signature
        os.environ["MINITOO_ANIMATION"] = "off"
        scene2 = sync.build_scene(config.load(), _meters(("7D", 10, 30), ("FABLE", 20, None)))
        self.assertNotEqual(sync.signature(scene), sync.signature(scene2))


# ---------------------------------------------------------------------------
# sync
# ---------------------------------------------------------------------------
class SyncTest(TempConfigCase):
    def setUp(self):
        super().setUp()
        os.environ["MINITOO_MAC"] = "00-00-00-00-00-00"
        os.environ["MINITOO_USAGE"] = "0"
        self.h = Harness()

    def test_sends_once_then_unchanged(self):
        self.event("a", "UserPromptSubmit")
        r = self.h.sync()
        self.assertEqual(r["action"], "sent")
        self.assertEqual(self.h.frames_sent(), [("frames", 2, 400)])
        self.assertEqual(self.h.scenes[0]["state"], "working")
        st = sync.read_sync_state()
        self.assertEqual(st["signature"], sync.signature(r["scene"]))
        self.assertEqual(st["stats"]["payload_bytes"], 1234)
        self.assertNotIn("rx", st["stats"])
        # nothing changed -> nothing sent
        self.assertEqual(self.h.sync()["action"], "unchanged")
        self.assertEqual(len(self.h.frames_sent()), 1)
        # a visible change -> sent again
        self.event("a", "Stop")
        self.assertEqual(self.h.sync()["action"], "sent")
        self.assertEqual(self.h.scenes[-1]["state"], "idle")

    def test_failure_keeps_old_signature_and_next_sync_retries(self):
        self.event("a", "UserPromptSubmit")
        self.h.sync()
        sent_sig = sync.read_sync_state()["signature"]
        self.event("a", "Notification", notification_type="permission_prompt")
        self.h.fail_frames = True
        r = self.h.sync()
        self.assertEqual(r["action"], "failed")
        self.assertIn("open failed", r["error"])
        st = sync.read_sync_state()
        self.assertEqual(st["signature"], sent_sig)
        self.assertEqual(st["failed_core"]["state"], "waiting")
        self.assertIn(("close",), self.h.calls)  # device context closed after the failure
        with open(config.data_path(sync.LOG_NAME)) as fh:
            self.assertIn("send failed", fh.read())
        self.h.fail_frames = False
        r = self.h.sync()
        self.assertEqual(r["action"], "sent")
        st = sync.read_sync_state()
        self.assertEqual(st["scene"]["state"], "waiting")
        self.assertNotIn("failed_core", st)

    def test_render_failure_is_contained(self):
        self.event("a", "UserPromptSubmit")

        def broken(scene):
            raise RuntimeError("render exploded")

        r = sync.run_sync(debounce=0, renderer=broken, device_factory=self.h.device_factory)
        self.assertEqual(r["action"], "failed")
        self.assertNotIn("signature", sync.read_sync_state())

    def test_brightness_only_when_it_changes(self):
        os.environ["MINITOO_BRIGHTNESS"] = "40"
        self.event("a", "UserPromptSubmit")
        self.h.sync()
        self.assertEqual([c for c in self.h.calls if c[0] == "brightness"], [("brightness", 40)])
        self.event("a", "Stop")
        self.h.sync()
        self.assertEqual(len([c for c in self.h.calls if c[0] == "brightness"]), 1)
        # brightness-only change: no frames resent
        os.environ["MINITOO_BRIGHTNESS"] = "70"
        frames_before = len(self.h.frames_sent())
        r = self.h.sync()
        self.assertEqual(r["action"], "brightness")
        self.assertEqual(len(self.h.frames_sent()), frames_before)
        self.assertEqual(sync.read_sync_state()["brightness"], 70)
        self.assertEqual(self.h.sync()["action"], "unchanged")

    def test_brightness_failure_does_not_block_frames(self):
        os.environ["MINITOO_BRIGHTNESS"] = "40"
        self.event("a", "UserPromptSubmit")
        self.h.fail_brightness = True
        self.assertEqual(self.h.sync()["action"], "sent")
        self.assertNotIn("brightness", sync.read_sync_state())  # will be retried
        self.h.fail_brightness = False
        self.assertEqual(self.h.sync()["action"], "brightness")

    def test_force_resends(self):
        self.event("a", "UserPromptSubmit")
        self.h.sync()
        self.assertEqual(self.h.sync(force=True)["action"], "sent")
        self.assertEqual(len(self.h.frames_sent()), 2)

    def test_no_mac_fails_cleanly(self):
        del os.environ["MINITOO_MAC"]
        self.event("a", "UserPromptSubmit")
        r = self.h.sync()
        self.assertEqual(r["action"], "failed")
        self.assertIn("configure --mac", r["error"])
        self.assertEqual(self.h.calls, [])

    def test_usage_goes_into_scene(self):
        os.environ["MINITOO_USAGE"] = "1"
        calls = []

        def fetch():
            calls.append(1)
            reset = time.time() + 3 * 3600 + 100
            return [{"label": "7D", "pct": 42.2, "reset_at": reset},
                    {"label": "FABLE", "pct": 51.3, "reset_at": reset}], "test"

        self.event("a", "Stop")
        r = sync.run_sync(debounce=0, renderer=self.h.renderer, device_factory=self.h.device_factory,
                          usage_fetch=fetch)
        self.assertEqual(r["action"], "sent")
        self.assertEqual(r["scene"]["usage"], [{"label": "7D", "pct": 42, "reset_min": 195, "shared_reset": True},
                                               {"label": "FABLE", "pct": 51, "reset_min": 195, "shared_reset": True}])
        sync.run_sync(debounce=0, renderer=self.h.renderer, device_factory=self.h.device_factory,
                      usage_fetch=fetch)
        self.assertEqual(len(calls), 1)  # cached within usage_ttl

    def test_queued_sync_exits_without_doing_anything(self):
        held = sync.try_lock(sync.QUEUE_LOCK)
        try:
            self.event("a", "UserPromptSubmit")
            self.assertEqual(self.h.sync()["action"], "queued-elsewhere")
            self.assertEqual(self.h.calls, [])
            self.assertFalse(sync.queue_probe_free())
        finally:
            sync.release(held)
        self.assertTrue(sync.queue_probe_free())
        self.assertEqual(self.h.sync()["action"], "sent")

    def test_device_lock_blocks_until_released(self):
        self.event("a", "UserPromptSubmit")
        held = sync.try_lock(sync.DEVICE_LOCK)
        results = []
        worker = threading.Thread(target=lambda: results.append(self.h.sync()))
        worker.start()
        time.sleep(0.3)
        self.assertTrue(worker.is_alive(), "sync must block while another client holds the device")
        self.assertEqual(self.h.calls, [])
        # while it waits, a second sync can queue behind it? no: it holds the queue slot
        self.assertFalse(sync.queue_probe_free())
        sync.release(held)
        worker.join(5)
        self.assertFalse(worker.is_alive())
        self.assertEqual(results[0]["action"], "sent")

    def test_queued_sync_sees_events_written_while_waiting(self):
        """The last state is never lost: the waiting sync reads the store after the lock."""
        self.event("a", "UserPromptSubmit")
        held = sync.try_lock(sync.DEVICE_LOCK)
        results = []
        worker = threading.Thread(target=lambda: results.append(self.h.sync()))
        worker.start()
        time.sleep(0.2)
        self.event("a", "Notification", notification_type="permission_prompt")  # arrives meanwhile
        sync.release(held)
        worker.join(5)
        self.assertEqual(results[0]["scene"]["state"], "waiting")


# ---------------------------------------------------------------------------
# hook decision
# ---------------------------------------------------------------------------
class NeedsSyncTest(TempConfigCase):
    def setUp(self):
        super().setUp()
        os.environ["MINITOO_MAC"] = "00-00-00-00-00-00"
        os.environ["MINITOO_USAGE"] = "0"

    def test_no_device_no_sync(self):
        del os.environ["MINITOO_MAC"]
        self.event("a", "UserPromptSubmit")
        self.assertIsNone(sync.needs_sync(config.load()))

    def test_state_change_vs_sent(self):
        cfg = config.load()
        self.event("a", "UserPromptSubmit")
        self.assertEqual(sync.needs_sync(cfg), "state")
        sync.record_sent(sync.build_scene(cfg, None))
        self.assertIsNone(sync.needs_sync(cfg))
        self.event("a", "PostToolUse")
        self.assertIsNone(sync.needs_sync(cfg))
        self.event("a", "Stop")
        self.assertEqual(sync.needs_sync(cfg), "state")

    def test_failed_scene_backoff(self):
        cfg = config.load()
        self.event("a", "UserPromptSubmit")
        now = time.time()
        sync.record_failure(sync.build_scene(cfg, None), "boom")
        self.assertIsNone(sync.needs_sync(cfg, now=now + 1))
        self.assertEqual(sync.needs_sync(cfg, now=now + sync.RETRY_BACKOFF_S + 1), "state")
        # a different scene is not held back by the backoff
        self.event("a", "Stop")
        self.assertEqual(sync.needs_sync(cfg, now=now + 1), "state")

    def test_usage_refresh_due(self):
        os.environ["MINITOO_USAGE"] = "1"
        cfg = config.load()
        sync.record_sent(sync.build_scene(cfg, None))
        self.assertEqual(sync.needs_sync(cfg), "usage")  # no cache yet
        os.makedirs(config.config_dir(), exist_ok=True)
        with open(config.data_path(config.USAGE_CACHE), "w") as fh:
            fh.write("{}")
        self.assertIsNone(sync.needs_sync(cfg))
        self.assertEqual(sync.needs_sync(cfg, now=time.time() + cfg["usage_ttl"] + 1), "usage")


class ConfigTest(TempConfigCase):
    def test_defaults(self):
        cfg = config.load()
        self.assertEqual(cfg["animation"], "all")
        self.assertIs(cfg["usage"], True)
        self.assertEqual(cfg["usage_ttl"], 300)
        self.assertEqual(cfg["stale_hours"], 12)
        self.assertIsNone(cfg["brightness"])

    def test_precedence_flag_env_file(self):
        config.save(animation="off", brightness=10, usage=True, mac="AA-AA-AA-AA-AA-AA")
        self.assertEqual(config.load()["animation"], "off")
        os.environ["MINITOO_ANIMATION"] = "attention"
        os.environ["MINITOO_USAGE"] = "false"
        cfg = config.load()
        self.assertEqual(cfg["animation"], "attention")
        self.assertIs(cfg["usage"], False)
        self.assertEqual(cfg["brightness"], 10)
        cfg = config.load({"animation": "all", "brightness": None, "usage": True})
        self.assertEqual(cfg["animation"], "all")
        self.assertEqual(cfg["brightness"], 10)  # None flag = not given
        self.assertIs(cfg["usage"], True)

    def test_invalid_values_fall_back(self):
        os.environ["MINITOO_ANIMATION"] = "disco"
        os.environ["MINITOO_BRIGHTNESS"] = "250"
        os.environ["MINITOO_STALE_HOURS"] = "-3"
        os.environ["MINITOO_USAGE_TTL"] = "abc"
        cfg = config.load()
        self.assertEqual(cfg["animation"], "all")
        self.assertEqual(cfg["brightness"], 100)
        self.assertEqual(cfg["stale_hours"], 12)
        self.assertEqual(cfg["usage_ttl"], 300)

    def test_usage_ttl_has_a_floor(self):
        for raw, expected in (("0", 60), ("1", 60), ("59.5", 60), ("60", 60), ("61", 61)):
            os.environ["MINITOO_USAGE_TTL"] = raw
            self.assertEqual(config.load()["usage_ttl"], expected, raw)
        self.assertEqual(config.load({"usage_ttl": 0})["usage_ttl"], 60)
        config.save(usage_ttl=0)
        del os.environ["MINITOO_USAGE_TTL"]
        self.assertEqual(config.load()["usage_ttl"], 60)

    def test_usage_ttl_zero_does_not_sync_on_every_event(self):
        """F3: even if the floor were bypassed, the hook waits >= 60 s between usage refreshes."""
        cfg = dict(config.load(), mac="AA-BB-CC-DD-EE-FF", usage=True, usage_ttl=0)
        sync.record_sent(sync.build_scene(cfg, None))
        os.makedirs(config.config_dir(), exist_ok=True)
        with open(config.data_path(config.USAGE_CACHE), "w") as fh:
            fh.write("{}")
        now = time.time()
        self.assertIsNone(sync.needs_sync(cfg, now=now + 1))
        self.assertIsNone(sync.needs_sync(cfg, now=now + 59))
        self.assertEqual(sync.needs_sync(cfg, now=now + 61), "usage")

    def test_save_is_atomic_json(self):
        config.save(usage_ttl=120, stale_hours=6)
        with open(config.config_path()) as fh:
            data = json.load(fh)
        self.assertEqual(data["usage_ttl"], 120)
        self.assertEqual(data["stale_hours"], 6)
        self.assertEqual([n for n in os.listdir(config.config_dir()) if n.endswith(".tmp")], [])


# ---------------------------------------------------------------------------
# events Claude Code may send that we do not install, ids, tombstones
# ---------------------------------------------------------------------------
class ExtraEventsTest(TempConfigCase):
    def test_uninstalled_events_are_mapped_sensibly(self):
        self.event("a", "UserPromptSubmit")
        self.event("a", "PostToolUseFailure", tool_name="Bash")
        self.assertEqual(self.session("a")["state"], "working")
        self.event("a", "PermissionRequest", tool_name="Bash")
        sess = self.session("a")
        self.assertEqual((sess["state"], sess["attention"]), ("waiting", "Permission needed!"))
        self.event("a", "PostToolUse")
        self.event("a", "Elicitation", mcp_server_name="x")
        sess = self.session("a")
        self.assertEqual((sess["state"], sess["attention"]), ("waiting", "Question for you"))
        self.event("a", "StopFailure", error="rate_limit")
        sess = self.session("a")
        self.assertEqual((sess["state"], sess["attention"]), ("idle", None))

    def test_event_without_session_id_is_ignored(self):
        for sid in (None, "", "   "):
            payload = {"hook_event_name": "UserPromptSubmit"}
            if sid is not None:
                payload["session_id"] = sid
            self.assertFalse(state.apply_event(payload))
        self.assertFalse(os.path.exists(config.sessions_dir()) and os.listdir(config.sessions_dir()))
        self.assertEqual(state.current_core(config.load())["state"], "sleep")

    def test_sanitised_ids_never_collide(self):
        ids = ["a/b", "a_b", "a b", "a:b", "a\\b", ".hidden", "..", "x" * 300, "x" * 301, "été", "\ud800"]
        names = {state.safe_session_id(i) for i in ids}
        self.assertEqual(len(names), len(ids))
        self.assertEqual(state.safe_session_id("3f2c9a8e-1b7d-4e5f-9a0b-123456789abc"),
                         "3f2c9a8e-1b7d-4e5f-9a0b-123456789abc")  # Claude's UUIDs stay readable
        for name in names:
            self.assertLessEqual(len(name), 128)
            self.assertFalse(name.startswith("."))
            self.assertTrue(all(c in state._SAFE_CHARS for c in name), name)  # noqa: SLF001
        self.event("a/b", "UserPromptSubmit")
        self.event("a_b", "Stop")
        self.assertEqual(state.aggregate(state.load_sessions(config.load())[0])["counts"],
                         {"working": 1, "waiting": 0, "idle": 1})

    def test_late_events_do_not_resurrect_an_ended_session(self):
        now = 1_000_000.0
        self.event("a", "UserPromptSubmit", now=now)
        self.event("a", "SessionEnd", now=now + 1)
        for late in ("Stop", "PostToolUse", "Notification", "UserPromptSubmit"):
            self.assertFalse(self.event("a", late, now=now + 2), late)
        self.assertIsNone(self.session("a"))
        # ...but after the short window, or with a new SessionStart (resume), it is back
        self.assertTrue(self.event("a", "Stop", now=now + 1 + state.TOMBSTONE_S + 1))
        self.event("b", "SessionEnd", now=now)
        self.assertTrue(self.event("b", "SessionStart", now=now + 2, source="resume"))
        self.assertTrue(self.event("b", "UserPromptSubmit", now=now + 3))
        self.assertEqual(self.session("b")["state"], "working")

    def test_old_tombstones_are_cleaned(self):
        self.event("a", "SessionEnd")
        tomb = state.tombstone_path("a")
        self.assertTrue(os.path.exists(tomb))
        state.load_sessions(config.load(), now=time.time() + state.TOMBSTONE_S + 5)
        self.assertFalse(os.path.exists(tomb))


# ---------------------------------------------------------------------------
# owning Claude Code process
# ---------------------------------------------------------------------------
class OwnerPidTest(TempConfigCase):
    TABLE = {
        500: (400, "python3.14"),            # (the hook itself, never looked up)
        400: (300, "sh"),                    # Claude Code's `sh -c`
        300: (200, "claude"),                # Claude Code (native binary)
        200: (1, "Code Helper (Plugin)"),
        410: (310, "bash"), 310: (210, "node"),          # npm install: node runs Claude
        420: (320, "zsh"), 320: (220, "login"),          # run by hand from a terminal
        430: (330, "-zsh"), 330: (230, "sh"), 230: (130, "claude"),  # nested shells
        440: (340, "Python"),                            # some other parent
    }

    def lookup(self, pid):
        return self.TABLE.get(pid)

    def test_walks_past_shells_to_claude(self):
        self.assertEqual(state.find_owner_pid(start=400, lookup=self.lookup), 300)
        self.assertEqual(state.find_owner_pid(start=300, lookup=self.lookup), 300)  # sh exec'ed us
        self.assertEqual(state.find_owner_pid(start=410, lookup=self.lookup), 310)
        self.assertEqual(state.find_owner_pid(start=430, lookup=self.lookup), 230)

    def test_unknown_ancestry_records_nothing(self):
        self.assertEqual(state.find_owner_pid(start=420, lookup=self.lookup), 0)  # terminal
        self.assertEqual(state.find_owner_pid(start=440, lookup=self.lookup), 0)
        self.assertEqual(state.find_owner_pid(start=999, lookup=self.lookup), 0)  # vanished
        self.assertEqual(state.find_owner_pid(start=1, lookup=self.lookup), 0)

    def test_real_lookup_of_this_process_tree(self):
        """Smoke test against the real `ps`: returns 0 or a live process."""
        pid = state.find_owner_pid()
        self.assertIsInstance(pid, int)
        if pid:
            self.assertTrue(state.pid_alive(pid))

    @POSIX_ONLY  # pid 1 (launchd/init) and EPERM
    def test_pid_alive(self):
        self.assertTrue(state.pid_alive(os.getpid()))
        self.assertTrue(state.pid_alive(1))  # exists, not ours (EPERM)
        import subprocess
        child = subprocess.Popen([sys.executable, "-c", "pass"])
        child.wait()
        self.assertFalse(state.pid_alive(child.pid))

    def _dead_pid(self):
        import subprocess
        child = subprocess.Popen([sys.executable, "-c", "pass"])
        child.wait()
        return child.pid

    def test_dead_owner_drops_the_session_after_a_grace_period(self):
        dead = self._dead_pid()
        now = time.time()
        with mock.patch.object(state, "owner_pid_finder", lambda: dead):
            self.event("crashed", "UserPromptSubmit", now=now - 10)
        with mock.patch.object(state, "owner_pid_finder", lambda: os.getpid()):
            self.event("alive", "Stop", now=now - 3600)
        self.event("unknown", "Stop", now=now - 3600)          # pid 0: stale_hours only
        self.assertEqual(self.session("crashed")["pid"], dead)
        # within the grace period the session counts (its events may still be arriving)
        live, _ = state.load_sessions(config.load(), now=now)
        self.assertEqual(sorted(s["session_id"] for s in live), ["alive", "crashed", "unknown"])
        live, stale = state.load_sessions(config.load(), now=now + state.PID_GRACE_S)
        self.assertEqual(sorted(s["session_id"] for s in live), ["alive", "unknown"])
        self.assertEqual([(s["session_id"], s.get("dead")) for s in stale], [("crashed", True)])
        self.assertIsNone(self.session("crashed"))

    def test_pid_is_looked_up_once_and_again_on_session_start(self):
        calls = []

        def finder():
            calls.append(1)
            return 4242
        with mock.patch.object(state, "owner_pid_finder", finder):
            self.event("a", "SessionStart", source="startup")
            self.event("a", "UserPromptSubmit")
            self.event("a", "PostToolUse", now=time.time() + 120)
            self.assertEqual(len(calls), 1)
            self.event("a", "SessionStart", source="resume")
            self.assertEqual(len(calls), 2)
        self.assertEqual(self.session("a")["pid"], 4242)


# ---------------------------------------------------------------------------
# F1: re-read after every send, hand over when it never settles
# ---------------------------------------------------------------------------
class SyncRoundsTest(TempConfigCase):
    def setUp(self):
        super().setUp()
        os.environ["MINITOO_MAC"] = "AA-BB-CC-DD-EE-FF"
        os.environ["MINITOO_USAGE"] = "0"
        self.h = Harness()

    def test_change_during_send_is_sent_in_the_same_sync(self):
        self.event("a", "Stop")
        self.h.sync()                                     # screen: idle
        self.event("a", "UserPromptSubmit")
        flips = iter([lambda: self.event("a", "Stop")])   # Stop arrives while 'working' is sent

        def renderer(scene):
            next(flips, lambda: None)()
            return self.h.renderer(scene)
        r = sync.run_sync(debounce=0, renderer=renderer, device_factory=self.h.device_factory)
        self.assertEqual(r["rounds"], 2)
        self.assertEqual([sc["state"] for sc in self.h.scenes], ["idle", "working", "idle"])
        self.assertEqual(sync.read_sync_state()["scene"]["state"], "idle")
        self.assertEqual(self.spawned, [])

    def test_event_after_the_last_reread_makes_the_hook_spawn(self):
        """The other half of the argument: if the sync's final re-read missed the
        write, the hook's compare (after its write) sees the newly recorded scene."""
        self.event("a", "Stop")
        self.h.sync()                                     # screen: idle (recorded)
        self.event("a", "UserPromptSubmit")
        real_build = sync.build_scene
        calls = []

        def build(cfg, usage_data=None, now=None):
            scene = real_build(cfg, usage_data, now)
            calls.append(scene["state"])
            if len(calls) == 2:                           # the final re-read has just been taken
                self.event("a", "Stop")                   # ...and only now the event lands
            return scene
        with mock.patch.object(sync, "build_scene", build):
            r = self.h.sync()
        self.assertEqual(calls, ["working", "working"])
        self.assertEqual(r["action"], "sent")
        # the hook of that Stop event now compares with the recorded 'working'
        self.assertEqual(sync.needs_sync(config.load()), "state")
        self.h.sync()
        self.assertEqual(sync.read_sync_state()["scene"]["state"], "idle")

    def test_never_settling_state_hands_over(self):
        self.event("a", "Stop")
        names = iter(["UserPromptSubmit", "Stop"] * 10)

        def renderer(scene):
            self.event("a", next(names))                  # the state flips during every send
            return self.h.renderer(scene)
        r = sync.run_sync(debounce=0, renderer=renderer, device_factory=self.h.device_factory, max_rounds=3)
        self.assertEqual(len(self.h.frames_sent()), 3)
        self.assertTrue(r["successor"])
        self.assertEqual(self.spawned, ["sync"])          # a fresh sync carries on

    def test_unchanged_clears_a_failure_that_is_no_longer_wanted(self):
        self.event("a", "Stop")
        self.h.sync()
        self.event("a", "UserPromptSubmit")
        self.h.fail_frames = True
        self.h.sync()
        self.assertIn("failed_at", sync.read_sync_state())
        self.event("a", "Stop")                           # back to what is on screen
        self.h.fail_frames = False
        self.assertEqual(self.h.sync()["action"], "unchanged")
        self.assertNotIn("failed_at", sync.read_sync_state())


# ---------------------------------------------------------------------------
# F2: bounded background retry
# ---------------------------------------------------------------------------
class RetrierTest(TempConfigCase):
    def setUp(self):
        super().setUp()
        os.environ["MINITOO_MAC"] = "AA-BB-CC-DD-EE-FF"
        os.environ["MINITOO_USAGE"] = "0"
        self.h = Harness()
        self.sleeps = []

    def sleep(self, seconds):
        self.sleeps.append(seconds)
        # never hold the device lock while waiting
        self.assertTrue(sync.lock_free(sync.DEVICE_LOCK))

    def retrier(self, **kw):
        kw.setdefault("debounce", 0)
        return sync.run_retrier(schedule=(30, 120, 600), sleep=self.sleep, renderer=self.h.renderer,
                                device_factory=self.h.device_factory, **kw)

    def fail_once(self):
        self.event("a", "UserPromptSubmit")
        self.h.fail_frames = True
        r = self.h.sync(schedule_retry=True)
        self.assertEqual(r["action"], "failed")
        self.assertTrue(r["retry"])
        self.assertEqual(self.spawned, ["retrier"])

    def test_failed_send_schedules_one_retrier(self):
        self.fail_once()

    def test_no_retry_for_missing_device(self):
        del os.environ["MINITOO_MAC"]
        self.event("a", "UserPromptSubmit")
        self.assertEqual(self.h.sync(schedule_retry=True)["action"], "failed")
        self.assertEqual(self.spawned, [])

    def test_retries_until_the_device_is_back(self):
        self.fail_once()
        attempts = []

        def flaky(cfg):
            attempts.append(1)
            self.h.fail_frames = len(attempts) < 2       # down for the first retry, back for the second
            return self.h.device_factory(cfg)
        r = sync.run_retrier(schedule=(30, 120, 600), sleep=self.sleep, debounce=0,
                             renderer=self.h.renderer, device_factory=flaky)
        self.assertEqual(r["action"], "sent")
        self.assertEqual(self.sleeps, [30, 120])
        self.assertEqual(sync.read_sync_state()["scene"]["state"], "working")
        self.assertNotIn("failed_at", sync.read_sync_state())

    def test_gives_up_after_the_schedule(self):
        self.fail_once()
        r = self.retrier()
        self.assertEqual(r["action"], "gave-up")
        self.assertEqual(self.sleeps, [30, 120, 600])
        self.assertEqual(self.spawned, ["retrier"])       # no new retrier from its own failures

    def test_exits_without_doing_anything_if_resolved_meanwhile(self):
        self.fail_once()
        self.h.fail_frames = False
        self.h.sync()                                     # a hook-driven sync succeeded
        sent = len(self.h.frames_sent())
        self.assertEqual(self.retrier()["action"], "resolved")
        self.assertEqual(self.sleeps, [30])
        self.assertEqual(len(self.h.frames_sent()), sent)

    def test_only_one_retrier(self):
        held = sync.try_lock(sync.RETRY_LOCK)
        try:
            self.assertEqual(self.retrier()["action"], "retry-pending-elsewhere")
            self.assertEqual(self.sleeps, [])
            with mock.patch.object(sync, "_spawn_detached") as spawn:
                self.assertFalse(_real_spawn_retrier())
                spawn.assert_not_called()
        finally:
            sync.release(held)
        with mock.patch.object(sync, "_spawn_detached") as spawn:
            self.assertTrue(_real_spawn_retrier())
            argv = spawn.call_args[0][0]
            self.assertEqual(argv[-2:], ["sync", "--retry"])

    def test_hands_over_a_failure_recorded_by_someone_else_at_the_end(self):
        self.fail_once()

        def sleep(seconds):
            self.sleeps.append(seconds)

        def failing_then_foreign(cfg):
            # our attempt fails, then (after it) another process records a failure
            self.h.fail_frames = True
            return self.h.device_factory(cfg)
        real_run_sync = sync.run_sync

        def run_sync(**kw):
            r = real_run_sync(**kw)
            data = sync.read_sync_state()
            data.update(failed_at=time.time() + 1, failed_pid=os.getpid() + 1)
            sync.write_sync_state(data)
            return r
        with mock.patch.object(sync, "run_sync", run_sync):
            r = sync.run_retrier(schedule=(1,), sleep=sleep, debounce=0, renderer=self.h.renderer,
                                 device_factory=failing_then_foreign)
        self.assertEqual(r["action"], "gave-up")
        self.assertEqual(self.spawned, ["retrier", "retrier"])


_ORIGINAL_SPAWN_RETRIER = sync.spawn_retrier  # captured before any test stubs it


def _real_spawn_retrier():
    """sync.spawn_retrier as written (the test base class stubs the module attribute)."""
    return _ORIGINAL_SPAWN_RETRIER()


# ---------------------------------------------------------------------------
# F6: SIGALRM deadline
# ---------------------------------------------------------------------------
class DeadlineTest(TempConfigCase):
    def setUp(self):
        super().setUp()
        os.environ["MINITOO_MAC"] = "AA-BB-CC-DD-EE-FF"
        os.environ["MINITOO_USAGE"] = "0"

    @POSIX_ONLY  # SIGALRM cuts sleep(10) short; a Windows deadline lands after it
    def test_deadline_records_the_failure_and_schedules_a_retry(self):
        class Hung(FakeDevice):
            def show_frames(self, frames, frame_ms=500):
                time.sleep(10)                            # interrupted by SIGALRM after 1 s

        calls = []
        self.event("a", "UserPromptSubmit")
        with mock.patch.object(sync, "WORK_DEADLINE_S", 1):
            t0 = time.time()
            r = sync.run_sync(debounce=0, renderer=lambda s: (["f"], 500),
                              device_factory=lambda cfg: Hung(calls), use_alarm=True, schedule_retry=True)
        self.assertLess(time.time() - t0, 5)
        self.assertEqual(r["action"], "failed")
        self.assertIn("timed out", r["error"])
        st = sync.read_sync_state()
        self.assertEqual(st["failed_core"]["state"], "working")
        self.assertIn("timed out", st["error"])
        self.assertIn(("close",), calls)                  # the device context was left properly
        self.assertEqual(self.spawned, ["retrier"])
        self.assertTrue(sync.lock_free(sync.DEVICE_LOCK))


if __name__ == "__main__":
    unittest.main()
