"""Screens for the MiniToo's 160x128 TFT.

One *scene* (a flat dict, see :func:`render_scene`) becomes 1..N RGB frames
plus a single per-frame interval; the device plays them in a loop until the
next upload. Every state change re-sends the whole animation, so the layout is
tuned to keep the JPEG payload small:

* pure black background, flat colours, no anti-aliasing;
* bars and colour blocks sit on the 8x8 JPEG grid (an aligned flat block
  costs almost nothing, a misaligned edge costs hundreds of bytes);
* text uses the bitmap font in :mod:`font` at integer scales, in white or
  grey (saturated thin text smears under 4:2:0 chroma subsampling);
* only Clawd moves, and animations are cut to short loops.

Layouts (y ranges in px):

* normal (working / idle / sleep / error): Clawd at 4x in 8..71, session
  counts (coloured square + number per state) in a column at x>=128, then
  the meters. Two meters sit side by side (label + %, bar, reset countdown);
  one meter takes a full-width row; with no usage numbers Clawd moves down
  and a status word fills the bottom instead of empty bars.
* attention (waiting): an amber banner (0..63) with the attention message
  as large as it fits, Clawd pointing below it, session counts beside him.
  No usage numbers there: the alert owns the screen until it is answered.

Clawd comes from :mod:`animations`: the local animation file when present,
the static sprites of :mod:`creatures` otherwise. Per state (file / fallback):

========  =====================================  ===========================
working   "laptop" loop, 3 frames (typing)       still sprite at the laptop
waiting   "pointing" frames 13 and 15, 200 ms    sprite hopping, 300 ms
idle      rest pose breathing (squash), 900 ms   same with the 16x16 sprite
sleep     eyes shut + drifting z's, 1200 ms      same
error     rest pose turned red + "!", still      red sprite + "!", still
========  =====================================  ===========================
"""

from __future__ import annotations

import math
import os
from typing import Callable, Dict, List, Optional, Sequence, Tuple

from PIL import Image, ImageDraw

from . import animations, font

_NEAREST = getattr(Image, "Resampling", Image).NEAREST
from .protocol import HEIGHT, WIDTH, encode_jpeg, encode_payload

STATES = ["working", "waiting", "idle", "sleep", "error"]
ANIMATION_MODES = ("all", "attention", "off")

# Payload budget for an animated scene (bytes on the wire). Scenes above it
# are thinned out frame by frame; a still frame is always allowed.
BUDGET = 15000
STATIC_MS = 1000
MAX_FRAMES = 255

Color = Tuple[int, int, int]

# ---------------------------------------------------------------------------
# palette
# ---------------------------------------------------------------------------
BG: Color = (0, 0, 0)
TEXT: Color = (240, 240, 240)
SOFT: Color = (175, 175, 175)
DIM: Color = (115, 115, 115)
TRACK: Color = (44, 44, 44)

GREEN: Color = (52, 199, 89)
AMBER: Color = (242, 186, 44)
ORANGE: Color = (245, 128, 36)
RED: Color = (232, 58, 58)

STATE_COLORS: Dict[str, Color] = {
    "working": (222, 117, 82),   # Clawd's coral: busy
    "waiting": (250, 204, 48),   # yellow: needs you
    "idle": (104, 132, 186),     # slate blue: resting
}
ALERT_BG: Color = (250, 186, 40)
ALERT_FG: Color = (0, 0, 0)
ZZZ: Color = (136, 156, 214)

# Status word shown under Clawd when there are no usage numbers to draw.
STATE_WORDS = {"working": "WORKING", "idle": "IDLE", "sleep": "SLEEPING", "error": "ERROR", "waiting": "WAITING"}
DEFAULT_ATTENTION = "Waiting for you!"


def gauge_color(percent: float) -> Color:
    """Threshold colour of a usage bar: <50 green, <75 amber, <90 orange, else red."""
    if percent >= 90:
        return RED
    if percent >= 75:
        return ORANGE
    if percent >= 50:
        return AMBER
    return GREEN


