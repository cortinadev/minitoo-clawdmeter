"""CLI commands with a fake device (no Bluetooth, no network, temp config dir)."""

import contextlib
import io
import json
import os
import shutil
import sys
import tempfile
import time
import types
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from minitoo_clawdmeter import cli, config, state, sync, usage  # noqa: E402
from minitoo_clawdmeter.transport import TransportError  # noqa: E402


class FakeDevice:
    def __init__(self, log, fail=False, volume=9):
        self.log, self.fail, self.volume = log, fail, volume

    def __enter__(self):
        if self.fail:
            raise TransportError("could not open RFCOMM channel 1 (after 3 attempts)")
        return self

    def __exit__(self, *exc):
        return False

    def show_frames(self, frames, frame_ms=500):
        self.log.append(("frames", len(frames), frame_ms))
        return {"payload_bytes": 4321, "packets": 4, "elapsed_s": 2.0}

    def set_brightness(self, value):
        self.log.append(("brightness", value))

    def get_volume(self):
        self.log.append(("volume",))
        return self.volume


class CliCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="minitoo-cli-")
        self._saved_env = {k: v for k, v in os.environ.items() if k.startswith("MINITOO_")}
        for key in self._saved_env:
            del os.environ[key]
        os.environ["MINITOO_CONFIG_DIR"] = os.path.join(self.tmp, "cfg")
        os.environ["MINITOO_CLAUDE_SETTINGS"] = os.path.join(self.tmp, "settings.json")
        os.environ["MINITOO_USAGE"] = "0"
        self.device_log = []
        self.device_fail = False
        self.rendered = []
        self.spawned = []
        patches = [
            mock.patch.object(sync, "open_device", lambda cfg: FakeDevice(self.device_log, self.device_fail)),
            mock.patch.object(sync, "render_frames", self.fake_render),
            # no detached processes from tests
            mock.patch.object(sync, "spawn_sync", lambda: self.spawned.append("sync")),
            mock.patch.object(sync, "spawn_retrier", lambda: self.spawned.append("retrier") or True),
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

    def fake_render(self, scene):
        self.rendered.append(json.loads(json.dumps(scene)))
        return ["f1", "f2", "f3"], 300

    def run_cli(self, *argv, stdin=None):
        out, err = io.StringIO(), io.StringIO()
        code = 0
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            with mock.patch.object(sys, "stdin", stdin or io.StringIO("")):
                try:
                    cli.main(list(argv))
                except SystemExit as exc:
                    code = exc.code if isinstance(exc.code, int) else (0 if exc.code is None else 1)
                    if isinstance(exc.code, str):
                        err.write(exc.code)
        return code, out.getvalue(), err.getvalue()

    def configure_device(self):
        os.environ["MINITOO_MAC"] = "00-00-00-00-00-00"

    def event(self, sid, name, **extra):
        state.apply_event(dict({"session_id": sid, "hook_event_name": name, "cwd": "/w/" + sid}, **extra))


class ParserTest(CliCase):
    def test_commands(self):
        parser = cli.build_parser()
        choices = parser._subparsers._group_actions[0].choices  # noqa: SLF001
        expected = {"configure", "list-devices", "preview", "show", "brightness", "test", "hook", "sync",
                    "status", "doctor", "watch-usage", "install-hooks", "uninstall-hooks",
                    "setup", "build-helper", "listen"}
        self.assertEqual(set(choices), expected)
        self.assertNotIn("gauge", choices)

    def test_states_match_render(self):
        from minitoo_clawdmeter import render
        self.assertEqual(list(cli.STATES), list(render.STATES))


class ConfigureTest(CliCase):
    def test_configure_saves_everything(self):
        code, out, _ = self.run_cli("configure", "--mac", "aa:bb:cc:dd:ee:ff", "--animation", "attention",
                                    "--no-usage", "--usage-ttl", "120", "--stale-hours", "6", "--brightness", "30")
        self.assertEqual(code, 0)
        with open(config.config_path()) as fh:
            saved = json.load(fh)
        self.assertEqual(saved["mac"], "AA-BB-CC-DD-EE-FF")
        self.assertEqual(saved["animation"], "attention")
        self.assertIs(saved["usage"], False)
        self.assertEqual(saved["usage_ttl"], 120)
        self.assertEqual(saved["stale_hours"], 6)
        self.assertEqual(saved["brightness"], 30)
        # partial update keeps the rest
        self.run_cli("configure", "--animation", "off")
        with open(config.config_path()) as fh:
            saved = json.load(fh)
        self.assertEqual(saved["animation"], "off")
        self.assertEqual(saved["mac"], "AA-BB-CC-DD-EE-FF")

    def test_flag_beats_env_beats_file(self):
        self.run_cli("configure", "--animation", "off")
        os.environ["MINITOO_ANIMATION"] = "attention"
        args = cli.build_parser().parse_args(["sync", "--animation", "all"])
        self.assertEqual(cli._load_cfg(args)["animation"], "all")  # noqa: SLF001
        args = cli.build_parser().parse_args(["sync"])
        self.assertEqual(cli._load_cfg(args)["animation"], "attention")  # noqa: SLF001


class SceneOptionsTest(CliCase):
    def capture_preview(self, *argv):
        captured = {}
        fake = types.SimpleNamespace(
            save_preview=lambda scene, path, scale=4: captured.update(scene=scene, path=path, scale=scale),
            payload_size=lambda scene: 999,
        )
        with mock.patch.dict(sys.modules, {"minitoo_clawdmeter.render": fake}), \
                mock.patch("minitoo_clawdmeter.render", fake, create=True):
            code, out, err = self.run_cli("preview", *argv)
        self.assertEqual(code, 0, err)
        return captured, out

    def test_defaults_per_state(self):
        captured, out = self.capture_preview("waiting")
        self.assertEqual(captured["scene"], {
            "state": "waiting", "counts": {"working": 0, "waiting": 1, "idle": 0},
            "attention": "Permission needed!", "usage": None, "animation": "all"})
        self.assertEqual(captured["path"], "preview-waiting.png")
        self.assertIn("999 bytes", out)
        captured, _ = self.capture_preview("sleep")
        self.assertEqual(captured["scene"]["counts"], {"working": 0, "waiting": 0, "idle": 0})
        self.assertIsNone(captured["scene"]["attention"])

    def test_all_options(self):
        out_path = os.path.join(self.tmp, "x.gif")
        captured, _ = self.capture_preview(
            "working", "--working", "3", "--waiting", "1", "--idle", "2", "--session-pct", "41.6",
            "--session-reset", "131", "--week-pct", "10", "--week-reset", "3000", "--meter", "fable:51.3:3081",
            "--meter", "Opus:7", "--animation", "off",
            "--scale", "2", "-o", out_path, "--attention", "ignored unless waiting")
        self.assertEqual(captured["scene"], {
            "state": "working", "counts": {"working": 3, "waiting": 1, "idle": 2}, "attention": None,
            # 5H and FABLE are painted; 7D and OPUS are not, so they carry no countdown
            "usage": [{"label": "5H", "pct": 42, "reset_min": 135}, {"label": "7D", "pct": 10, "reset_min": None},
                      {"label": "FABLE", "pct": 51, "reset_min": 3240}, {"label": "OPUS", "pct": 7, "reset_min": None}],
            "animation": "off"})
        self.assertEqual((captured["path"], captured["scale"]), (out_path, 2))

    def test_flags_refine_live_usage(self):
        live = [{"label": "7D", "pct": 43.8, "reset_min": 3081}, {"label": "FABLE", "pct": 51.3, "reset_min": 3081}]
        with mock.patch.object(usage, "get_usage", return_value=live):
            captured, _ = self.capture_preview("idle", "--live-usage", "--meter", "FABLE:95",
                                               "--week-reset", "30", "--session-reset", "20")
        # FABLE's pct replaced (its reset kept), 7D's reset replaced; a reset alone adds no 5H meter
        self.assertEqual(captured["scene"]["usage"], [{"label": "7D", "pct": 44, "reset_min": 30},
                                                      {"label": "FABLE", "pct": 95, "reset_min": 3240}])
        self.assertEqual(live[1]["pct"], 51.3)  # the live data itself is untouched

    def test_bad_values_rejected(self):
        code, _, err = self.run_cli("preview", "dancing")
        self.assertEqual(code, 2)
        code, _, err = self.run_cli("preview", "idle", "--session-pct", "140")
        self.assertEqual(code, 2)
        for bad in ("FABLE", "FABLE:", ":50", "FABLE:lots", "FABLE:101", "FABLE:50:-1", "FABLE:50:soon", "A:1:2:3"):
            code, _, err = self.run_cli("preview", "idle", "--meter", bad)
            self.assertEqual(code, 2, bad)

    def test_real_preview_png_and_gif(self):
        """Integration with the real renderer (Pillow, no device)."""
        for name in ("p.png", "p.gif"):
            path = os.path.join(self.tmp, name)
            with mock.patch.object(sync, "render_frames", sync.render_frames):
                code, out, err = self.run_cli("preview", "waiting", "--session-pct", "50", "-o", path)
            self.assertEqual(code, 0, err)
            self.assertTrue(os.path.getsize(path) > 0)


class DeviceCommandsTest(CliCase):
    def test_show_requires_mac(self):
        code, _, err = self.run_cli("show", "idle")
        self.assertEqual(code, 1)
        self.assertIn("configure --mac", err)

    def test_show_records_what_is_on_screen(self):
        self.configure_device()
        code, out, err = self.run_cli("show", "error", "--session-pct", "99")
        self.assertEqual(code, 0, err)
        self.assertIn("Showed error", out)
        self.assertEqual(self.device_log, [("frames", 3, 300)])
        st = sync.read_sync_state()
        self.assertEqual(st["scene"]["state"], "error")
        # the next real sync sees the screen is not the live state and repaints
        self.assertEqual(sync.needs_sync(config.load()), "state")

    def test_transport_error_is_one_clean_line(self):
        self.configure_device()
        self.device_fail = True
        for argv in (("show", "idle"), ("brightness", "20"), ("test", "--delay", "0")):
            code, out, err = self.run_cli(*argv)
            self.assertEqual(code, 1, argv)
            self.assertIn("error:", err)
            self.assertIn("could not open RFCOMM", err)
            self.assertNotIn("Traceback", err + out)

    def test_test_progress_line_is_closed_before_the_error(self):
        """F8: the progress line must end before "error: ..." is printed (same terminal)."""
        self.configure_device()
        self.device_fail = True
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(buf):
            with self.assertRaises(SystemExit):
                cli.main(["test", "--delay", "0"])
        lines = buf.getvalue().splitlines()
        self.assertEqual(lines[0], "  working ... failed")
        self.assertTrue(lines[1].startswith("error: test failed:"), lines)

    def test_brightness_saves_and_records(self):
        self.configure_device()
        code, out, _ = self.run_cli("brightness", "150")
        self.assertEqual(code, 0)
        self.assertEqual(self.device_log, [("brightness", 100)])
        self.assertEqual(config.load()["brightness"], 100)
        self.assertEqual(sync.read_sync_state()["brightness"], 100)
        self.run_cli("brightness", "10", "--no-save")
        self.assertEqual(config.load()["brightness"], 100)

    def test_test_cycles_all_states_then_restores(self):
        self.configure_device()
        self.event("a", "UserPromptSubmit")
        code, out, err = self.run_cli("test", "--delay", "0")
        self.assertEqual(code, 0, err)
        states = [s["state"] for s in self.rendered]
        self.assertEqual(states, ["working", "waiting", "idle", "sleep", "error", "working"])
        self.assertEqual(sync.read_sync_state()["scene"]["state"], "working")  # live state restored

    def test_sync_command(self):
        self.configure_device()
        self.event("a", "Stop")
        code, out, _ = self.run_cli("sync")
        self.assertEqual(code, 0)
        self.assertIn("Sent idle", out)
        code, out, _ = self.run_cli("sync")
        self.assertIn("already up to date", out)
        code, out, _ = self.run_cli("sync", "--force")
        self.assertIn("Sent idle", out)
        self.device_fail = True
        self.event("a", "UserPromptSubmit")
        code, out, err = self.run_cli("sync")
        self.assertEqual(code, 1)
        self.assertIn("sync failed", err)
        self.assertIn("will retry in the background", err)
        self.assertNotIn("Traceback", err)
        self.assertEqual(self.spawned, ["retrier"])
        # the retrier itself (schedule shortened): the device is back
        self.device_fail = False
        with mock.patch.object(sync, "RETRY_SCHEDULE_S", (0,)):
            code, out, err = self.run_cli("sync", "--retry")
        self.assertEqual(code, 0, err)
        self.assertIn("retry: sent", out)
        self.assertEqual(sync.read_sync_state()["scene"]["state"], "working")

    def test_doctor(self):
        code, out, _ = self.run_cli("doctor", "--no-ping")
        self.assertEqual(code, 1)  # no MAC is a failure
        self.assertIn("device MAC", out)
        self.configure_device()
        code, out, _ = self.run_cli("doctor")
        self.assertIn("volume=9", out)
        self.assertIn(("volume",), self.device_log)
        self.device_fail = True
        code, out, _ = self.run_cli("doctor")
        self.assertEqual(code, 1)
        self.assertIn("could not open RFCOMM", out)
        self.assertNotIn("Traceback", out)

    def test_watch_usage_once(self):
        self.configure_device()
        os.environ["MINITOO_USAGE"] = "1"
        reset = time.time() + 3600 * 30
        data = {"five_hour": None, "limits": [
            {"kind": "weekly_all", "percent": 25, "resets_at": reset, "scope": None},
            {"kind": "weekly_scoped", "percent": 61, "resets_at": reset,
             "scope": {"model": {"id": None, "display_name": "Fable"}, "surface": None}}]}
        with mock.patch.object(usage, "fetch_usage_json", return_value=data), \
                mock.patch.object(usage, "fetch_headers", side_effect=AssertionError("no fallback")):
            code, out, err = self.run_cli("watch-usage", "--once")
        self.assertEqual(code, 0, err)
        self.assertIn("7D: 25% (resets in 1d6h), FABLE: 61% (resets in 1d6h)", out)
        self.assertIn("sent", out)
        self.assertEqual([m["label"] for m in self.rendered[-1]["usage"]], ["7D", "FABLE"])

    def test_doctor_reports_usage_cache(self):
        os.environ["MINITOO_USAGE"] = "1"
        with mock.patch.object(usage, "get_token", return_value=None):
            code, out, _ = self.run_cli("doctor", "--no-ping")
            self.assertIn("usage: empty", out)
            usage.get_usage(fetch=lambda: ([{"label": "FABLE", "pct": 52, "reset_at": None}], "usage endpoint"))
            code, out, _ = self.run_cli("doctor", "--no-ping")
            self.assertIn("usage: FABLE: 52% (fetched 0s ago via usage endpoint)", out)
            os.unlink(usage.cache_path())
            usage.get_usage()  # no token: an error and no data
            code, out, _ = self.run_cli("doctor", "--no-ping")
        self.assertIn("[WARN] usage data: no Claude Code OAuth token found", out)


class HookAndStatusTest(CliCase):
    def test_hook_via_main_is_silent(self):
        payload = io.StringIO(json.dumps({"session_id": "z", "hook_event_name": "UserPromptSubmit"}))
        code, out, err = self.run_cli("hook", stdin=payload)
        self.assertEqual((code, out, err), (0, "", ""))
        self.assertEqual(state.read_json(state.session_path("z"))["state"], "working")

    def test_status_reports_without_touching_anything(self):
        now = time.time()
        state.apply_event({"session_id": "old-session", "hook_event_name": "UserPromptSubmit"}, now=now - 20 * 3600)
        self.event("abcdef123456", "Notification", notification_type="permission_prompt")
        code, out, _ = self.run_cli("status")
        self.assertEqual(code, 0)
        self.assertIn("Aggregate: waiting", out)
        self.assertIn('"Permission needed!"', out)
        self.assertIn("STALE", out)
        self.assertIn("nothing sent yet", out)
        self.assertIn("Hooks    : missing", out)
        self.assertTrue(os.path.exists(state.session_path("old-session")))  # status does not clean
        self.assertEqual(self.device_log, [])
        code, out, _ = self.run_cli("status", "--json")
        data = json.loads(out)
        self.assertEqual(data["aggregate"]["state"], "waiting")

    def test_status_shows_signature_and_usage_cache(self):
        self.configure_device()
        os.environ["MINITOO_USAGE"] = "1"
        headers = {"anthropic-ratelimit-unified-5h-utilization": "0.5",
                   "anthropic-ratelimit-unified-5h-reset": str(int(time.time() + 7200))}
        self.event("a", "Stop")
        # the endpoint answers without data: the rate-limit headers fill in
        with mock.patch.object(usage, "fetch_usage_json", return_value={"five_hour": None}), \
                mock.patch.object(usage, "fetch_headers", return_value=headers):
            self.run_cli("sync")
        code, out, _ = self.run_cli("status")
        self.assertIn("5H: 50% (resets in 2h", out)
        self.assertIn("via rate-limit headers (usage endpoint returned no usage data)", out)
        self.assertIn("signature: {", out)
        self.assertIn("screen matches the current state", out)


class ListDevicesTest(CliCase):
    SAMPLE = {"SPBluetoothDataType": [{
        "controller_properties": {"controller_address": "00:11:22:33:44:55"},
        "device_connected": [
            {"Some Mouse": {"device_address": "11:22:33:44:55:66"}},
            {"Divoom MiniToo-Audio": {"device_address": "AA:BB:CC:DD:EE:FF", "device_rssi": -46}},
        ],
        "device_not_connected": [{"Headphones": {"device_address": "12:34:56:78:9A:BC"}}],
    }]}

    def test_parse(self):
        devices = cli.parse_bluetooth(self.SAMPLE)
        self.assertIn(("Divoom MiniToo-Audio", "AA-BB-CC-DD-EE-FF", True), devices)
        self.assertIn(("Headphones", "12-34-56-78-9A-BC", False), devices)
        self.assertEqual(cli.parse_bluetooth({}), [])

    def test_output_marks_minitoo(self):
        with mock.patch.object(cli, "_bluetooth_devices", return_value=cli.parse_bluetooth(self.SAMPLE)):
            code, out, _ = self.run_cli("list-devices")
        lines = out.splitlines()
        self.assertIn("MiniToo", lines[1])
        self.assertIn("<-- MiniToo", lines[1])
        self.assertIn("configure --mac AA-BB-CC-DD-EE-FF", out)


class ListenTest(CliCase):
    KEEPALIVE = bytes.fromhex("010d0004f75511223302445566773b0302")  # synthetic payload
    VOLUME = bytes.fromhex("01060004095508700002")

    def fake_transport(self, calls):
        test = self

        class Transport:
            def connect(self):
                pass

            def run_job(self, packets, expect=None, listen=0.0, on_rx=None, show_keepalives=False):
                calls.append({"packets": list(packets), "listen": listen,
                              "lock_free": sync.lock_free(sync.DEVICE_LOCK),
                              "env": os.environ.get("MINITOO_SEND_CAPTURE")})
                for frame in (test.VOLUME, test.KEEPALIVE, test.KEEPALIVE):
                    on_rx(frame)
                return {"ok": True}

        def factory(transport, mac, channel=1, **options):
            calls.append({"factory": (transport, mac, channel, options)})
            return Transport()

        return factory

    def test_listen_saves_a_masked_capture_and_sends_nothing(self):
        self.configure_device()
        path = os.path.join(self.tmp, "capture.jsonl")
        calls = []
        with mock.patch("minitoo_clawdmeter.transport.make_transport", self.fake_transport(calls)):
            code, out, err = self.run_cli("listen", "--seconds", "5", "-o", path)
        self.assertEqual(code, 0, err)
        transport, mac, _, options = calls[0]["factory"]
        self.assertEqual(options, {"process_retries": 1})  # drops come back to the listen loop
        job = calls[1]
        self.assertEqual(job["packets"], [])
        self.assertAlmostEqual(job["listen"], 5.0, delta=0.5)
        self.assertFalse(job["lock_free"])  # the device lock is held while listening...
        self.assertEqual(job["env"], "1")
        self.assertTrue(sync.lock_free(sync.DEVICE_LOCK))  # ...and released afterwards
        self.assertNotIn("MINITOO_SEND_CAPTURE", os.environ)
        self.assertIn("volume 8 (answer to our probe)", out)
        self.assertEqual(out.count("keepalive 11 22"), 1)  # the repeat is hidden on screen
        self.assertIn("3 frame(s)", out)
        with open(path) as fh:
            records = [json.loads(line) for line in fh]
        self.assertEqual(records[0]["type"], "meta")
        self.assertEqual(records[-1]["type"], "summary")
        self.assertEqual(sum(1 for r in records if r.get("kind") == "frame"), 3)
        with open(path) as fh:
            self.assertNotIn(mac, fh.read())

    def test_listen_needs_a_device_and_sane_seconds(self):
        code, _, err = self.run_cli("listen")
        self.assertEqual(code, 1)
        self.assertIn("no device configured", err)
        self.configure_device()
        for bad in ("0", "-3", str(cli.LISTEN_MAX_S + 1)):
            code, _, _ = self.run_cli("listen", "--seconds", bad)
            self.assertEqual(code, 2, bad)


if __name__ == "__main__":
    unittest.main()
