"""16x16 pixel-art renderers for the Ditoo: usage gauge + status icons.

Everything returns a PIL RGBA Image of size 16x16. A tiny hand-rolled 3x5
bitmap font is used because TrueType fonts are unreadable at this size.
"""

from __future__ import annotations

from typing import Dict, List, Tuple

from PIL import Image

SIZE = 16
Color = Tuple[int, int, int]

# ---------------------------------------------------------------------------
# palette
# ---------------------------------------------------------------------------
BLACK: Color = (0, 0, 0)
WHITE: Color = (235, 235, 235)
GREEN: Color = (40, 210, 90)
YELLOW: Color = (240, 190, 40)
ORANGE: Color = (245, 130, 30)
RED: Color = (235, 55, 55)
BLUE: Color = (60, 140, 240)
DIM: Color = (60, 60, 60)

# ---------------------------------------------------------------------------
# 3x5 font
# ---------------------------------------------------------------------------
_FONT_3x5: Dict[str, List[str]] = {
    "0": ["###", "# #", "# #", "# #", "###"],
    "1": [" # ", "## ", " # ", " # ", "###"],
    "2": ["###", "  #", "###", "#  ", "###"],
    "3": ["###", "  #", "###", "  #", "###"],
    "4": ["# #", "# #", "###", "  #", "  #"],
    "5": ["###", "#  ", "###", "  #", "###"],
    "6": ["###", "#  ", "###", "# #", "###"],
    "7": ["###", "  #", "  #", "  #", "  #"],
    "8": ["###", "# #", "###", "# #", "###"],
    "9": ["###", "# #", "###", "  #", "###"],
    "%": ["# #", "  #", " # ", "#  ", "# #"],
    "?": ["###", "  #", " ##", "   ", " # "],
    "!": [" # ", " # ", " # ", "   ", " # "],
    "z": ["   ", "###", " ##", "## ", "###"],
    " ": ["   ", "   ", "   ", "   ", "   "],
}


def _set(px, x: int, y: int, color: Color):
    if 0 <= x < SIZE and 0 <= y < SIZE:
        px[x, y] = color + (255,)


def _draw_glyph(px, glyph: List[str], ox: int, oy: int, color: Color, scale: int = 1):
    for gy, row in enumerate(glyph):
        for gx, ch in enumerate(row):
            if ch != " ":
                for sy in range(scale):
                    for sx in range(scale):
                        _set(px, ox + gx * scale + sx, oy + gy * scale + sy, color)


def _text_width(text: str, scale: int = 1) -> int:
    if not text:
        return 0
    return (len(text) * 4 - 1) * scale  # 3px glyph + 1px gap, no trailing gap


def _draw_text(px, text: str, ox: int, oy: int, color: Color, scale: int = 1):
    x = ox
    for ch in text:
        glyph = _FONT_3x5.get(ch, _FONT_3x5[" "])
        _draw_glyph(px, glyph, x, oy, color, scale)
        x += 4 * scale


def _new() -> Image.Image:
    return Image.new("RGBA", (SIZE, SIZE), BLACK + (255,))


def _border(px, color: Color):
    for i in range(SIZE):
        _set(px, i, 0, color)
        _set(px, i, SIZE - 1, color)
        _set(px, 0, i, color)
        _set(px, SIZE - 1, i, color)


# ---------------------------------------------------------------------------
# gauge
# ---------------------------------------------------------------------------
def gauge_color(percent: float) -> Color:
    if percent >= 90:
        return RED
    if percent >= 75:
        return ORANGE
    if percent >= 50:
        return YELLOW
    return GREEN


