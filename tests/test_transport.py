"""Transport + device tests with a fake helper and a fake device (no hardware).

Run: python3 -m unittest discover -s tests
"""

import json
import os
import socket
import stat
import sys
import tempfile
import textwrap
import time
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
from minitoo_clawdmeter import protocol, transport  # noqa: E402
from minitoo_clawdmeter.device import MiniToo  # noqa: E402

try:
    import PIL  # noqa: F401

    HAVE_PIL = True
except ImportError:  # the device layer itself must not need Pillow to import
    HAVE_PIL = False
needs_pil = unittest.skipUnless(HAVE_PIL, "Pillow not installed")
from minitoo_clawdmeter.transport import (  # noqa: E402
    MacSwiftTransport,
    RfcommTransport,
    TransportError,
    parse_result_line,
)

FAST = dict(
    open_timeout=0.05, attempts=2, retry_pause=0.01, settle=0.01, probe=0.2, gap=0.0, ack_timeout=0.3,
    final_timeout=0.3, response_timeout=0.3, linger=0.0, process_pause=0.01,
    budget_margin=0.5, kill_margin=1.0,
)

ACK = bytes.fromhex("010700048b550001ec0002")
SHOWN = bytes.fromhex("01090004bd5513010500380102")
KEEPALIVE = bytes.fromhex("010d0004f75511223302445566773b0302")  # synthetic payload, 0x02 inside


def volume_frame(level: int) -> bytes:
    body = bytes([0x04, 0x09, 0x55, level])
    length = len(body) + 2
    csum = (length + sum(body)) & 0xFFFF
    return b"\x01" + length.to_bytes(2, "little") + body + csum.to_bytes(2, "little") + b"\x02"


# ---------------------------------------------------------------------------
# fake native helper: a Python script driven by a JSON plan
# ---------------------------------------------------------------------------
FAKE_HELPER = textwrap.dedent('''\
    #!{python}
    import json, os, sys, time
    plan_path = os.environ["FAKE_PLAN"]
    with open(plan_path) as fh:
        plan = json.load(fh)
    runs = plan.setdefault("runs", [])
    step = plan["steps"][min(len(runs), len(plan["steps"]) - 1)]
    job = sys.argv[2]
    data = None if job == "none" else open(job, "rb").read().hex()
    runs.append({{"argv": sys.argv[1:], "job": data}})
    with open(plan_path, "w") as fh:
        json.dump(plan, fh)
    if step.get("hang"):
        time.sleep(600)
    for rx in step.get("rx", []):
        print("RX " + rx, flush=True)
    print(step["result"], flush=True)
    sys.exit(step.get("exit", 0))
''')


class FakeHelperMixin:
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.helper = os.path.join(self.tmp.name, "minitoo_send")
        with open(self.helper, "w") as fh:
            fh.write(FAKE_HELPER.format(python=sys.executable))
        os.chmod(self.helper, os.stat(self.helper).st_mode | stat.S_IEXEC)
        self.plan_path = os.path.join(self.tmp.name, "plan.json")
        os.environ["FAKE_PLAN"] = self.plan_path

    def tearDown(self):
        os.environ.pop("FAKE_PLAN", None)
        self.tmp.cleanup()

    def plan(self, *steps):
        with open(self.plan_path, "w") as fh:
            json.dump({"steps": list(steps)}, fh)

    def runs(self):
        with open(self.plan_path) as fh:
            return json.load(fh).get("runs", [])

    def transport(self, **kw):
        opts = dict(FAST)
        opts.update(kw)
        return MacSwiftTransport("AA:BB:CC:DD:EE:FF", binary=self.helper, **opts)


OK_ANIM = ("RESULT ok=1 code=0 stage=done packets=3 bytes=600 attempts=2 open_ms=2500 mtu=666 sent=3 "
           "announce_ack=1 announce_ms=300 send_ms=400 final_ack=1 final_ms=250 keepalives=1 total_ms=3100")


class ResultLineTest(unittest.TestCase):
    def test_numeric_fields_only(self):
        fields = parse_result_line("RESULT ok=1 code=0 stage=done open_ms=120 response=01060004095508700002")
        self.assertEqual(fields["ok"], 1)
        self.assertEqual(fields["open_ms"], 120)
        self.assertEqual(fields["stage"], "done")
        self.assertEqual(fields["response"], "01060004095508700002")  # digits only, still a str


