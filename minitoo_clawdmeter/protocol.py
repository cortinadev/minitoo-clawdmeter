"""Divoom MiniToo Bluetooth SPP protocol (byte building/parsing only).

Every message, in both directions, uses the classic Divoom framing (the
framing/checksum scheme is the one implemented by the MIT-licensed hass-divoom
project, https://github.com/d03n3rfr1tz3/hass-divoom, Copyright (c) 2020 Dirk
Sarodnick):

    0x01 | <len_lo> <len_hi> | <cmd> <args...> | <csum_lo> <csum_hi> | 0x02

    len      = len(args) + 3           (cmd byte + the two checksum bytes)
    checksum = (len_lo + len_hi + cmd + sum(args)) & 0xFFFF, little-endian

No byte escaping is used. Device -> host responses carry 0x04 in the cmd slot:

    01 <len_le16> 04 <cmd_echo> 55 <data...> <csum_le16> 02

and the device emits an unsolicited keepalive (cmd_echo 0xF7) every few
seconds, which callers should ignore.

Live image/animation upload (opcode 0x8B, verified on a MiniToo, fw 2.4.0):

1. announce:  cmd 0x8B, body ``00 <total_len_le32>``
2. the device answers ``04 8B 55 00 ..`` (it "requests" the data)
3. chunks:    cmd 0x8B, body ``01 <total_len_le32> <index_le16> <data>`` with
   exactly 256 data bytes per chunk except the last one (the firmware places
   chunk *i* at offset i*256)
4. the device answers ``04 BD 55 ..`` once the animation is shown

The uploaded payload is ``23 <n_frames> <ms_per_frame_be16> 08 0A`` followed by
``01 <jpeg_len_be32> <jpeg>`` per frame. ``08 0A`` is the screen size in
16-pixel cells (8 rows x 10 columns = 128x160 px); putting pixel sizes there
leaves the screen black. Frames are 160x128 baseline JPEGs.
"""

from __future__ import annotations

from typing import Iterable, List, Optional, Sequence, Tuple

# Screen geometry.
WIDTH = 160
HEIGHT = 128
CELL = 16
GRID_ROWS = HEIGHT // CELL  # 8
GRID_COLS = WIDTH // CELL   # 10

# Opcodes we use.
CMD_GET_VOLUME = 0x09   # read-only query, answered with 04 09 55 <level>
CMD_BRIGHTNESS = 0x32   # one byte, 0-100
CMD_ANIMATION = 0x8B    # live image/animation upload (announce + chunks)

# Device -> host.
RESP_MARKER = 0x04
RESP_OK = 0x55
RESP_KEEPALIVE = 0xF7
RESP_SHOWN = 0xBD       # sent after an uploaded animation is displayed

# Opcodes that lock the device up until it is power-cycled by hand ("sleep"
# family). build_command() refuses them and so does the native helper.
FORBIDDEN_OPCODES = frozenset({0x40, 0xA3, 0xA4, 0xAD, 0xAE})

CHUNK_SIZE = 256
PAYLOAD_MAGIC = 0x23
FRAME_MARKER = 0x01
ANNOUNCE = 0x00
CHUNK = 0x01

JPEG_QUALITY = 85  # the setting verified on the device; keep baseline JPEG


# ---------------------------------------------------------------------------
# framing
# ---------------------------------------------------------------------------
def checksum(length: int, command: int, args: Iterable[int]) -> int:
    return ((length & 0xFF) + (length >> 8) + command + sum(args)) & 0xFFFF


def build_command(command: int, args: Iterable[int] = b"") -> bytes:
    """Build a full on-wire message for ``command`` with ``args``."""
    command &= 0xFF
    if command in FORBIDDEN_OPCODES:
        raise ValueError(f"opcode 0x{command:02x} is blocked: it hangs the MiniToo")
    body = bytes(args)
    length = len(body) + 3
    if length > 0xFFFF:
        raise ValueError("message too long")
    csum = checksum(length, command, body)
    return (
        b"\x01"
        + length.to_bytes(2, "little")
        + bytes([command])
        + body
        + csum.to_bytes(2, "little")
        + b"\x02"
    )


def packet_command(packet: bytes) -> int:
    """Opcode of a host -> device message built by build_command()."""
    return packet[3]


def is_announce(packet: bytes) -> bool:
    return len(packet) > 4 and packet[3] == CMD_ANIMATION and packet[4] == ANNOUNCE


# ---------------------------------------------------------------------------
# simple commands
# ---------------------------------------------------------------------------
def build_brightness_command(value: int) -> bytes:
    value = max(0, min(100, int(value)))
    return build_command(CMD_BRIGHTNESS, [value])