def format_reset(minutes: Optional[float]) -> Optional[str]:
    """Countdown text: ``45m``, ``2h15`` / ``2h``, ``3d6h`` / ``3d``."""
    if minutes is None:
        return None
    m = max(0, int(math.ceil(minutes)))
    if m < 60:
        return f"{m}m"
    if m < 24 * 60:
        h, r = divmod(m, 60)
        return f"{h}h{r:02d}" if r else f"{h}h"
    d, r = divmod(m, 24 * 60)
    h = r // 60
    return f"{d}d{h}h" if h else f"{d}d"


# ---------------------------------------------------------------------------
# scene normalisation
# ---------------------------------------------------------------------------
def _number(value) -> Optional[float]:
    if value is None or isinstance(value, bool):
        return None
    try:
        num = float(value)
    except (TypeError, ValueError):
        return None
    return num if math.isfinite(num) else None


class _Meter:
    def __init__(self, label: str, pct: float, reset: Optional[str]):
        self.label = label
        self.pct = max(0, min(999, int(round(pct))))
        self.reset = reset

    @property
    def color(self) -> Color:
        return gauge_color(self.pct)


class _Scene:
    def __init__(self, raw: Optional[dict]):
        raw = raw if isinstance(raw, dict) else {}
        state = str(raw.get("state") or "idle").strip().lower()
        self.state = state if state in STATES else "idle"

        counts = raw.get("counts") if isinstance(raw.get("counts"), dict) else {}
        self.counts: Dict[str, int] = {}
        for key in ("working", "waiting", "idle"):
            n = _number(counts.get(key))
            self.counts[key] = max(0, int(n)) if n is not None else 0

        attention = raw.get("attention")
        attention = font.normalize(attention) if isinstance(attention, str) else ""
        self.attention = attention or font.normalize(DEFAULT_ATTENTION)

        usage = raw.get("usage") if isinstance(raw.get("usage"), dict) else {}
        self.meters: List[_Meter] = []
        for label, pct_key, reset_key in (("5H", "session_pct", "session_reset_min"),
                                          ("7D", "week_pct", "week_reset_min")):
            pct = _number(usage.get(pct_key))
            if pct is not None:
                self.meters.append(_Meter(label, pct, format_reset(_number(usage.get(reset_key)))))

        mode = str(raw.get("animation") or "all").strip().lower()
        self.mode = mode if mode in ANIMATION_MODES else "all"

    @property
    def animated(self) -> bool:
        if self.mode == "off":
            return False
        if self.mode == "attention":
            return self.state == "waiting"
        return True


# ---------------------------------------------------------------------------
# Clawd: which clip for which state
# ---------------------------------------------------------------------------
_REST_SOURCES = ("dancing", "crab walking", "walking", "waving", "jumping", "pointing")
MAX_SCALE = 4

Decor = Callable[[ImageDraw.ImageDraw, Tuple[int, int, int, int], int, int], None]


class _Actor:
    """A clip plus per-frame decoration drawn around it (Zzz, "!")."""

    def __init__(self, clip: animations.Clip, decor: Optional[Decor] = None,
                 phases: int = 1, phase_ms: Optional[int] = None, ms: Optional[int] = None):
        self.clip = clip
        self.decor = decor          # decor(draw, sprite_box, scale, phase)
        self.phases = phases        # decoration-only frames (e.g. Zzz)
        self.phase_ms = phase_ms
        self.ms = ms                # overrides the clip's averaged holds

    @property
    def frame_count(self) -> int:
        return max(len(self.clip.frames), self.phases)

    def interval(self) -> int:
        if len(self.clip.frames) > 1:
            return self.ms or self.clip.interval()
        return self.phase_ms or STATIC_MS

    def still(self) -> "_Actor":
        return _Actor(self.clip.first(), self.decor, 1, None)


def _rest_pose() -> Optional[Image.Image]:
    for name in _REST_SOURCES:
        anim = animations.get(name)
        if anim is not None:
            return anim.frame(0)
    return None


def _zzz(draw, box, scale, phase):
    """Z's drifting up beside Clawd (sleep): one, then two."""
    x0, y0, x1, y1 = box
    x, y = x1 + 2, y0 + 10
    font.draw_text(draw, (x, y), "z", ZZZ, 2)
    if phase:
        font.draw_text(draw, (x + 12, y - 14), "z", ZZZ, 2)