@unittest.skipIf(sys.platform == "win32", "the fake helper is a #! script")
class MacSwiftTransportTest(FakeHelperMixin, unittest.TestCase):
    def test_success_and_job_file(self):
        self.plan({"result": OK_ANIM, "rx": [ACK.hex(), SHOWN.hex()]})
        packets = protocol.build_animation_packets(b"x" * 300)
        result = self.transport().run_job(packets)
        self.assertTrue(result["ok"])
        self.assertTrue(result["announce_ack"])
        self.assertTrue(result["final_ack"])
        self.assertEqual(result["processes"], 1)
        self.assertEqual(result["open_ms"], 2500)
        self.assertEqual(result["rx"], [ACK.hex(), SHOWN.hex()])
        run = self.runs()[0]
        self.assertEqual(run["argv"][0], "AA-BB-CC-DD-EE-FF")  # MAC normalised to dashes
        self.assertEqual(protocol.decode_job(bytes.fromhex(run["job"])), packets)
        self.assertIn("--timeout", run["argv"])
        self.assertEqual(run["argv"][run["argv"].index("--settle") + 1], "0.01")

    def test_retries_dead_channel_in_new_process(self):
        self.plan(
            {"result": "RESULT ok=0 code=9 stage=open attempts=2 open_ms=2600 error=dead-channel", "exit": 9},
            {"result": OK_ANIM},
        )
        result = self.transport().run_job(protocol.build_animation_packets(b"y" * 10))
        self.assertTrue(result["ok"])
        self.assertEqual(result["processes"], 2)
        self.assertEqual(len(self.runs()), 2)

    def test_permanent_failure_is_not_retried(self):
        self.plan({"result": "RESULT ok=0 code=3 stage=device error=bad-address", "exit": 3})
        with self.assertRaises(TransportError) as ctx:
            self.transport().run_job([protocol.build_volume_query()])
        self.assertEqual(ctx.exception.result["code"], 3)
        self.assertEqual(len(self.runs()), 1)

    def test_gives_up_after_process_retries(self):
        self.plan({"result": "RESULT ok=0 code=9 stage=open attempts=2 error=dead-channel", "exit": 9})
        with self.assertRaises(TransportError) as ctx:
            self.transport(process_retries=3).run_job([protocol.build_volume_query()])
        self.assertEqual(ctx.exception.result["processes"], 3)
        self.assertEqual(ctx.exception.result["stage"], "open")

    def test_unreachable_device_gives_up_early(self):
        self.plan({"result": "RESULT ok=0 code=2 stage=open attempts=2 error=open-failed", "exit": 2})
        with self.assertRaises(TransportError) as ctx:
            self.transport(process_retries=4, open_failed_retries=2).run_job([protocol.build_volume_query()])
        self.assertEqual(ctx.exception.result["processes"], 2)
        self.assertEqual(ctx.exception.result["code"], transport.EXIT_OPEN_FAILED)

    def test_backoff_grows(self):
        opts = dict(transport.DEFAULTS)
        self.assertEqual([transport._backoff(opts, i) for i in (1, 2, 3)], [2.0, 4.0, 8.0])

    def test_stuck_helper_is_killed(self):
        self.plan({"result": "", "hang": True})
        start = time.monotonic()
        with self.assertRaises(TransportError) as ctx:
            self.transport(process_retries=1).run_job([protocol.build_volume_query()])
        self.assertLess(time.monotonic() - start, 15)
        self.assertEqual(ctx.exception.result["code"], transport.EXIT_TIMEOUT)

    def test_query_response_and_empty_job(self):
        self.plan({"result": "RESULT ok=1 code=0 stage=done response=01060004095508700002",
                   "rx": ["01060004095508700002"]})
        t = self.transport()
        result = t.run_job([protocol.build_volume_query()], expect=0x09)
        self.assertEqual(result["response"], "01060004095508700002")
        self.assertIn("--expect", self.runs()[0]["argv"])
        t.run_job([])
        self.assertEqual(self.runs()[1]["argv"][1], "none")

    def test_listen_streams_frames(self):
        self.plan({"result": "RESULT ok=1 code=0 stage=done", "rx": [KEEPALIVE.hex(), volume_frame(3).hex()]})
        seen = []
        self.transport().run_job([], listen=0.1, on_rx=seen.append, show_keepalives=True)
        self.assertEqual(seen, [KEEPALIVE, volume_frame(3)])
        argv = self.runs()[0]["argv"]
        self.assertIn("--listen", argv)
        self.assertIn("--keepalives", argv)

    def test_refuses_forbidden_opcode(self):
        self.plan({"result": OK_ANIM})
        bad = b"\x01\x04\x00\x40\x00\x44\x00\x02"
        with self.assertRaises(TransportError):
            self.transport().run_job([bad])
        self.assertEqual(self.runs(), [])

    def test_missing_binary(self):
        t = MacSwiftTransport("AA-BB-CC-DD-EE-FF", binary=os.path.join(self.tmp.name, "nope"))
        with self.assertRaises(TransportError):
            t.connect()


