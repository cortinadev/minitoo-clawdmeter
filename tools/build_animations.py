#!/usr/bin/env python3
"""Extract Clawd animations from a LOCAL copy of Clawdmeter's splash_animations.h.

The Clawd art is Anthropic's and Clawdmeter ships without a licence, so no
animation data derived from it is committed to this repository. This tool
converts a copy you already have on disk into a local data file that git
ignores; the renderer uses it when present and otherwise falls back to the
small static sprites bundled in minitoo_clawdmeter/creatures.py.

Usage:
    python3 tools/build_animations.py /path/to/firmware/src/splash_animations.h [-o OUT]

Default output: minitoo_clawdmeter/clawd_animations.json (git-ignored).

Input format understood (current Clawdmeter firmware): per animation a
``static const uint16_t splash_<id>_palette[16]`` (RGB565, index 0 =
background), ``static const uint8_t splash_<id>_frames[N]`` (frame_count x
w*h palette indices, each frame a bounding-box crop of a shared 55x37 stage)
and ``static const uint16_t splash_<id>_holds[frame_count]`` (ms per frame),
tied together by rows of the ``splash_anims[]`` table:

    {"name", "category", w, h, ox, oy, frame_count, loop_start, loop_end,
     palette_count, splash_<id>_palette, splash_<id>_frames, splash_<id>_holds},

Output JSON:
    {"version": 1, "stage": [55, 37], "animations": {name: {
        "w", "h", "ox", "oy", "loop": [start, end], "holds": [...],
        "palette": [[r, g, b], ...], "frames": [base64(w*h bytes), ...]}}}
"""

from __future__ import annotations

import argparse
import base64
import json
import os
import re
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DEFAULT_OUT = os.path.join(ROOT, "minitoo_clawdmeter", "clawd_animations.json")
STAGE = (55, 37)

_ARRAY_RE = re.compile(
    r"static\s+const\s+uint(?:8|16)_t\s+(splash_\w+?)_(palette|frames|holds)\s*\[[^\]]*\]\s*=\s*\{(.*?)\};",
    re.DOTALL,
)
_ROW_RE = re.compile(
    r'\{\s*"([^"]+)"\s*,\s*"([^"]*)"\s*,'      # name, category
    r"\s*(\d+)\s*,\s*(\d+)\s*,"               # w, h
    r"\s*(\d+)\s*,\s*(\d+)\s*,"               # ox, oy
    r"\s*(\d+)\s*,\s*(\d+)\s*,\s*(\d+)\s*,"   # frame_count, loop_start, loop_end
    r"\s*(\d+)\s*,"                           # palette_count
    r"\s*(splash_\w+?)_palette\s*,\s*(splash_\w+?)_frames\s*,\s*(splash_\w+?)_holds\s*\}"
)


def rgb565(value: int):
    r = (value >> 11) & 0x1F
    g = (value >> 5) & 0x3F
    b = value & 0x1F
    return [round(r * 255 / 31), round(g * 255 / 63), round(b * 255 / 31)]


def _numbers(text: str):
    return [int(tok, 0) for tok in re.split(r"[\s,]+", text.strip()) if tok]


def parse(text: str) -> dict:
    arrays = {}
    for match in _ARRAY_RE.finditer(text):
        arrays[(match.group(1), match.group(2))] = _numbers(match.group(3))

    animations = {}
    for row in _ROW_RE.finditer(text):
        name, category = row.group(1), row.group(2)
        w, h, ox, oy, count, loop_start, loop_end, pal_count = (int(row.group(i)) for i in range(3, 11))
        prefix = row.group(11)
        palette = arrays.get((prefix, "palette"))
        cells = arrays.get((prefix, "frames"))
        holds = arrays.get((prefix, "holds"))
        if palette is None or cells is None or holds is None:
            raise ValueError(f"arrays for {name!r} ({prefix}) not found")
        if len(cells) != count * w * h:
            raise ValueError(f"{name!r}: {len(cells)} cells, expected {count}x{w}x{h}")
        if len(holds) != count:
            raise ValueError(f"{name!r}: {len(holds)} holds for {count} frames")
        size = w * h
        animations[name] = {
            "category": category,
            "w": w, "h": h, "ox": ox, "oy": oy,
            "loop": [loop_start, loop_end],
            "holds": holds,
            "palette": [rgb565(v) for v in palette[:max(pal_count, 1)]],
            "frames": [
                base64.b64encode(bytes(cells[i * size:(i + 1) * size])).decode("ascii")
                for i in range(count)
            ],
        }
    if not animations:
        raise ValueError("no splash_anims[] rows found -- unexpected file format")
    return {"version": 1, "stage": list(STAGE), "animations": animations}


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("header", help="path to a local splash_animations.h")
    ap.add_argument("-o", "--output", default=DEFAULT_OUT)
    args = ap.parse_args(argv)

    if not os.path.exists(args.header):
        sys.exit(f"not found: {args.header}")
    with open(args.header, encoding="utf-8", errors="replace") as fh:
        data = parse(fh.read())
    os.makedirs(os.path.dirname(os.path.abspath(args.output)), exist_ok=True)
    with open(args.output, "w") as fh:
        json.dump(data, fh, separators=(",", ":"))
    names = ", ".join(sorted(data["animations"]))
    print(f"wrote {args.output} ({len(data['animations'])} animations: {names})")


if __name__ == "__main__":
    main()