def _error_mark(draw, box, scale, phase):
    """A chunky red "!" beside Clawd."""
    x0, y0, x1, y1 = box
    x = x1 + 4
    x -= x % 2
    font.draw_text(draw, (x, y0 + 2), "!", RED, (4, 4))


def _file_actor(state: str) -> Optional[_Actor]:
    """Clip from the local animation file, or None to use the fallback."""
    if not animations.available():
        return None
    grid = animations.FILE_GRID
    if state == "working":
        clip = animations.clip("laptop")          # typing loop
        return _Actor(clip) if clip else None
    if state == "waiting":
        # Pointing, arm pulled in (13) and stretched out (15): a jab that
        # reads at a distance. At this size the wave looked like an ear, so
        # it is only the backup (hand bent in / swung out).
        for name, idx in (("pointing", [13, 15]), ("waving", [4, 6])):
            clip = animations.clip(name, idx)
            if clip and len(clip.frames) == 2:
                return _Actor(clip, ms=200)
        return None
    rest = _rest_pose()
    if rest is None:
        return None
    if state == "idle":
        # slow breathing: rest pose and a one-cell squash
        clip = animations.make_clip([rest, animations.squash(rest)], [900, 900], "rest+squash", grid)
        return _Actor(clip)
    if state == "sleep":
        sleeper = animations.close_eyes(animations.squash(rest))
        clip = animations.make_clip([sleeper], [1000], "rest asleep", grid)
        return _Actor(clip, decor=_zzz, phases=2, phase_ms=1200)
    if state == "error":
        clip = animations.make_clip([animations.recolor(rest, animations.reddened)], [1000], "rest red", grid)
        return _Actor(clip, decor=_error_mark)
    return None


def _static_actor(state: str) -> _Actor:
    """Fallback: the 16x16 sprites from creatures.py, lightly animated."""
    if state == "sleep":
        # The bundled sleep sprite has no face; a squashed idle sprite with
        # shut eyes matches the animated mode better.
        idle = animations.static_sprite("idle")
        sprite = animations.close_eyes(animations.squash(idle), widen=1)
    else:
        sprite = animations.main_blob(animations.static_sprite(state))
    if state == "waiting":
        return _Actor(animations.make_clip([sprite, animations.shift(sprite, 0, -1)], [300, 300], "static hop"))
    if state == "idle":
        return _Actor(animations.make_clip([sprite, animations.squash(sprite)], [900, 900], "static breathe"))
    clip = animations.make_clip([sprite], [1000], "static")
    if state == "sleep":
        return _Actor(clip, decor=_zzz, phases=2, phase_ms=1200)
    if state == "error":
        return _Actor(clip, decor=_error_mark)
    return _Actor(clip)


def _actor(state: str) -> _Actor:
    return _file_actor(state) or _static_actor(state)


def _scale_for(clip: animations.Clip, zone_w: int, zone_h: int, cap: int = MAX_SCALE) -> int:
    cw, ch = clip.size
    scale = cap
    while scale > 1 and (cw * scale > zone_w or ch * scale > zone_h):
        scale -= 1
    return scale


def _snap(value: int, unit: int, low: int, high: int) -> int:
    """Round ``value`` down to the coarsest grid (8, 4, 2 px) that ``unit``
    allows and that stays within [low, high]; JPEG blocks are 8x8 and chroma
    is subsampled 2x2."""
    for step in (8, 4, 2):
        if step > 2 and unit % 4:
            continue  # art pixels of 6 px etc. can't sit on the block grid
        snapped = value - value % step
        if low <= snapped <= high:
            return snapped
        if low <= snapped + step <= high:
            return snapped + step
    return max(low, min(value, high))


