"""Passive capture (events.py): labelling, change detection, output, listen loop.

Synthetic frames only, no hardware. Run: python3 -m unittest discover -s tests
"""

import io
import json
import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
from minitoo_clawdmeter import events, protocol  # noqa: E402
from minitoo_clawdmeter.transport import TransportError  # noqa: E402


def h(text: str) -> bytes:
    return bytes.fromhex(text.replace(" ", ""))


def response(cmd: int, data: bytes = b"", status: int = 0x55) -> bytes:
    """A device -> host frame 01 <len> 04 <cmd> <status> <data> <csum> 02."""
    body = bytes([0x04, cmd, status]) + bytes(data)
    length = len(body) + 2
    csum = ((length & 0xFF) + (length >> 8) + sum(body)) & 0xFFFF
    return b"\x01" + length.to_bytes(2, "little") + body + csum.to_bytes(2, "little") + b"\x02"


# Frames as a MiniToo (fw 2.4.0) sends them. The keepalive's 8-byte payload is a
# synthetic stand-in (with a 0x02 inside): the real one looks device-specific.
KEEPALIVE = h("01 0d 00 04 f7 55 11 22 33 02 44 55 66 77 3b 03 02")
VOLUME_8 = h("01 06 00 04 09 55 08 70 00 02")
ANNOUNCE_ACK = h("01 07 00 04 8b 55 00 01 ec 00 02")
SHOWN = h("01 09 00 04 bd 55 13 01 05 00 38 01 02")

FAKE_MAC = "A1-B2-C3-D4-E5-F6"


class Clock:
    """Fake monotonic + wall clock; sleep() advances it."""

    def __init__(self):
        self.t = 1000.0
        self.slept = []

    def mono(self):
        return self.t

    def wall(self):
        return 1_800_000_000.0 + self.t

    def sleep(self, seconds):
        self.slept.append(seconds)
        self.t += seconds


class DescribeTest(unittest.TestCase):
    def test_real_frames_have_valid_checksums(self):
        for frame in (KEEPALIVE, VOLUME_8, ANNOUNCE_ACK, SHOWN, protocol.build_volume_query()):
            self.assertTrue(events.checksum_ok(frame), frame.hex(" "))
        self.assertEqual(response(0x09, b"\x08"), VOLUME_8)  # the test builder matches the device

    def test_keepalive(self):
        info = events.describe(KEEPALIVE)
        self.assertEqual(info["category"], events.KEEPALIVE)
        self.assertEqual(info["key"], "keepalive")
        self.assertEqual(info["cmd"], 0xF7)
        self.assertEqual(info["data"], h("11 22 33 02 44 55 66 77"))
        self.assertFalse(info["alert"])

    def test_known_responses(self):
        cases = [
            (VOLUME_8, 0x09, "volume 8"),
            (ANNOUNCE_ACK, 0x8B, "asks for the data"),
            (SHOWN, 0xBD, "animation shown"),
            (response(0x0B, b"\x00"), 0x0B, "play status 0 (paused)"),
            (response(0x13, b"\x00"), 0x13, "working mode 0 (Bluetooth)"),
            (response(0x32, b"\x32"), 0x32, "brightness 50 applied"),
            (response(0x71, h("03 01 01 00")), 0x71, "tool view countdown"),
            (response(0xBD, h("28 04 aa bb cc dd")), 0xBD, "asks for a file"),
        ]
        for frame, cmd, text in cases:
            info = events.describe(frame)
            self.assertEqual(info["category"], events.KNOWN, frame.hex(" "))
            self.assertEqual(info["cmd"], cmd)
            self.assertIn(text, info["label"])
            self.assertIsNone(info["key"])

    def test_json_messages(self):
        periodic = events.describe(response(0x01, b'{"Command":"Tomato/FocusAction","FocusTime":25}'))
        self.assertEqual(periodic["category"], events.BROADCAST)
        self.assertEqual(periodic["key"], "json:Tomato/FocusAction")
        self.assertIn('Tomato/FocusAction {"FocusTime":25}', periodic["label"])
        other = events.describe(response(0x01, b'{"Command":"Channel/Something","Index":2}'))
        self.assertEqual(other["category"], events.KNOWN)
        self.assertIsNone(other["key"])
        self.assertIn("Channel/Something", other["label"])
        broken = events.describe(response(0x01, b"\xff\x00not json"))
        self.assertEqual(broken["category"], events.UNKNOWN)

    def test_unknown_opcode_and_extended_subcommand(self):
        info = events.describe(response(0x45, b"\x01\x02"))
        self.assertEqual((info["category"], info["cmd"]), (events.UNKNOWN, 0x45))
        self.assertIn("01 02", info["label"])
        info = events.describe(response(0xBD, h("2a 01")))
        self.assertEqual(info["category"], events.UNKNOWN)
        self.assertIn("sub 0x2a", info["label"])

    def test_alerts(self):
        self.assertTrue(events.describe(response(0x09, b"\x08", status=0x00))["alert"])
        bad = bytearray(VOLUME_8)
        bad[-3] ^= 0xFF
        info = events.describe(bytes(bad))
        self.assertTrue(info["alert"])
        self.assertIn("BAD CHECKSUM", info["label"])
        sleep_scene = events.describe(h("01 0f 00 04 a2 55 0a 01 00 00 00 32 00 b1 00 00 f8 01 02"))
        self.assertTrue(sleep_scene["alert"])
        self.assertIn("SLEEP-SCENE", sleep_scene["label"])

    def test_non_response_frame_and_unframed_bytes(self):
        echo = events.describe(protocol.build_volume_query())  # a command, not a 04 response
        self.assertEqual((echo["category"], echo["cmd"]), (events.UNKNOWN, 0x09))
        garbage = events.describe(h("00 13 ff"))
        self.assertEqual(garbage["category"], events.UNFRAMED)
        self.assertIsNone(garbage["cmd"])
        truncated = events.describe(VOLUME_8[:-1])
        self.assertEqual(truncated["category"], events.UNFRAMED)