# ---------------------------------------------------------------------------
# fake RFCOMM socket emulating the MiniToo
# ---------------------------------------------------------------------------
class FakeMiniToo:
    """Answers like the device: volume, announce ack (delayed), 'shown' at the end."""

    def __init__(self, alive=True, accept_announce=True, ack_delay_polls=3, connect_error=None):
        self.alive = alive
        self.accept_announce = accept_announce
        self.ack_delay_polls = ack_delay_polls
        self.connect_error = connect_error
        self.outbox = [KEEPALIVE]
        self.pending_ack = None
        self.expected_total = None
        self.received_chunk_bytes = 0
        self.log = []          # ("tx", packet) / ("rx", frame) in order
        self.buffer = b""
        self.closed = False

    # socket API -----------------------------------------------------------
    def settimeout(self, value):
        self.timeout = value

    def connect(self, addr):
        self.addr = addr
        self.connected_at = time.monotonic()
        if self.connect_error:
            raise OSError(self.connect_error)

    def close(self):
        self.closed = True

    def sendall(self, data):
        if not hasattr(self, "first_write_at"):
            self.first_write_at = time.monotonic()
        self.buffer += data
        frames, self.buffer = protocol.split_frames(self.buffer)
        for packet in frames:
            self.log.append(("tx", packet))
            self._handle(packet)

    def recv(self, n):
        if self.pending_ack is not None:
            self.pending_ack -= 1
            if self.pending_ack <= 0:
                self.pending_ack = None
                self.outbox.append(ACK if self.accept_announce else bytes.fromhex("010700048b550101ed0002"))
        if self.outbox:
            frame = self.outbox.pop(0)
            self.log.append(("rx", frame))
            return frame
        time.sleep(min(getattr(self, "timeout", 0.01), 0.005))
        raise socket.timeout()

    # device behaviour -------------------------------------------------------
    def _handle(self, packet):
        if not self.alive:
            return
        cmd = packet[3]
        if cmd == protocol.CMD_GET_VOLUME:
            self.outbox.append(volume_frame(7))
        elif protocol.is_announce(packet):
            self.expected_total = int.from_bytes(packet[5:9], "little")
            self.pending_ack = self.ack_delay_polls
        elif cmd == protocol.CMD_ANIMATION:
            self.received_chunk_bytes += len(packet) - 14
            if self.received_chunk_bytes >= (self.expected_total or 0):
                self.outbox.append(SHOWN)


class RfcommTransportTest(unittest.TestCase):
    def make(self, *devices, **kw):
        queue = list(devices)
        made = []

        def factory():
            dev = queue.pop(0) if len(queue) > 1 else queue[0]
            made.append(dev)
            return dev

        opts = dict(FAST)
        opts.update(kw)
        return RfcommTransport("AA-BB-CC-DD-EE-FF", socket_factory=factory, **opts), made

    def test_animation_sequence_waits_for_ack(self):
        dev = FakeMiniToo()
        t, _ = self.make(dev)
        payload = protocol.encode_payload([b"j" * 700], 300)
        packets = protocol.build_animation_packets(payload)
        result = t.run_job(packets)
        self.assertTrue(result["ok"])
        self.assertTrue(result["announce_ack"])
        self.assertTrue(result["final_ack"])
        self.assertEqual(result["sent"], len(packets))
        self.assertEqual(dev.addr, ("AA:BB:CC:DD:EE:FF", 1))
        # The first chunk must only be written after the ack was received.
        order = [(kind, frame) for kind, frame in dev.log]
        ack_at = order.index(("rx", ACK))
        first_chunk_at = order.index(("tx", packets[1]))
        self.assertLess(ack_at, first_chunk_at)
        # And the device saw the probe before the announce.
        tx = [frame for kind, frame in order if kind == "tx"]
        self.assertEqual(tx[0], protocol.build_volume_query())
        self.assertEqual(tx[1:], packets)

    def test_settles_before_first_write(self):
        dev = FakeMiniToo()
        t, _ = self.make(dev, settle=0.2)
        t.run_job([protocol.build_volume_query()])
        self.assertGreaterEqual(dev.first_write_at - dev.connected_at, 0.19)

    def test_dead_channel_retried_on_new_connection(self):
        dead, alive = FakeMiniToo(alive=False), FakeMiniToo()
        t, made = self.make(dead, alive)
        result = t.run_job([protocol.build_volume_query()], expect=protocol.CMD_GET_VOLUME)
        self.assertEqual(result["processes"], 2)
        self.assertEqual(result["response"], volume_frame(7).hex())
        self.assertTrue(dead.closed)
        self.assertEqual(made, [dead, alive])

    def test_refused_announce_raises(self):
        t, _ = self.make(FakeMiniToo(accept_announce=False), process_retries=2)
        with self.assertRaises(TransportError) as ctx:
            t.run_job(protocol.build_animation_packets(b"z" * 10))
        self.assertEqual(ctx.exception.result["stage"], "announce")
        self.assertEqual(ctx.exception.result["processes"], 2)

    def test_open_failure(self):
        t, _ = self.make(FakeMiniToo(connect_error="Host is down"), process_retries=3, attempts=2)
        with self.assertRaises(TransportError) as ctx:
            t.run_job([protocol.build_volume_query()])
        self.assertEqual(ctx.exception.result["code"], transport.EXIT_OPEN_FAILED)
        self.assertEqual(ctx.exception.result["processes"], 2)  # open_failed_retries
        self.assertIn("Host is down", ctx.exception.result["error"])

    def test_rejects_forbidden_opcode(self):
        t, made = self.make(FakeMiniToo())
        with self.assertRaises(TransportError):
            t.run_job([b"\x01\x04\x00\xad\x00\xb1\x00\x02"])
        self.assertEqual(made, [])


