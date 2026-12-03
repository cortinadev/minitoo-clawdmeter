"""Protocol byte-level tests (no hardware). Run: python3 -m unittest discover -s tests"""

import io
import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
from minitoo_clawdmeter import protocol  # noqa: E402

try:
    import PIL  # noqa: F401

    HAVE_PIL = True
except ImportError:  # the device layer itself must not need Pillow to import
    HAVE_PIL = False
needs_pil = unittest.skipUnless(HAVE_PIL, "Pillow not installed")


def h(text: str) -> bytes:
    return bytes.fromhex(text.replace(" ", ""))


class FramingTest(unittest.TestCase):
    def test_volume_query_vector(self):
        self.assertEqual(protocol.build_volume_query(), h("01 03 00 09 0c 00 02"))

    def test_brightness_vector(self):
        self.assertEqual(protocol.build_brightness_command(50), h("01 04 00 32 32 68 00 02"))

    def test_brightness_is_clamped(self):
        self.assertEqual(protocol.build_brightness_command(150)[4], 100)
        self.assertEqual(protocol.build_brightness_command(-3)[4], 0)

    def test_announce_verified_on_device(self):
        # Exact bytes the MiniToo (fw 2.4.0) acknowledged with 04 8b 55 00 01
        # for an 8315-byte payload.
        self.assertEqual(protocol.build_announce(8315), h("01 08 00 8b 00 7b 20 00 00 2e 01 02"))

    def test_announce_11937(self):
        # A third-party capture note gives "01 08 00 8b 00 a1 2e 00 00 ae 01 02"
        # for this length, but "ae 01" is not the checksum of those bytes:
        # 08+00+8b+00+a1+2e+00+00 = 0x0162. The checksum rule itself is the
        # one the device accepted above, so the correct frame ends 62 01 02.
        self.assertEqual(protocol.build_announce(11937), h("01 08 00 8b 00 a1 2e 00 00 62 01 02"))
        self.assertEqual(sum(h("08 00 8b 00 a1 2e 00 00")), 0x0162)

    def test_checksum_wraps_to_16_bits(self):
        msg = protocol.build_command(protocol.CMD_ANIMATION, b"\xff" * 300)
        length = 300 + 3
        expected = ((length & 0xFF) + (length >> 8) + protocol.CMD_ANIMATION + 300 * 0xFF) & 0xFFFF
        self.assertGreater(300 * 0xFF, 0xFFFF)
        self.assertEqual(len(msg), 300 + 7)
        self.assertEqual(int.from_bytes(msg[-3:-1], "little"), expected)
        self.assertEqual(msg[0], 0x01)
        self.assertEqual(msg[-1], 0x02)

    def test_forbidden_opcodes_are_refused(self):
        for opcode in (0x40, 0xA3, 0xA4, 0xAD, 0xAE):
            with self.assertRaises(ValueError):
                protocol.build_command(opcode, b"\x00")


