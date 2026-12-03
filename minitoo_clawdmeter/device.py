"""High-level Divoom MiniToo device: frames in, protocol packets out.

    from minitoo_clawdmeter.device import MiniToo

    with MiniToo.from_config() as dev:
        info = dev.show_frames([img_a, img_b], frame_ms=400)   # 160x128 PIL images
        dev.get_volume()

Every call is one self-contained Bluetooth job (open, send, close) run by the
transport; there is no connection kept between calls, so ``connect()`` only
checks that the transport is usable. All failures raise
``transport.TransportError`` and every step is bounded by timeouts.

Pillow is only imported when frames are encoded (protocol.encode_jpeg).
"""

from __future__ import annotations

import time
from typing import Optional, Sequence

from . import protocol
from .transport import TransportError, make_transport

MAX_FRAMES = 255  # the payload stores the frame count in one byte


class MiniToo:
    def __init__(self, transport):
        self._t = transport

    @classmethod
    def from_config(cls, cfg: Optional[dict] = None) -> "MiniToo":
        from .config import default_transport, load as load_config

        if cfg is None:
            cfg = load_config()
        transport = make_transport(
            transport=cfg.get("transport") or default_transport(),
            mac=cfg.get("mac"),
            channel=cfg.get("channel") or 1,
        )
        return cls(transport)

    @property
    def transport(self):
        return self._t

    def connect(self):
        self._t.connect()

    def close(self):
        self._t.close()

    def __enter__(self):
        self.connect()
        return self

    def __exit__(self, *exc):
        self.close()

    # -- display -----------------------------------------------------------
    def show_frames(self, frames: Sequence, frame_ms: int = 500) -> dict:
        """Encode 1..N 160x128 images as JPEG and show them (1 = still image).

        Returns the transport result plus ``payload_bytes``, ``packets``,
        ``frames``, ``frame_ms`` and ``encode_s``.
        """
        frames = list(frames)
        if not 1 <= len(frames) <= MAX_FRAMES:
            raise ValueError(f"show_frames needs 1..{MAX_FRAMES} frames, got {len(frames)}")
        t0 = time.monotonic()
        jpegs = [protocol.encode_jpeg(frame) for frame in frames]
        payload = protocol.encode_payload(jpegs, frame_ms)
        packets = protocol.build_animation_packets(payload)
        encode_s = time.monotonic() - t0
        result = self._t.run_job(packets)
        result.update(
            payload_bytes=len(payload),
            packets=len(packets),
            frames=len(frames),
            frame_ms=int(frame_ms),
            encode_s=round(encode_s, 3),
        )
        return result

    # -- simple commands ---------------------------------------------------
    def set_brightness(self, value: int) -> None:
        self._t.run_job([protocol.build_brightness_command(value)])

    def get_volume(self) -> Optional[int]:
        """Read-only volume query (0x09); None if the answer carries no level."""
        result = self._t.run_job([protocol.build_volume_query()], expect=protocol.CMD_GET_VOLUME)
        frame = bytes.fromhex(result["response"]) if result.get("response") else b""
        parsed = protocol.parse_response(frame) if frame else None
        if not parsed or parsed[1] != protocol.RESP_OK or not parsed[2]:
            return None
        return parsed[2][0]

    def ping(self) -> dict:
        """Open + liveness probe + close, nothing else (diagnostics)."""
        return self._t.run_job([])


__all__ = ["MiniToo", "TransportError"]