# ---------------------------------------------------------------------------
# MiniToo device API (contract used by the app/view layers)
# ---------------------------------------------------------------------------
class RecordingTransport:
    def __init__(self, response=None):
        self.jobs = []
        self.response = response

    def connect(self):
        pass

    def close(self):
        pass

    def run_job(self, packets, expect=None, **kw):
        self.jobs.append((list(packets), expect))
        return {"ok": True, "code": 0, "elapsed_s": 1.5, "announce_ack": True, "final_ack": True,
                "response": self.response, "rx": []}


class MiniTooTest(unittest.TestCase):
    @needs_pil
    def test_show_frames_encodes_payload(self):
        from PIL import Image

        rec = RecordingTransport()
        frames = [Image.new("RGB", (160, 128), c) for c in ((255, 0, 0), (0, 0, 255))]
        with MiniToo(rec) as dev:
            info = dev.show_frames(frames, frame_ms=250)
        for key in ("payload_bytes", "packets", "elapsed_s", "announce_ack", "final_ack"):
            self.assertIn(key, info)
        packets, expect = rec.jobs[0]
        self.assertIsNone(expect)
        self.assertEqual(info["packets"], len(packets))
        self.assertTrue(protocol.is_announce(packets[0]))
        payload = b"".join(p[11:-3] for p in packets[1:])
        self.assertEqual(len(payload), info["payload_bytes"])
        self.assertEqual(payload[:6], bytes.fromhex("23 02 00fa 08 0a".replace(" ", "")))
        self.assertEqual(payload[6], 0x01)
        jpeg_len = int.from_bytes(payload[7:11], "big")
        self.assertEqual(payload[11:13], b"\xff\xd8")
        self.assertEqual(payload[11 + jpeg_len], 0x01)  # marker of the second frame

    def test_show_frames_validates_count(self):
        with self.assertRaises(ValueError):
            MiniToo(RecordingTransport()).show_frames([])

    def test_brightness_and_volume(self):
        rec = RecordingTransport(response=volume_frame(12).hex())
        dev = MiniToo(rec)
        self.assertIsNone(dev.set_brightness(40))
        self.assertEqual(rec.jobs[0][0], [protocol.build_brightness_command(40)])
        self.assertEqual(dev.get_volume(), 12)
        self.assertEqual(rec.jobs[1], ([protocol.build_volume_query()], protocol.CMD_GET_VOLUME))

    def test_from_config(self):
        dev = MiniToo.from_config({"transport": "macos", "mac": "AA:BB:CC:DD:EE:FF", "channel": None})
        self.assertIsInstance(dev.transport, MacSwiftTransport)
        self.assertEqual(dev.transport.mac, "AA-BB-CC-DD-EE-FF")
        self.assertEqual(dev.transport.channel, 1)
        dev = MiniToo.from_config({"transport": "rfcomm", "mac": "AA-BB-CC-DD-EE-FF", "channel": 1})
        self.assertIsInstance(dev.transport, RfcommTransport)
        with self.assertRaises(TransportError):
            MiniToo.from_config({"transport": "macos", "mac": None})


if __name__ == "__main__":
    unittest.main()