class CaptureTest(unittest.TestCase):
    def make(self, **kw):
        self.clock = Clock()
        self.lines = []
        self.out = io.StringIO()
        kw.setdefault("out", self.out)
        return events.Capture(echo=self.lines.append, wall=self.clock.wall, mono=self.clock.mono,
                              mac=FAKE_MAC, seconds=30, **kw)

    def test_repeated_keepalive_hidden_changed_one_flagged(self):
        cap = self.make()
        cap.begin_segment(30)
        first = cap.frame(KEEPALIVE)
        same = cap.frame(KEEPALIVE)
        changed_frame = response(0xF7, h("11 22 33 02 00 00 00 00"))
        changed = cap.frame(changed_frame)
        self.assertIn("(first)", first["label"])
        self.assertFalse(first["notable"])
        self.assertTrue(same["hidden"])
        self.assertFalse(same["notable"])
        self.assertTrue(changed["notable"])
        self.assertIn("CHANGED (was 11 22 33 02 44 55 66 77)", changed["label"])
        shown = [line for line in self.lines if "keepalive" in line]
        self.assertEqual(len(shown), 2)  # the repeat is left out of the console...
        self.assertEqual(self.out.getvalue().count("| 01 0d 00 04 f7"), 3)  # ...not out of the file
        self.assertTrue(any(line.split()[2] == "*" for line in shown if "CHANGED" in line))

    def test_idle_capture_has_nothing_worth_a_look(self):
        # Replay of a real 30 s idle capture (MiniToo fw 2.4.0, showing our
        # scene, nobody touching it): the probe answer, then one constant
        # keepalive about every 2 s.
        cap = self.make()
        cap.begin_segment(30)
        start = self.clock.t
        times = [3.301, 3.302, 4.765, 6.773, 8.773, 10.766, 12.754, 14.75, 16.753, 18.758, 20.763,
                 22.809, 24.768, 26.757, 28.813, 30.753, 32.756]
        for i, at in enumerate(times):
            self.clock.t = start + at
            cap.frame(VOLUME_8 if i == 0 else KEEPALIVE)
        summary = cap.finish()
        self.assertEqual(summary["notable"], 0)
        self.assertEqual(summary["by_opcode"], {"09": 1, "f7": 16})
        self.assertLess(summary["keepalive_interval_s"]["max"], events.KEEPALIVE_GAP_S)
        self.assertEqual(len(self.lines), 3)  # connect, probe answer, first keepalive

    def test_keepalive_after_a_silence_is_flagged(self):
        cap = self.make()
        cap.begin_segment(30)
        cap.frame(KEEPALIVE)
        self.clock.t += 2.0
        self.assertFalse(cap.frame(KEEPALIVE)["notable"])
        self.clock.t += 7.5
        late = cap.frame(KEEPALIVE)
        self.assertTrue(late["notable"])
        self.assertFalse(late["hidden"])
        self.assertIn("after a 7.5s silence", late["label"])
        # Not across a reconnection: the gap there is the reconnect itself.
        cap.begin_segment(10)
        self.clock.t += 20.0
        self.assertFalse(cap.frame(KEEPALIVE)["notable"])

    def test_show_all_prints_repeats(self):
        cap = self.make(show_all=True)
        cap.frame(KEEPALIVE)
        cap.frame(KEEPALIVE)
        self.assertEqual(len([line for line in self.lines if "keepalive" in line]), 2)

    def test_periodic_json_repeat_is_hidden_but_other_repeats_are_not(self):
        cap = self.make()
        tomato = response(0x01, b'{"Command":"Tomato/FocusAction","FocusTime":25}')
        unknown = response(0x45, b"\x01")
        for frame in (tomato, tomato, unknown, unknown):
            cap.frame(frame)
        self.assertEqual([e.get("hidden") for e in cap.entries], [False, True, False, False])
        self.assertEqual([e["notable"] for e in cap.entries], [False, False, True, True])

    def test_volume_probe_answer_then_unsolicited_and_changes(self):
        cap = self.make()
        cap.begin_segment(30)
        probe = cap.frame(VOLUME_8)
        again = cap.frame(VOLUME_8)
        louder = cap.frame(response(0x09, b"\x09"))
        self.assertIn("answer to our probe", probe["label"])
        self.assertFalse(probe["notable"])
        self.assertIn("UNSOLICITED", again["label"])
        self.assertTrue(again["notable"])
        self.assertIn("CHANGED (was 8)", louder["label"])
        # A new connection sends a new probe: its answer is expected again.
        cap.begin_segment(20)
        reprobe = cap.frame(response(0x09, b"\x09"))
        self.assertIn("answer to our probe", reprobe["label"])
        self.assertFalse(reprobe["notable"])

    def test_mac_is_redacted_everywhere(self):
        mac = bytes.fromhex(FAKE_MAC.replace("-", ""))
        cap = self.make(fmt="jsonl")
        cap.frame(response(0x2B, mac))
        cap.frame(response(0x2C, mac[::-1]))
        cap.frame(response(0x01, ('{"Command":"X/Y","Mac":"%s"}' % FAKE_MAC.replace("-", ":")).encode()))
        cap.frame(response(0x01, ('{"Command":"X/Y","Mac":"%s"}' % FAKE_MAC.lower()).encode()))
        cap.finish()
        written = self.out.getvalue() + "\n".join(self.lines)
        for form in (mac.hex(" "), mac[::-1].hex(" "), mac.hex(), FAKE_MAC, FAKE_MAC.lower(),
                     FAKE_MAC.replace("-", ":"), FAKE_MAC.upper()):
            self.assertNotIn(form, written)
            self.assertNotIn(form.upper(), written)
        self.assertIn("xx xx xx xx xx xx", written)
        self.assertIn(events.MASKED_MAC, written)

    def test_jsonl_output(self):
        cap = self.make(fmt="jsonl")
        cap.begin_segment(30)
        cap.frame(KEEPALIVE)
        cap.link("lost", "the device closed the channel")
        cap.finish()
        records = [json.loads(line) for line in self.out.getvalue().splitlines()]
        self.assertEqual(records[0]["type"], "meta")
        self.assertEqual(records[0]["device"], events.MASKED_MAC)
        self.assertEqual(records[1]["category"], events.LINK)
        frame = records[2]
        self.assertEqual((frame["kind"], frame["cmd"], frame["category"]), ("frame", 0xF7, events.KEEPALIVE))
        self.assertEqual(frame["hex"], KEEPALIVE.hex(" "))
        self.assertIn("time", frame)
        self.assertTrue(records[3]["notable"])
        self.assertEqual(records[-1]["type"], "summary")
        self.assertEqual(records[-1]["frames"], 1)

    def test_text_output_and_summary(self):
        cap = self.make()
        cap.begin_segment(30)
        for step in (0.0, 2.0, 2.1):
            self.clock.t += step
            cap.frame(KEEPALIVE)
        cap.begin_segment(10)
        self.clock.t += 50.0  # a reconnect gap is not a keepalive interval
        cap.frame(KEEPALIVE)
        summary = cap.finish()
        self.assertEqual(summary["frames"], 4)
        self.assertEqual(summary["connections"], 2)
        self.assertEqual(summary["by_opcode"], {"f7": 4})
        self.assertEqual(summary["keepalive_interval_s"], {"n": 2, "mean": 2.05, "min": 2.0, "max": 2.1})
        text = self.out.getvalue()
        self.assertTrue(text.startswith("# tool: minitoo-clawdmeter listen"))
        self.assertIn("# device: %s" % events.MASKED_MAC, text)
        self.assertIn("# 4 frame(s)", text)
        lines = events.format_summary(summary)
        self.assertIn("keepalive every 2.05s", lines[-1])