def _place_actor(img: Image.Image, actor: _Actor, frame: int, zone: Tuple[int, int, int, int],
                 cap: int = MAX_SCALE) -> Tuple[int, int, int, int]:
    """Draw Clawd standing on the bottom of ``zone``, centred; returns his box.

    The position is snapped so that the art's own pixels land on the 8x8
    JPEG grid whenever the scale allows it (a big saving per frame).
    """
    x0, y0, x1, y1 = zone
    clip = actor.clip
    scale = _scale_for(clip, x1 - x0, y1 - y0, cap)
    unit = scale * clip.grid
    sprite = clip.frames[frame % len(clip.frames)]
    big = sprite.resize((sprite.width * scale, sprite.height * scale), _NEAREST)
    sx = _snap(x0 + (x1 - x0 - big.width) // 2, unit, x0, x1 - big.width)
    sy = _snap(y1 - big.height, unit, y0, y1 - big.height)
    img.paste(big, (sx, sy), big)
    box = (sx, sy, sx + big.width, sy + big.height)
    if actor.decor is not None:
        actor.decor(ImageDraw.Draw(img), box, scale, frame % max(1, actor.phases))
    return box


# ---------------------------------------------------------------------------
# widgets
# ---------------------------------------------------------------------------
_COUNT_MAX = 99  # two digits fit; more sessions than that still show "99"


def _counts_items(scene: _Scene) -> List[Tuple[Color, int]]:
    return [(STATE_COLORS[k], min(_COUNT_MAX, scene.counts[k]))
            for k in ("working", "waiting", "idle") if scene.counts[k] > 0]


def _draw_counts(draw: ImageDraw.ImageDraw, items, x: int, y: int, step: int = 16) -> None:
    """Coloured square + number per session state, stacked.

    The number starts 8 px after the square so two digits at scale 2 (22 px)
    end at x+29 = 157 for x = 128, clear of the last column (159).
    """
    for i, (color, n) in enumerate(items):
        top = y + i * step
        draw.rectangle([x, top + 4, x + 5, top + 9], fill=color)
        font.draw_text(draw, (x + 8, top), str(min(_COUNT_MAX, n)), SOFT, 2)


def _draw_bar(draw: ImageDraw.ImageDraw, meter: _Meter, x0: int, x1: int, top: int) -> None:
    """8 px bar from x0 to x1 (exclusive); keep top and x0 multiples of 8."""
    draw.rectangle([x0, top, x1 - 1, top + 7], fill=TRACK)
    fill = int(round((x1 - x0) * min(meter.pct, 100) / 100.0))
    if meter.pct > 0:
        fill = max(2, fill)
    fill -= fill % 2
    if fill > 0:
        draw.rectangle([x0, top, x0 + fill - 1, top + 7], fill=meter.color)


def _draw_meter_column(draw: ImageDraw.ImageDraw, meter: _Meter, x0: int, top: int, width: int = 64) -> None:
    """Label + percentage, bar, reset countdown; 46 px tall.

    Every text row starts on a multiple of 8 so it spans two JPEG block rows
    instead of three.
    """
    font.draw_text(draw, (x0, top + 7), meter.label, DIM, 1)
    px = x0 + font.text_width(meter.label, 1) + 4
    font.draw_text(draw, (px, top), f"{meter.pct}%", TEXT, 2)
    _draw_bar(draw, meter, x0, x0 + width, top + 16)
    if meter.reset:
        font.draw_text(draw, (x0, top + 32), meter.reset, SOFT, 2)


def _draw_meter_row(draw: ImageDraw.ImageDraw, meter: _Meter, top: int, x0: int = 8, x1: int = 152) -> None:
    """Label + percentage on the left, reset on the right, bar below; 24 px."""
    font.draw_text(draw, (x0, top + 7), meter.label, DIM, 1)
    px = x0 + font.text_width(meter.label, 1) + 5
    font.draw_text(draw, (px, top), f"{meter.pct}%", TEXT, 2)
    if meter.reset:
        rw = font.text_width(meter.reset, 2)
        font.draw_text(draw, (x1 - rw, top), meter.reset, SOFT, 2)
    _draw_bar(draw, meter, x0, x1, top + 16)


# Lettering options for the attention banner, biggest first: (scale, pitch).
# A pitch that is a multiple of 8 keeps every line on the JPEG block grid.
_BANNER_STYLES = (((3, 3), 24), ((2, 3), 24), ((2, 2), 16), ((1, 1), 8))


def _wrap(words: Sequence[str], scale, max_w: int) -> List[str]:
    lines: List[str] = []
    for word in words:
        if lines and font.text_width(lines[-1] + " " + word, scale) <= max_w:
            lines[-1] += " " + word
        else:
            lines.append(word)
    return lines


def _fit_lines(text: str, max_w: int, max_h: int):
    """Largest lettering that fits ``text`` into the box: (lines, scale, pitch)."""
    words = text.split() or [""]
    for scale, pitch in _BANNER_STYLES:
        line_h = font.text_height(scale)
        max_lines = max(1, (max_h - line_h) // pitch + 1)
        if any(font.text_width(w, scale) > max_w for w in words):
            continue
        lines = _wrap(words, scale, max_w)
        if len(lines) <= max_lines:
            return lines, scale, pitch
    # Last resort: smallest size, hard-wrapped and cut with an ellipsis.
    scale, pitch = _BANNER_STYLES[-1]
    per_line = max(1, (max_w + 1) // (font.GLYPH_W + 1))
    max_lines = max(1, (max_h - font.text_height(scale)) // pitch + 1)
    chunks = [text[i:i + per_line] for i in range(0, len(text), per_line)] or [""]
    if len(chunks) > max_lines:
        chunks = chunks[:max_lines]
        chunks[-1] = chunks[-1][:max(0, per_line - 3)].rstrip() + "..."
    return chunks, scale, pitch


def _draw_block(draw, lines, scale, pitch, box, color) -> None:
    """Centre ``lines`` in ``box``, snapping the first line to the 8 px grid."""
    x0, y0, x1, y1 = box
    line_h = font.text_height(scale)
    total = (len(lines) - 1) * pitch + line_h
    y = y0 + (y1 - y0 - total) // 2
    snapped = int(round(y / 8.0)) * 8
    if snapped >= y0 and snapped + total <= y1:
        y = snapped
    for line in lines:
        w = font.text_width(line, scale)
        x = x0 + (x1 - x0 - w) // 2
        font.draw_text(draw, (x - x % 2, y), line, color, scale)
        y += pitch


# ---------------------------------------------------------------------------
# layouts
# ---------------------------------------------------------------------------
# Normal layout grid (y): Clawd 8..71 | meters from 80 (bars at 96 or 104).
_CLAWD_ZONE_Y = (8, 72)
_COUNTS_X = 128


def _normal_frame(scene: _Scene, actor: _Actor, frame: int) -> Image.Image:
    img = Image.new("RGB", (WIDTH, HEIGHT), BG)
    draw = ImageDraw.Draw(img)
    meters = scene.meters
    items = _counts_items(scene) if scene.state != "sleep" else []
    # Leave the right column free when there is a count list or decoration.
    right = _COUNTS_X - 4 if items or actor.decor is not None else WIDTH

    if meters:
        _place_actor(img, actor, frame, (0, _CLAWD_ZONE_Y[0], right, _CLAWD_ZONE_Y[1]))
        if items:
            _draw_counts(draw, items, _COUNTS_X, 8)
        if len(meters) == 2:
            _draw_meter_column(draw, meters[0], 8, 80)
            _draw_meter_column(draw, meters[1], 88, 80)
        else:
            _draw_meter_row(draw, meters[0], 88)
    else:
        # No usage numbers: Clawd a bit lower and a status word under him.
        _place_actor(img, actor, frame, (0, 16, right, 88))
        if items:
            _draw_counts(draw, items, _COUNTS_X, 24)
        word = STATE_WORDS[scene.state]
        color = RED if scene.state == "error" else SOFT
        w = font.text_width(word, 2)
        x = (right - w) // 2
        font.draw_text(draw, (x - x % 2, 100), word, color, 2)
    return img


def _attention_frame(scene: _Scene, actor: _Actor, frame: int) -> Image.Image:
    """Amber banner with the message as large as it fits, Clawd pointing below.

    Usage numbers are left out on purpose: the alert owns the screen until it
    is answered, and dropping them keeps the animation in budget.
    """
    img = Image.new("RGB", (WIDTH, HEIGHT), BG)
    draw = ImageDraw.Draw(img)
    band_h = 64
    margin = 6
    draw.rectangle([0, 0, WIDTH - 1, band_h - 1], fill=ALERT_BG)
    lines, scale, pitch = _fit_lines(scene.attention, WIDTH - 2 * margin, band_h - 8)
    _draw_block(draw, lines, scale, pitch, (margin, 4, WIDTH - margin, band_h - 4), ALERT_FG)

    items = _counts_items(scene)
    right = _COUNTS_X - 4 if items else WIDTH
    _place_actor(img, actor, frame, (0, band_h + 2, right, HEIGHT - 2))
    if items:
        _draw_counts(draw, items, _COUNTS_X, band_h + 8)
    return img


# ---------------------------------------------------------------------------
# public API
# ---------------------------------------------------------------------------
def _frames_for(scene: _Scene) -> Tuple[List[Image.Image], int]:
    actor = _actor(scene.state)
    if not scene.animated:
        actor = actor.still()
    layout = _attention_frame if scene.state == "waiting" else _normal_frame
    count = min(MAX_FRAMES, actor.frame_count)
    frames = [layout(scene, actor, i) for i in range(count)]
    ms = actor.interval() if count > 1 else STATIC_MS
    return frames, ms


def _payload_bytes(frames: Sequence[Image.Image], ms: int) -> int:
    return len(encode_payload([encode_jpeg(f) for f in frames], ms))


def _thin(frames: List[Image.Image], ms: int) -> Tuple[List[Image.Image], int]:
    """Drop one frame, spreading the rest evenly and keeping the loop length."""
    n = len(frames)
    k = n - 1
    picks = sorted({int(round(i * n / k)) % n for i in range(k)})
    return [frames[i] for i in picks], int(round(ms * n / len(picks)))


def render_scene(scene: dict) -> Tuple[List[Image.Image], int]:
    """Render ``scene`` to ``(frames, ms_per_frame)``; one frame = still image.

    ``scene`` keys (all optional except ``state``, None tolerated)::

        state      "working" | "waiting" | "idle" | "sleep" | "error"
        counts     {"working": n, "waiting": n, "idle": n}
        attention  short message shown while waiting
        usage      {"session_pct", "session_reset_min", "week_pct", "week_reset_min"}
        animation  "all" (default) | "attention" | "off"

    Frames are RGB, 160x128. Animated scenes are kept under :data:`BUDGET`
    bytes of encoded payload by dropping frames if needed.
    """
    norm = _Scene(scene)
    frames, ms = _frames_for(norm)
    while len(frames) > 1 and _payload_bytes(frames, ms) > BUDGET:
        frames, ms = _thin(frames, ms)
    if len(frames) == 1:
        ms = STATIC_MS
    return frames, ms


def payload_size(scene: dict) -> int:
    """Bytes of the encoded payload that would be uploaded for ``scene``."""
    frames, ms = render_scene(scene)
    return _payload_bytes(frames, ms)


def save_preview(scene: dict, path: str, scale: int = 4, jpeg: bool = False) -> str:
    """Write a preview: ``.png`` = first frame, ``.gif`` = the animation.

    Frames are enlarged ``scale`` times with nearest-neighbour. ``jpeg=True``
    shows them after the device's JPEG encoding instead of the clean render.
    """
    frames, ms = render_scene(scene)
    if jpeg:
        import io

        frames = [Image.open(io.BytesIO(encode_jpeg(f))).convert("RGB") for f in frames]
    scale = max(1, int(scale))
    big = [f.resize((WIDTH * scale, HEIGHT * scale), _NEAREST) for f in frames]
    folder = os.path.dirname(os.path.abspath(path))
    os.makedirs(folder, exist_ok=True)
    if path.lower().endswith(".gif"):
        if len(big) == 1:
            big[0].save(path)
        else:
            big[0].save(path, save_all=True, append_images=big[1:], duration=ms, loop=0, disposal=1)
    else:
        big[0].save(path)
    return path
