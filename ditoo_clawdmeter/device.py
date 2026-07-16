"""High-level Ditoo device: composes protocol + transport + renderers."""

from __future__ import annotations

from typing import Optional

from PIL import Image

from . import protocol, render
from .config import load as load_config
from .transport import make_transport


class Ditoo:
    def __init__(self, transport):
        self._t = transport

    @classmethod
    def from_config(cls, cfg: Optional[dict] = None) -> "Ditoo":
        cfg = cfg or load_config()
        transport = make_transport(
            transport=cfg.get("transport", "macos"),
            mac=cfg.get("mac"),
            channel=cfg.get("channel", 1) or 1,
        )
        return cls(transport)

    def connect(self):
        self._t.connect()

    def close(self):
        self._t.close()

    def __enter__(self):
        self.connect()
        return self

    def __exit__(self, *exc):
        self.close()

    # -- primitives --------------------------------------------------------
    def show_image(self, img: Image.Image):
        self._t.send(protocol.build_image_command(img))

    def set_brightness(self, value: int):
        self._t.send(protocol.build_brightness_command(value))

    # -- high level --------------------------------------------------------
    def show_status(self, state: str):
        self.show_image(render.render_status(state))

    def show_gauge(self, percent: float, state: str = "idle"):
        self.show_image(render.render_gauge(percent, state))