class FakeTransport:
    """Plays a script of connections; never talks to a device."""

    def __init__(self, clock, script):
        self.clock, self.script, self.calls = clock, list(script), []

    def run_job(self, packets, expect=None, listen=0.0, on_rx=None, show_keepalives=False):
        self.calls.append({"packets": list(packets), "expect": expect, "listen": listen,
                           "keepalives": show_keepalives, "env": os.environ.get(events.CAPTURE_ENV)})
        step = self.script.pop(0) if self.script else {"error": {"stage": "open", "code": 2,
                                                                  "error": "open-failed"}, "takes": 5}
        for frame in step.get("rx", []):
            on_rx(frame)
        self.clock.t += step.get("takes", listen)
        if "error" in step:
            raise TransportError("job failed", step["error"])
        return {"ok": True}


class ListenLoopTest(unittest.TestCase):
    def run_listen(self, script, seconds=30.0):
        self.clock = Clock()
        self.capture = events.Capture(echo=None, wall=self.clock.wall, mono=self.clock.mono)
        self.transport = FakeTransport(self.clock, script)
        events.listen(self.transport, self.capture, seconds, sleep=self.clock.sleep, mono=self.clock.mono)
        return [e for e in self.capture.entries if e["kind"] == "link"]

    def test_one_quiet_connection_sends_nothing(self):
        links = self.run_listen([{"rx": [VOLUME_8, KEEPALIVE]}])
        self.assertEqual(len(self.transport.calls), 1)
        call = self.transport.calls[0]
        self.assertEqual(call["packets"], [])          # nothing but the transport's own probe
        self.assertIsNone(call["expect"])
        self.assertTrue(call["keepalives"])
        self.assertEqual(call["listen"], 30.0)
        self.assertEqual([e["event"] for e in links], ["connect", "end"])
        self.assertFalse(any(e["notable"] for e in links))
        self.assertEqual(self.clock.slept, [])

    def test_reconnects_after_the_device_closes_the_channel(self):
        dropped = {"stage": "listen", "code": 5, "error": "closed-during-listen"}
        links = self.run_listen([{"rx": [VOLUME_8, KEEPALIVE], "takes": 10, "error": dropped}, {}])
        self.assertEqual([e["event"] for e in links], ["connect", "lost", "connect", "end"])
        lost = links[1]
        self.assertTrue(lost["notable"])
        self.assertIn("the device closed the channel", lost["label"])
        self.assertTrue(links[2]["notable"])  # a reconnection deserves a look
        self.assertEqual(self.clock.slept, [events.RECONNECT_PAUSE_S])
        self.assertAlmostEqual(self.transport.calls[1]["listen"], 30.0 - 10 - events.RECONNECT_PAUSE_S)
        self.assertTrue(all(call["packets"] == [] for call in self.transport.calls))

    def test_open_failures_back_off_until_time_runs_out(self):
        links = self.run_listen([], seconds=40.0)
        events_seen = [e["event"] for e in links]
        self.assertEqual(events_seen[-1], "end")
        self.assertIn("failed", events_seen)
        self.assertEqual(self.clock.slept, [2.0, 4.0, 8.0])
        self.assertLessEqual(self.clock.t - 1000.0, 40.0 + 5)

    def test_capture_env_only_during_the_run(self):
        os.environ.pop(events.CAPTURE_ENV, None)
        with events.capture_env():
            self.run_listen([{}])
        self.assertEqual(self.transport.calls[0]["env"], "1")
        self.assertNotIn(events.CAPTURE_ENV, os.environ)
        os.environ[events.CAPTURE_ENV] = "0"
        try:
            with events.capture_env():
                self.assertEqual(os.environ[events.CAPTURE_ENV], "1")
            self.assertEqual(os.environ[events.CAPTURE_ENV], "0")
        finally:
            os.environ.pop(events.CAPTURE_ENV, None)


if __name__ == "__main__":
    unittest.main()