def _mini_clawd(target: int = 13, state: str = "idle"):
    """A small bounding-box-cropped orange Clawd, from an authentic frame.

    Native bbox is ~15x13. Nearest-neighbour downscaling below that loses
    detail unevenly by target size (verified empirically against the "idle"
    frame): eyes disappear entirely at target<=10, and the 4 separate leg
    columns collapse into 2 at target 11-12. target=13 is the smallest size
    that keeps both eyes and all 4 legs intact -- don't go smaller without
    re-checking both.
    """
    from .creatures import CREATURES

    data = CREATURES.get(state, CREATURES["idle"])
    pal, px = data["palette"], data["pixels"]
    im = Image.new("RGBA", (SIZE, SIZE), (0, 0, 0, 0))
    p = im.load()
    for i, idx in enumerate(px):
        if idx:
            p[i % SIZE, i // SIZE] = tuple(pal[idx]) + (255,)
    im = im.crop(im.getbbox())
    if im.size == (target, target):
        return im
    return im.resize((target, target), Image.Resampling.NEAREST)


def _ring_perimeter():
    """16x16 border pixels, clockwise starting at top-centre."""
    pts = []
    for x in range(SIZE):
        pts.append((x, 0))
    for y in range(1, SIZE):
        pts.append((SIZE - 1, y))
    for x in range(SIZE - 2, -1, -1):
        pts.append((x, SIZE - 1))
    for y in range(SIZE - 2, 0, -1):
        pts.append((0, y))
    start = SIZE // 2
    return pts[start:] + pts[:start]


def render_gauge(percent: float, state: str = "idle") -> Image.Image:
    """Design A: a centred Clawd mascot with a colored progress RING around
    the border showing utilization (fills clockwise from the top, threshold
    colored green->yellow->orange->red).
    """
    percent = max(0.0, min(100.0, float(percent)))
    color = gauge_color(percent)

    img = _new()
    px = img.load()

    peri = _ring_perimeter()
    n = len(peri)
    fill = int(round(n * percent / 100.0))
    if 0 < percent and fill == 0:
        fill = 1  # always show at least one lit pixel for non-zero usage
    for i, (x, y) in enumerate(peri):
        _set(px, x, y, color if i < fill else DIM)

    state = _STATE_ALIASES.get((state or "idle").lower(), "idle")
    # 14 leaves an even (16-14=2) margin -> splits 1px/1px, truly centered
    # (13 left a 3px remainder that had to go entirely on one side).
    mascot = _mini_clawd(14, state)
    offset = (SIZE - mascot.width) // 2
    img.alpha_composite(mascot, (offset, offset))
    return img


# ---------------------------------------------------------------------------
# status -- authentic 'Clawd' creature frames (see creatures.py)
# ---------------------------------------------------------------------------
from .creatures import CREATURES  # noqa: E402

# aliases -> creature state names
_STATE_ALIASES = {
    "working": "working", "busy": "working", "run": "working",
    "running": "working", "thinking": "working", "coding": "working",
    "waiting": "waiting", "input": "waiting", "notify": "waiting",
    "notification": "waiting", "attention": "waiting", "surprise": "waiting",
    "idle": "idle", "done": "idle", "stop": "idle", "stopped": "idle", "ready": "idle",
    "sleep": "sleep", "chilling": "sleep", "sleeping": "sleep", "zzz": "sleep",
    "error": "error", "fail": "error", "failed": "error",
}


def _creature_image(state: str) -> Image.Image:
    data = CREATURES[state]
    palette = data["palette"]
    pixels = data["pixels"]
    img = _new()
    px = img.load()
    for i, idx in enumerate(pixels):
        if idx:  # 0 = background (stays black/off)
            px[i % SIZE, i // SIZE] = tuple(palette[idx]) + (255,)
    return img


def render_status(state: str) -> Image.Image:
    """Render a named status state as a 16x16 Clawd frame."""
    key = (state or "").lower()
    if key in ("off", "blank", "clear"):
        return _new()  # all black -> screen off
    resolved = _STATE_ALIASES.get(key, "idle")
    return _creature_image(resolved)


STATES = ["working", "waiting", "idle", "sleep", "error", "off"]


def scale_up(img: Image.Image, factor: int = 16) -> Image.Image:
    """Nearest-neighbour upscale for previews."""
    return img.resize((SIZE * factor, SIZE * factor), Image.Resampling.NEAREST)