def build_volume_query() -> bytes:
    return build_command(CMD_GET_VOLUME)


# ---------------------------------------------------------------------------
# animation payload + 0x8B upload
# ---------------------------------------------------------------------------
def encode_jpeg(img, quality: int = JPEG_QUALITY) -> bytes:
    """Encode a PIL image as a 160x128 baseline JPEG (Pillow defaults)."""
    import io

    from PIL import Image

    frame = img.convert("RGB")
    if frame.size != (WIDTH, HEIGHT):
        frame = frame.resize((WIDTH, HEIGHT), getattr(Image, "Resampling", Image).NEAREST)
    buf = io.BytesIO()
    frame.save(buf, "JPEG", quality=quality)
    return buf.getvalue()


def encode_payload(jpegs: Sequence[bytes], frame_ms: int) -> bytes:
    """Build the 0x23 animation payload from already-encoded JPEG frames."""
    if not 1 <= len(jpegs) <= 255:
        raise ValueError("an animation needs 1..255 frames")
    frame_ms = max(0, min(0xFFFF, int(frame_ms)))
    out = bytearray([PAYLOAD_MAGIC, len(jpegs)])
    out += frame_ms.to_bytes(2, "big")
    out += bytes([GRID_ROWS, GRID_COLS])
    for jpeg in jpegs:
        out.append(FRAME_MARKER)
        out += len(jpeg).to_bytes(4, "big")
        out += jpeg
    return bytes(out)


def build_announce(total_len: int) -> bytes:
    return build_command(CMD_ANIMATION, bytes([ANNOUNCE]) + total_len.to_bytes(4, "little"))


def build_chunks(payload: bytes) -> List[bytes]:
    total = len(payload).to_bytes(4, "little")
    packets = []
    for index, start in enumerate(range(0, len(payload), CHUNK_SIZE)):
        body = bytes([CHUNK]) + total + index.to_bytes(2, "little") + payload[start:start + CHUNK_SIZE]
        packets.append(build_command(CMD_ANIMATION, body))
    return packets


def build_animation_packets(payload: bytes) -> List[bytes]:
    """Announce + 256-byte chunks for an encoded payload."""
    if not payload:
        raise ValueError("empty payload")
    return [build_announce(len(payload))] + build_chunks(payload)


# ---------------------------------------------------------------------------
# job files for the native helper
# ---------------------------------------------------------------------------
def encode_job(packets: Iterable[bytes]) -> bytes:
    """Serialise packets as ``<len_le16><packet>`` records (helper job file)."""
    out = bytearray()
    for packet in packets:
        if len(packet) > 0xFFFF:
            raise ValueError("packet too long for a job record")
        out += len(packet).to_bytes(2, "little") + packet
    return bytes(out)


def decode_job(data: bytes) -> List[bytes]:
    packets = []
    i = 0
    while i < len(data):
        if i + 2 > len(data):
            raise ValueError("truncated job record header")
        n = int.from_bytes(data[i:i + 2], "little")
        if i + 2 + n > len(data):
            raise ValueError("truncated job record")
        packets.append(bytes(data[i + 2:i + 2 + n]))
        i += 2 + n
    return packets


# ---------------------------------------------------------------------------
# device -> host parsing
# ---------------------------------------------------------------------------
def split_frames(buffer: bytes) -> Tuple[List[bytes], bytes]:
    """Split a receive buffer into complete frames; returns (frames, rest).

    Frames are delimited by their length field (payload bytes may contain 0x02),
    garbage before a start byte is dropped.
    """
    buf = bytes(buffer)
    frames: List[bytes] = []
    while buf:
        start = buf.find(b"\x01")
        if start < 0:
            return frames, b""
        buf = buf[start:]
        if len(buf) < 3:
            break
        length = int.from_bytes(buf[1:3], "little")
        total = length + 4
        if length < 3 or total > 4096:
            buf = buf[1:]
            continue
        if len(buf) < total:
            break
        if buf[total - 1] != 0x02:
            buf = buf[1:]
            continue
        frames.append(buf[:total])
        buf = buf[total:]
    return frames, buf


def parse_response(frame: bytes) -> Optional[Tuple[int, int, bytes]]:
    """``(cmd_echo, status, data)`` for a device response frame, else None."""
    if len(frame) < 9 or frame[0] != 0x01 or frame[-1] != 0x02 or frame[3] != RESP_MARKER:
        return None
    length = int.from_bytes(frame[1:3], "little")
    if length + 4 != len(frame):
        return None
    return frame[4], frame[5], bytes(frame[6:length + 1])
