#!/usr/bin/env python3
"""Regenerate the preview images of the MiniToo screens.

    python3 previews/make_previews.py

* ``previews/states.png``: every state with the static sprites bundled in the
  repository (the fallback a fresh clone shows). This one is committed.
* ``previews/local/``: the same states plus variants using the local Clawd
  animation file, if present (a contact sheet and one GIF per scene). This
  folder is git-ignored because it contains the Clawd animation art.

Each tile shows the frames as the device gets them (after JPEG encoding),
with the frame count, interval and payload size underneath.
"""

from __future__ import annotations

import io
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))

from PIL import Image, ImageDraw  # noqa: E402

from minitoo_clawdmeter import animations, font, render  # noqa: E402
from minitoo_clawdmeter.protocol import HEIGHT, WIDTH, encode_jpeg  # noqa: E402

def meters(*items):
    """("7D", 44, 3240), ... -> the scene's usage list."""
    return [{"label": label, "pct": pct, "reset_min": reset} for label, pct, reset in items]


def together(usage):
    """Mark the meters as resetting together (one shared countdown), as
    sync.quantize_usage marks a live pair; render only obeys the mark."""
    return [dict(m, shared_reset=True) for m in usage]


USAGE = together(meters(("7D", 44, 3240), ("FABLE", 52, 3240)))

STATE_SCENES = [
    ("working", {"state": "working", "counts": {"working": 2, "waiting": 0, "idle": 1}, "usage": USAGE}),
    ("waiting", {"state": "waiting", "counts": {"working": 1, "waiting": 1, "idle": 0},
                 "attention": "Permission needed!", "usage": USAGE}),
    ("idle", {"state": "idle", "counts": {"working": 0, "waiting": 0, "idle": 2},
              "usage": together(meters(("7D", 63, 1080), ("FABLE", 81, 1080)))}),
    ("sleep", {"state": "sleep", "counts": {"working": 0, "waiting": 0, "idle": 0},
               "usage": together(meters(("7D", 35, 8460), ("FABLE", 0, 8460)))}),
    ("error", {"state": "error", "counts": {"working": 0, "waiting": 0, "idle": 1}, "usage": USAGE}),
]

VARIANTS = [
    ("high-usage", {"state": "working", "counts": {"working": 1},
                    "usage": together(meters(("7D", 77, 600), ("FABLE", 93, 600)))}),
    ("no-usage", {"state": "working", "counts": {"working": 1}, "usage": None}),
    ("week-only", {"state": "idle", "counts": {"idle": 1}, "usage": meters(("7D", 54, 2880))}),
    ("model-only", {"state": "idle", "counts": {"idle": 1}, "usage": meters(("FABLE", 100, 6600))}),
    ("three-meters", {"state": "working", "counts": {"working": 1},
                      "usage": meters(("5H", 91, 25), ("7D", 44, 3240), ("FABLE", 52, 3240))}),
    ("session-and-week", {"state": "idle", "counts": {"idle": 1},
                          "usage": meters(("5H", 63, 135), ("7D", 18, 4560))}),
    ("many-sessions", {"state": "working", "counts": {"working": 3, "waiting": 2, "idle": 12}, "usage": USAGE}),
    ("attention-default", {"state": "waiting", "counts": {"waiting": 1}, "attention": None, "usage": USAGE}),
    ("attention-question", {"state": "waiting", "counts": {"waiting": 2}, "attention": "Question for you",
                            "usage": USAGE}),
    ("attention-generic", {"state": "waiting", "counts": {"waiting": 1}, "attention": "Needs attention",
                           "usage": None}),
    ("attention-mcp", {"state": "waiting", "counts": {"waiting": 1, "working": 2}, "attention": "MCP request!",
                       "usage": meters(("7D", 12, 9000))}),
    ("sleep-no-usage", {"state": "sleep", "usage": None}),
]

TILE_SCALE = 2
GAP = 8
CAPTION_H = 22


def _jpeg_roundtrip(frame):
    return Image.open(io.BytesIO(encode_jpeg(frame))).convert("RGB")


def contact_sheet(scenes, path, max_frames=4):
    rows = []
    for name, scene in scenes:
        frames, ms = render.render_scene(scene)
        size = render.payload_size(scene)
        rows.append((name, [_jpeg_roundtrip(f) for f in frames], ms, size))
    cols = min(max_frames, max(len(r[1]) for r in rows))
    tile_w, tile_h = WIDTH * TILE_SCALE, HEIGHT * TILE_SCALE
    sheet = Image.new("RGB", (GAP + cols * (tile_w + GAP), GAP + len(rows) * (tile_h + CAPTION_H + GAP)), (28, 28, 32))
    draw = ImageDraw.Draw(sheet)
    for r, (name, frames, ms, size) in enumerate(rows):
        y = GAP + r * (tile_h + CAPTION_H + GAP)
        for c, frame in enumerate(frames[:cols]):
            x = GAP + c * (tile_w + GAP)
            sheet.paste(frame.resize((tile_w, tile_h), getattr(Image, "Resampling", Image).NEAREST), (x, y))
        n = len(frames)
        timing = f"{n} FRAMES {ms}MS" if n > 1 else "STILL"
        caption = f"{name.upper()}  {timing}  {size / 1024:.1f}KB"
        if n > cols:
            caption += f"  (FIRST {cols} SHOWN)"
        font.draw_text(draw, (GAP, y + tile_h + 6), font.normalize(caption), (200, 200, 200), 2)
    sheet.save(path)
    return path


def main():
    # Committed sheet: the static sprites only.
    animations.use_file("")
    out = contact_sheet(STATE_SCENES, os.path.join(HERE, "states.png"))
    print("wrote", out)

    animations.use_file()
    if not animations.available():
        print("no local animation file; skipping previews/local/")
        return
    local = os.path.join(HERE, "local")
    os.makedirs(local, exist_ok=True)
    print("wrote", contact_sheet(STATE_SCENES, os.path.join(local, "states.png")))
    print("wrote", contact_sheet(VARIANTS, os.path.join(local, "variants.png")))
    for name, scene in STATE_SCENES + VARIANTS:
        path = render.save_preview(scene, os.path.join(local, f"{name}.gif"), scale=3, jpeg=True)
        print("wrote", path)


if __name__ == "__main__":
    main()