class AnimationTest(unittest.TestCase):
    def test_payload_header_and_frames(self):
        payload = protocol.encode_payload([b"abc", b"de"], 400)
        self.assertEqual(
            payload,
            h("23 02 0190 08 0a") + h("01 00000003") + b"abc" + h("01 00000002") + b"de",
        )

    def test_payload_single_frame(self):
        payload = protocol.encode_payload([b"\xff\xd8xyz"], 0)
        self.assertEqual(payload[:6], h("23 01 0000 08 0a"))

    def test_payload_validation(self):
        with self.assertRaises(ValueError):
            protocol.encode_payload([], 100)
        with self.assertRaises(ValueError):
            protocol.encode_payload([b"x"] * 256, 100)
        self.assertEqual(protocol.encode_payload([b"x"], 70000)[2:4], h("ffff"))

    def _check_chunks(self, payload: bytes):
        chunks = protocol.build_chunks(payload)
        total = len(payload).to_bytes(4, "little")
        rebuilt = bytearray()
        for index, packet in enumerate(chunks):
            body = packet[4:-3]
            self.assertEqual(packet[3], protocol.CMD_ANIMATION)
            self.assertEqual(int.from_bytes(packet[1:3], "little"), len(body) + 3)
            self.assertEqual(body[0], 0x01)
            self.assertEqual(body[1:5], total)
            self.assertEqual(int.from_bytes(body[5:7], "little"), index)
            data = body[7:]
            if index < len(chunks) - 1:
                self.assertEqual(len(data), 256)
            else:
                self.assertTrue(1 <= len(data) <= 256)
            rebuilt += data
        self.assertEqual(bytes(rebuilt), payload)
        return chunks

    def test_chunking_256(self):
        payload = bytes(range(256)) * 3 + b"tail" * 58  # 1000 bytes
        chunks = self._check_chunks(payload)
        self.assertEqual(len(chunks), 4)
        self.assertEqual(len(chunks[-1]) - 14, 1000 - 768)
        self.assertEqual(len(chunks[0]), 270)  # 256 data + 14 bytes overhead

    def test_chunking_exact_multiple(self):
        self.assertEqual(len(self._check_chunks(b"\x02" * 512)), 2)

    def test_animation_packets(self):
        payload = protocol.encode_payload([b"j" * 600], 500)
        packets = protocol.build_animation_packets(payload)
        self.assertEqual(packets[0], protocol.build_announce(len(payload)))
        self.assertTrue(protocol.is_announce(packets[0]))
        self.assertFalse(any(protocol.is_announce(p) for p in packets[1:]))
        self.assertEqual(len(packets), 1 + (len(payload) + 255) // 256)

    @needs_pil
    def test_encode_jpeg_is_baseline_160x128(self):
        from PIL import Image

        img = Image.new("RGB", (160, 128), (222, 117, 82))
        jpeg = protocol.encode_jpeg(img)
        self.assertEqual(jpeg[:2], b"\xff\xd8")
        self.assertIn(b"\xff\xc0", jpeg)      # SOF0 = baseline
        self.assertNotIn(b"\xff\xc2", jpeg)   # SOF2 = progressive
        self.assertEqual(Image.open(io.BytesIO(jpeg)).size, (160, 128))

    @needs_pil
    def test_encode_jpeg_resizes_other_sizes(self):
        from PIL import Image

        jpeg = protocol.encode_jpeg(Image.new("RGBA", (16, 16), (1, 2, 3, 255)))
        self.assertEqual(Image.open(io.BytesIO(jpeg)).size, (160, 128))


class JobFileTest(unittest.TestCase):
    def test_roundtrip(self):
        packets = [protocol.build_volume_query(), protocol.build_brightness_command(10), b"\x01" * 300]
        job = protocol.encode_job(packets)
        self.assertEqual(job[:2], (7).to_bytes(2, "little"))
        self.assertEqual(protocol.decode_job(job), packets)

    def test_truncated(self):
        job = protocol.encode_job([protocol.build_volume_query()])
        with self.assertRaises(ValueError):
            protocol.decode_job(job[:-1])
        with self.assertRaises(ValueError):
            protocol.decode_job(job + b"\x05")


class ResponseParsingTest(unittest.TestCase):
    VOLUME = h("01 06 00 04 09 55 08 70 00 02")
    ANNOUNCE_ACK = h("01 07 00 04 8b 55 00 01 ec 00 02")
    SHOWN = h("01 09 00 04 bd 55 13 01 05 00 38 01 02")
    KEEPALIVE = h("01 0d 00 04 f7 55 11 22 33 02 44 55 66 77 3b 03 02")  # synthetic payload, 0x02 inside

    def test_parse_known_responses(self):
        self.assertEqual(protocol.parse_response(self.VOLUME), (0x09, 0x55, b"\x08"))
        self.assertEqual(protocol.parse_response(self.ANNOUNCE_ACK), (0x8B, 0x55, b"\x00\x01"))
        self.assertEqual(protocol.parse_response(self.SHOWN), (0xBD, 0x55, h("13 01 05 00")))
        self.assertEqual(protocol.parse_response(self.KEEPALIVE)[0], protocol.RESP_KEEPALIVE)
        self.assertIsNone(protocol.parse_response(protocol.build_volume_query()))  # host->device echo

    def test_split_frames_by_length(self):
        stream = b"\x00\x13" + self.KEEPALIVE + self.ANNOUNCE_ACK + self.SHOWN[:5]
        frames, rest = protocol.split_frames(stream)
        self.assertEqual(frames, [self.KEEPALIVE, self.ANNOUNCE_ACK])
        self.assertEqual(rest, self.SHOWN[:5])
        frames, rest = protocol.split_frames(rest + self.SHOWN[5:] + self.VOLUME)
        self.assertEqual(frames, [self.SHOWN, self.VOLUME])
        self.assertEqual(rest, b"")

    def test_split_frames_resyncs_on_garbage(self):
        frames, _ = protocol.split_frames(h("01 ff ff 99") + self.VOLUME)
        self.assertEqual(frames, [self.VOLUME])


if __name__ == "__main__":
    unittest.main()
