"""Adversarial checks of the usage meters: endpoint parsing, layout, signature
stability, old on-disk formats, token safety and the --meter flag.

No network (sockets are disabled for the whole module), no device (fake
renderer/device or render only), temporary MINITOO_CONFIG_DIR.

Run with ``python3 -m unittest discover -s tests``.
"""

import contextlib
import io
import itertools
import json
import os
import shutil
import socket
import sys
import tempfile
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from minitoo_clawdmeter import cli, config, font, render, state, sync, usage  # noqa: E402

FAKE_TOKEN = "sk-ant-oat01-FAKE-TOKEN-must-never-leak"
NOW = 1_800_000_000.0
RESET = NOW + 2 * 86400 + 600  # a weekly reset a bit over 2 days away


def _no_network(*args, **kwargs):
    raise OSError("network disabled in tests")


def setUpModule():
    # Belt and braces: nothing in this module may reach the network.
    global _net_patches
    _net_patches = [mock.patch.object(socket, "create_connection", _no_network),
                    mock.patch.object(socket.socket, "connect", _no_network)]
    for p in _net_patches:
        p.start()


def tearDownModule():
    for p in _net_patches:
        p.stop()


def _limit(pct, name=None, kind="weekly_scoped", reset=RESET, **extra):
    scope = {"model": {"id": None, "display_name": name}, "surface": None} if name is not None else None
    return dict({"kind": kind, "group": "weekly", "percent": pct, "resets_at": reset, "scope": scope}, **extra)


def _meters(*items):
    return [{"label": label, "pct": pct, "reset_min": reset} for label, pct, reset in items]


class TempDirCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="minitoo-edge-")
        self._saved_env = {k: v for k, v in os.environ.items() if k.startswith("MINITOO_")}
        for key in self._saved_env:
            del os.environ[key]
        os.environ["MINITOO_CONFIG_DIR"] = os.path.join(self.tmp, "cfg")
        os.environ["MINITOO_CLAUDE_SETTINGS"] = os.path.join(self.tmp, "settings.json")
        patches = [
            mock.patch.object(sync, "spawn_sync", lambda: None),
            mock.patch.object(sync, "spawn_retrier", lambda: True),
            mock.patch.object(state, "owner_pid_finder", lambda: 0),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)

    def tearDown(self):
        for key in [k for k in os.environ if k.startswith("MINITOO_")]:
            del os.environ[key]
        os.environ.update(self._saved_env)
        shutil.rmtree(self.tmp, ignore_errors=True)

    def run_cli(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        code = 0
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            try:
                cli.main(list(argv))
            except SystemExit as exc:
                code = exc.code if isinstance(exc.code, int) else (0 if exc.code is None else 1)
        return code, out.getvalue(), err.getvalue()

    def files_text(self):
        chunks = []
        for dirpath, _, files in os.walk(self.tmp):
            for name in files:
                with open(os.path.join(dirpath, name), errors="replace") as fh:
                    chunks.append(fh.read())
        return "\n".join(chunks)


# ---------------------------------------------------------------------------
# 1. endpoint parser
# ---------------------------------------------------------------------------
ODD_RESPONSES = [
    None, [], "x", 5, {}, {"limits": None}, {"limits": {"a": 1}}, {"limits": "abc"},
    {"limits": [None, 1, "x", [1, 2], {}]},
    {"five_hour": [1], "seven_day": "x"},
    {"five_hour": {"utilization": "abc", "utilization_precise": None, "resets_at": {}}},
    {"five_hour": {"utilization": True, "resets_at": 12}},
    {"limits": [_limit(None, "Fable"), _limit(True, "Fable"), _limit([1], "Fable"), _limit({"a": 1}, "Fable")]},
    {"limits": [_limit("nan", "Fable"), _limit("inf", "Fable"), _limit(float("nan"), "Fable"),
                _limit(float("-inf"), "Fable")]},
    {"limits": [_limit(-30, "Fable"), _limit(250, "Opus"), _limit("52.5", "Sonnet"), _limit(" 7 ", "Haiku")]},
    {"limits": [_limit(5, "Fable", reset=None), _limit(5, "Opus", reset="tomorrow"),
                _limit(5, "Sonnet", reset=""), _limit(5, "Haiku", reset=[1]), _limit(5, "X", reset=-5),
                _limit(5, "Y", reset="2020-01-01T00:00:00Z"), _limit(5, "Z", reset="0001-01-01T00:00:00+14:00"),
                _limit(5, "W", reset="9999-12-31T23:59:59-14:00"), _limit(5, "V", reset="2026-13-45T99:00:00Z"),
                _limit(5, "U", reset="2026-12-05T11:00:00.123456789012Z"), _limit(5, "T", reset=1e308)]},
    {"limits": [_limit(5, ""), _limit(5, "   "), _limit(5, "\t\n"), _limit(5, 7),
                {"kind": "weekly_scoped", "percent": 5, "scope": [1]},
                {"kind": "weekly_scoped", "percent": 5, "scope": {"model": {"display_name": {"x": 1}}}},
                {"kind": "weekly_scoped", "percent": 5, "scope": {"model": None, "surface": "claude_code"}},
                {"kind": ["weekly_all"], "percent": 5, "scope": None},
                {"kind": None, "percent": 5, "scope": None}]},
    {"limits": [_limit(5, "Claude Opus 4.5 Thinking Extended Edition"), _limit(5, "🙂🙂"), _limit(5, "克劳德"),
                _limit(5, "Ópus ß"), _limit(5, "Fa\x00ble"), _limit(5, "x" * 10000)]},
    {"limits": [_limit(10, "Fable"), _limit(90, "fable"), _limit(50, " FABLE ")]},
]


class ParserRobustnessTest(TempDirCase):
    def assertWellFormed(self, raw):
        self.assertIsInstance(raw, list)
        for meter in raw:
            self.assertEqual(set(meter), {"label", "pct", "reset_at"})
            self.assertIsInstance(meter["label"], str)
            self.assertTrue(meter["label"].strip())
            self.assertLessEqual(len(meter["label"]), usage.MAX_LABEL)
            self.assertIsInstance(meter["pct"], float)
            self.assertGreaterEqual(meter["pct"], 0.0)
            self.assertTrue(meter["pct"] < float("inf"))
            if meter["reset_at"] is not None:
                self.assertIsInstance(meter["reset_at"], float)

    def test_odd_responses_never_raise_and_flow_to_the_screen(self):
        for data in ODD_RESPONSES:
            with self.subTest(data=repr(data)[:80]):
                raw = usage.parse_usage_json(data)
                self.assertWellFormed(raw)
                scene_meters = usage.summarize(raw, now=NOW)
                quantized = sync.quantize_usage(scene_meters)
                for meter in quantized or []:
                    self.assertTrue(0 <= meter["pct"] <= 100)
                frames, _ = render.render_scene({"state": "idle", "usage": quantized, "animation": "off"})
                self.assertEqual(frames[0].size, (160, 128))

    def test_resets_in_the_past_or_malformed(self):
        raw = usage.parse_usage_json({"limits": [
            _limit(40, "Past", reset="2020-01-01T00:00:00Z"),
            _limit(41, "Bad", reset="tomorrow"),
            _limit(42, "Neg", reset=-5),
            _limit(43, "Year1", reset="0001-01-01T00:00:00+00:00"),
            _limit(44, "Ok", reset=RESET)]})
        out = usage.summarize(raw, now=NOW)
        # a window that already rolled over is unknown now: dropped; an unreadable reset is just unknown
        self.assertEqual(out, [{"label": "BAD", "pct": 41.0, "reset_min": None},
                               {"label": "NEG", "pct": 42.0, "reset_min": None},
                               {"label": "OK", "pct": 44.0, "reset_min": 2890}])

    def test_huge_integers_are_skipped_not_raised(self):
        """A JSON integer too big for a float (valid JSON, 400 digits) must be
        treated like any other unusable value, and the header fallback must
        still run. Today parse_usage_json raises OverflowError, which is not a
        RuntimeError, so fetch_meters skips the fallback entirely."""
        big = json.loads('{"limits": [{"kind": "weekly_all", "percent": 1%s, "scope": null},'
                         ' {"kind": "weekly_scoped", "percent": 5, "resets_at": 1%s,'
                         ' "scope": {"model": {"display_name": "Fable"}}}]}' % ("0" * 400, "0" * 400))
        try:
            raw = usage.parse_usage_json(big)
        except OverflowError as exc:  # pragma: no cover - the bug
            self.fail("parse_usage_json raised %r" % exc)
        self.assertWellFormed(raw)

    def test_huge_list_of_limits(self):
        data = {"limits": [_limit(i % 100, "M%05d" % i) for i in range(6000)]}
        self.assertLess(len(json.dumps(data)), usage.MAX_BODY)
        raw = usage.parse_usage_json(data)
        self.assertEqual(len(raw), usage.KEPT_METERS)  # capped: cache, scene and log stay small
        quantized = sync.quantize_usage(usage.summarize(raw, now=NOW))
        frames, _ = render.render_scene({"state": "idle", "usage": quantized, "animation": "off"})
        self.assertEqual(len(render._meters_from(quantized)), render.MAX_METERS)
        self.assertEqual(len(frames), 1)

    def test_undrawable_labels_do_not_take_a_slot(self):
        """An emoji / CJK model name normalises to nothing: it is skipped by
        render, and the other two meters keep the screen."""
        quantized = sync.quantize_usage(_meters(("7D", 40, 3000), ("🙂", 99, 3000), ("FABLE", 50, 3000)))
        self.assertEqual([m.label for m in render._meters_from(quantized)], ["7D", "FABLE"])


# ---------------------------------------------------------------------------
# 2. layout
# ---------------------------------------------------------------------------
def _layout_boxes(scene):
    """[(kind, text, (x0, y0, x1, y1))] of texts, bars and Clawd for a still scene."""
    out = []
    real_text, real_bar, real_place = font.draw_text, render._draw_bar, render._place_actor

    def rec_text(draw, xy, text, color, scale=1, spacing=1):
        w, h = font.text_width(text, scale, spacing), font.text_height(scale)
        out.append(("text", text, (xy[0], xy[1], xy[0] + w, xy[1] + h)))
        return real_text(draw, xy, text, color, scale, spacing)

    def rec_bar(draw, meter, x0, x1, top):
        out.append(("bar", meter.label, (x0, top, x1, top + 8)))
        return real_bar(draw, meter, x0, x1, top)

    def rec_place(img, actor, frame, zone, cap=render.MAX_SCALE):
        box = real_place(img, actor, frame, zone, cap)
        out.append(("clawd", "", box))
        return box

    with mock.patch.object(render.font, "draw_text", rec_text), \
            mock.patch.object(render, "_draw_bar", rec_bar), \
            mock.patch.object(render, "_place_actor", rec_place):
        render.render_scene(dict(scene, animation="off"))
    return out


LAYOUT_USAGES = {
    "both 100% own resets": _meters(("5H", 100, 23 * 60 + 45), ("7D", 100, 6 * 1440 + 23 * 60)),
    "both 100% shared": _meters(("7D", 100, 10080), ("FABLE", 100, 10080)),
    "10-char labels": _meters(("WWWWWWWWWW", 100, 9000), ("MMMMMMMMMM", 100, 3000)),
    "10-char label row": _meters(("WWWWWWWWWW", 100, 9720)),
    "0%": _meters(("5H", 0, 30), ("7D", 0, 3000)),
    "0% row": _meters(("FABLE", 0, None)),
    "one reset None": _meters(("7D", 44, 3240), ("FABLE", 52, None)),
    "both resets None": _meters(("7D", 44, None), ("FABLE", 52, None)),
    "4 min apart": _meters(("5H", 44, 30), ("FABLE", 52, 34)),
    "5 min apart": _meters(("5H", 44, 30), ("FABLE", 52, 35)),
    "6 min apart": _meters(("5H", 44, 30), ("FABLE", 52, 36)),
    "3 tied": _meters(("FABLE", 60, 3000), ("OPUS", 60, 3000), ("SONNET", 60, 3000)),
    "4 tied": _meters(("A", 50, None), ("B", 50, None), ("5H", 50, None), ("7D", 50, None)),
    "over 100": _meters(("5H", 999, 30), ("7D", 150, 3000)),
}


class LayoutTest(TempDirCase):
    def test_meter_layouts_stay_on_screen_without_overlaps(self):
        for (name, meters), state_name, counts in itertools.product(
                LAYOUT_USAGES.items(), ("working", "idle", "sleep", "error"),
                ({"working": 99, "waiting": 99, "idle": 99}, None)):
            for variant, usage_list in (("raw", meters), ("quantized", sync.quantize_usage(meters))):
                boxes = _layout_boxes({"state": state_name, "counts": counts, "usage": usage_list})
                for kind, text, b in boxes:
                    self.assertTrue(b[0] >= 0 and b[1] >= 0 and b[2] <= 160 and b[3] <= 128,
                                    (name, variant, state_name, kind, text, b))
                for (k1, t1, b1), (k2, t2, b2) in itertools.combinations(boxes, 2):
                    overlap = b1[0] < b2[2] and b2[0] < b1[2] and b1[1] < b2[3] and b2[1] < b1[3]
                    self.assertFalse(overlap, (name, variant, state_name, (k1, t1, b1), (k2, t2, b2)))

    def test_meter_scenes_stay_under_budget(self):
        for meters in LAYOUT_USAGES.values():
            for state_name in ("working", "idle", "sleep", "error"):
                for counts in ({"working": 99, "waiting": 99, "idle": 99}, {"working": 1}):
                    scene = {"state": state_name, "counts": counts, "usage": meters}
                    frames, ms = render.render_scene(scene)
                    if len(frames) > 1:
                        self.assertLessEqual(render.payload_size(scene), render.BUDGET, scene)

    def test_shared_reset_threshold_through_quantize(self):
        def shared(a, b):
            q = sync.quantize_usage(_meters(("5H", 44, a), ("FABLE", 52, b)))
            return render._shared_reset(render._meters_from(q)) is not None

        self.assertTrue(shared(30, 34))
        self.assertTrue(shared(30, 35))
        self.assertFalse(shared(30, 36))
        self.assertFalse(shared(3000, None))


# ---------------------------------------------------------------------------
# 3. signature / sync
# ---------------------------------------------------------------------------
REAL_SHAPE = {"five_hour": None, "limits": [
    {"kind": "weekly_all", "percent_precise": 43.8, "resets_at": "2026-12-05T11:00:00.349488+00:00", "scope": None},
    {"kind": "weekly_scoped", "percent_precise": 51.3, "resets_at": "2026-12-05T11:00:00.349663+00:00",
     "scope": {"model": {"id": None, "display_name": "Fable"}, "surface": None}}]}
REAL_RESET = 1796468400.0


def _signature_at(data, now):
    return sync.signature({"usage": sync.quantize_usage(usage.summarize(usage.parse_usage_json(data), now=now))})


def _shared_at(data, now):
    q = sync.quantize_usage(usage.summarize(usage.parse_usage_json(data), now=now))
    return render._shared_reset(render._meters_from(q)) is not None


class SignatureTest(TempDirCase):
    def test_fable_change_through_the_whole_pipeline(self):
        os.environ["MINITOO_USAGE"] = "1"
        cfg = config.load()

        def scene_for(fable_pct, now):
            data = json.loads(json.dumps(REAL_SHAPE))
            data["limits"][1]["percent_precise"] = fable_pct
            try:
                os.unlink(usage.cache_path())
            except OSError:
                pass
            meters = usage.get_usage(cfg, now=now, fetch=lambda: (usage.parse_usage_json(data), "test"))
            return sync.build_scene(cfg, meters, now=now)

        now = REAL_RESET - 2 * 86400
        base = sync.signature(scene_for(51.3, now))
        self.assertEqual(base, sync.signature(scene_for(51.4, now)))       # same on screen
        self.assertNotEqual(base, sync.signature(scene_for(52.6, now)))    # 51% -> 53%

    def test_realistic_reset_jitter_is_stable(self):
        """Limits resetting together (microseconds apart, as the API sends them):
        always one shared line, and the signature only changes when the
        rounded countdown steps (about 60 times in 3 days)."""
        changes, prev, now = 0, None, REAL_RESET - 3 * 86400
        while now < REAL_RESET - 1:
            self.assertTrue(_shared_at(REAL_SHAPE, now), now)
            sig = _signature_at(REAL_SHAPE, now)
            changes += sig != prev
            prev = sig
            now += 37
        self.assertLessEqual(changes, 70)

    def test_resets_5_to_6_minutes_apart_do_not_flap(self):
        """Two resets 5.5 min apart: their whole-minute countdowns differ by 5
        or by 6 depending on the second of the minute, so the shared line and
        the signature flip back and forth between consecutive syncs."""
        data = {"limits": [_limit(40, None, kind="weekly_all", reset=REAL_RESET),
                           _limit(50, "Fable", reset=REAL_RESET + 330)]}
        toggles, prev, now = 0, None, REAL_RESET - 2 * 3600
        while now < REAL_RESET - 1:
            shared = _shared_at(data, now)
            toggles += prev is not None and shared != prev
            prev = shared
            now += 7
        self.assertLessEqual(toggles, 2, "shared/separate reset toggled %d times in 2 h" % toggles)

    def test_hidden_meter_countdown_does_not_change_signature(self):
        """5H at 10% is not painted (7D and FABLE are fuller), yet every step
        of its countdown changes the signature: an identical image is resent
        (sync docstring: ticking countdowns must not cause resends)."""
        session_reset = REAL_RESET - 2 * 86400 + 3600 * 3   # 5H resets ~3 h after t1
        data = json.loads(json.dumps(REAL_SHAPE))
        data["five_hour"] = {"utilization": 10, "resets_at": session_reset}
        t1 = REAL_RESET - 2 * 86400 - 3600 * 2 + 10          # weekly limits ~2d2h away
        t2 = t1 + 20 * 60                                      # 5H crosses a 15-min step
        scenes = []
        for now in (t1, t2):
            q = sync.quantize_usage(usage.summarize(usage.parse_usage_json(data), now=now))
            scenes.append({"state": "idle", "counts": {"idle": 1}, "usage": q, "animation": "off"})
        self.assertEqual([m.label for m in render._meters_from(scenes[0]["usage"])], ["7D", "FABLE"])
        frames = [render.render_scene(s)[0][0].tobytes() for s in scenes]
        self.assertEqual(frames[0], frames[1])  # the screen would not change...
        self.assertEqual(sync.signature(scenes[0]), sync.signature(scenes[1]))  # ...so nothing to resend


class FakeDevice:
    def __init__(self, log):
        self.log = log

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def show_frames(self, frames, frame_ms=500):
        self.log.append(("frames", len(frames)))
        return {"payload_bytes": 1, "elapsed_s": 0.1}

    def set_brightness(self, value):
        self.log.append(("brightness", value))


class OldFormatTest(TempDirCase):
    def write(self, name, data):
        os.makedirs(config.config_dir(), exist_ok=True)
        with open(config.data_path(name), "w") as fh:
            json.dump(data, fh)

    def test_upgrade_from_old_cache_and_sync_state(self):
        import time
        now = time.time()
        os.environ["MINITOO_MAC"] = "00-00-00-00-00-00"
        os.environ["MINITOO_USAGE"] = "1"
        state.apply_event({"session_id": "a", "hook_event_name": "Stop", "cwd": "/w/a"})
        core = state.current_core(config.load())
        old_scene = dict(core, usage={"session_pct": None, "session_reset_min": None,
                                      "week_pct": 42, "week_reset_min": 3240})
        self.write(sync.SYNC_STATE, {"scene": old_scene, "signature": sync.signature(old_scene),
                                     "sent_at": now - 30, "brightness": None})
        self.write(config.USAGE_CACHE, {"attempted_at": now - 10, "fetched_at": now - 10, "error": None,
                                        "raw": {"session_pct": None, "session_reset_at": None,
                                                "week_pct": 42.0, "week_reset_at": now + 3240 * 60}})
        self.assertIsNone(usage.read_cache())

        # status / doctor on the old files: no crash, old cache treated as empty
        code, out, err = self.run_cli("status")
        self.assertEqual(code, 0, err)
        self.assertIn("Usage cache: empty", out)
        self.assertIn("differs from the current state", out)
        with mock.patch.object(usage, "get_token", return_value=None):  # never the real keychain
            code, out, err = self.run_cli("doctor", "--no-ping")
        self.assertNotIn("Traceback", out + err)
        self.assertIn("usage: empty", out)
        self.assertIsNone(sync.needs_sync(config.load(), now=now))  # core unchanged, cache fresh by mtime

        fetches, log = [], []

        def fetch():
            fetches.append(1)
            return [{"label": "7D", "pct": 43.8, "reset_at": now + 3081 * 60},
                    {"label": "FABLE", "pct": 51.3, "reset_at": now + 3081 * 60}], usage.SOURCE_ENDPOINT

        kwargs = dict(debounce=0, renderer=lambda scene: (["f"], 1000),
                      device_factory=lambda cfg: FakeDevice(log), usage_fetch=fetch)
        first = sync.run_sync(**kwargs)
        self.assertEqual(first["action"], "sent")          # the old signature never matches
        self.assertEqual(len(fetches), 1)                  # the old cache is refreshed at once
        self.assertEqual(usage.read_cache()["version"], usage.CACHE_VERSION)
        self.assertEqual([m["label"] for m in first["scene"]["usage"]], ["7D", "FABLE"])
        second = sync.run_sync(**kwargs)
        self.assertEqual(second["action"], "unchanged")
        self.assertEqual(len(fetches), 1)
        self.assertEqual(log, [("frames", 1)])
        code, out, _ = self.run_cli("status")
        self.assertIn("7D: 44%", out)
        self.assertIn("screen matches the current state", out)


# ---------------------------------------------------------------------------
# 4. token safety
# ---------------------------------------------------------------------------
class TokenSafetyTest(TempDirCase):
    def test_token_with_a_line_break_never_reaches_cache_or_output(self):
        """http.client rejects a header value with CR/LF with
        ValueError("Invalid header value b'Bearer <token>\\n'"): the token is in
        the message. fetch_usage_json does not catch ValueError and get_usage
        stores str(exc) in usage_cache.json, which status / doctor print."""
        os.environ["MINITOO_USAGE"] = "1"
        for token in (FAKE_TOKEN + "\n", "\n" + FAKE_TOKEN, FAKE_TOKEN + "\r\nX-Injected: 1"):
            with self.subTest(token=repr(token[-14:])):
                try:
                    os.unlink(usage.cache_path())
                except OSError:
                    pass
                with mock.patch.object(usage, "get_token", return_value=token):
                    usage.get_usage(now=NOW)
                    outputs = [self.run_cli(*argv) for argv in
                               (["status"], ["status", "--json"], ["doctor", "--no-ping"])]
                self.assertNotIn("FAKE-TOKEN", self.files_text())
                for code, out, err in outputs:
                    self.assertNotIn("FAKE-TOKEN", out + err)


# ---------------------------------------------------------------------------
# 5. --meter
# ---------------------------------------------------------------------------
class MeterFlagTest(TempDirCase):
    def test_bad_meter_values_are_rejected(self):
        out_path = os.path.join(self.tmp, "x.png")
        for bad in ("FABLE:nan", "FABLE:inf", "FABLE:-inf", "FABLE:50%", "FABLE:50:3.5", "FABLE:50:1e3",
                    "FABLE:50:nan", "  :50", ":", "::", "FABLE::30", "FABLE:-1", "FABLE:100.01"):
            code, _, err = self.run_cli("preview", "idle", "--meter", bad, "-o", out_path)
            self.assertEqual(code, 2, (bad, err))
            self.assertIn("--meter", err)
        self.assertFalse(os.path.exists(out_path))

    def test_edge_meter_values_are_accepted(self):
        captured = {}

        def fake_save(scene, path, scale=4, jpeg=False):
            captured["scene"] = scene
            return path

        with mock.patch.object(render, "save_preview", fake_save), \
                mock.patch.object(render, "payload_size", lambda scene: 0):
            code, _, err = self.run_cli("preview", "idle", "--meter", "fable: 1e2 :", "--meter", "a  b:-0:0",
                                        "--meter", "7d:12.5: 30")
            self.assertEqual(code, 0, err)
            # A B is not painted (FABLE and 7D are fuller), so its countdown is dropped from the scene...
            self.assertEqual(captured["scene"]["usage"], [{"label": "FABLE", "pct": 100, "reset_min": None},
                                                          {"label": "A B", "pct": 0, "reset_min": None},
                                                          {"label": "7D", "pct": 12, "reset_min": 30}])
            # ...on its own it is, and keeps its reset of 0
            code, _, err = self.run_cli("preview", "idle", "--meter", "a  b:-0:0")
        self.assertEqual(code, 0, err)
        self.assertEqual(captured["scene"]["usage"], [{"label": "A B", "pct": 0, "reset_min": 0}])


if __name__ == "__main__":
    unittest.main()
