"""Cross-check our standalone protocol against the original hass-divoom code.

Requires the hass-divoom repo checkout path in HASS_DIVOOM_PATH (points at the
`custom_components/divoom/devices` dir). If it's not available the cross-check
tests are skipped and only the self-consistency checks run.
"""

import os
import sys
import tempfile

from PIL import Image

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from ditoo_clawdmeter import protocol  # noqa: E402


def _sample_image():
    img = Image.new("RGBA", (16, 16), (0, 0, 0, 255))
    for i in range(16):
        img.putpixel((i, i), (255, 0, 0, 255))
        img.putpixel((15 - i, i), (0, 128, 255, 255))
    img.putpixel((8, 8), (0, 255, 0, 255))
    return img


def _reference_bytes(img):
    """Reconstruct the on-wire bytes using the original hass-divoom code."""
    ref_path = os.environ.get("HASS_DIVOOM_PATH")
    if not ref_path or not os.path.isdir(ref_path):
        return None
    sys.path.insert(0, ref_path)
    try:
        from divoom import Divoom
    except Exception:
        return None

    class _Ref(Divoom):
        def __init__(self):
            self.type = "Ditoo"
            self.screensize = 16
            self.chunksize = 200
            self.colorpalette = None
            Divoom.__init__(self, None, "11:22:33:44:55:66", 1, False, None)

    ref = _Ref()
    with tempfile.NamedTemporaryFile(suffix=".png", delete=False) as fh:
        img.save(fh.name)
        path = fh.name
    try:
        frames, count = ref.process_image(path)
        assert count == 1, "sample must be a single frame"
        pair = frames[-1]
        frame = ref.make_framepart(pair[1], -1, pair[0])
        # replicate send_command("set image", frame) framing without a socket
        length = len(frame) + 3
        payload = list(length.to_bytes(2, "little")) + [ref.COMMANDS["set image"]] + list(frame)
        return bytes(ref.make_message(payload))
    finally:
        os.unlink(path)


def test_image_matches_reference():
    img = _sample_image()
    ours = protocol.build_image_command(img)
    ref = _reference_bytes(img)
    if ref is None:
        print("SKIP reference cross-check (HASS_DIVOOM_PATH not set)")
        return
    assert ours == ref, (
        "byte mismatch!\n ours=%s\n ref =%s" % (ours.hex(" "), ref.hex(" "))
    )
    print("OK image bytes match reference (%d bytes)" % len(ours))


def test_message_framing():
    msg = protocol.build_command(0x74, [50])
    assert msg[0] == 0x01 and msg[-1] == 0x02
    # length byte = args(1) + 3 = 4
    assert msg[1] == 0x04 and msg[2] == 0x00
    assert msg[3] == 0x74 and msg[4] == 50
    print("OK framing self-check")


if __name__ == "__main__":
    test_message_framing()
    test_image_matches_reference()
    print("done")
