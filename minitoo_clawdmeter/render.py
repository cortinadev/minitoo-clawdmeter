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

* normal (working / idle / sleep / error): Clawd at 4x, session counts
  (coloured square + number per state) in a column at x>=128, then the
  meters (at most two, see :func:`render_scene`). Two meters sit side by
  side as 64 px columns, each with a caption line of its own (so a model
  name such as "FABLE" fits as well as "7D"), and Clawd moves up to 4..67 to
  make room for it. Columns hold caption (72), percentage (80), bar (96) and
  reset countdown (112); when both meters reset together (as marked by
  sync.quantize_usage) the countdown is drawn once instead, as a
  "RESETS IN 2d6h" line (116), and percentage and
  bar spread into the room it frees (82, 100). One meter takes a full-width
  row under Clawd (8..71): label + %, reset on the right, bar below. With no
  usage numbers Clawd moves down and a status word fills the bottom instead
  of empty bars.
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

from . import animations, font, meters as rules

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
_number = rules.number


class _Meter:
    def __init__(self, label: str, pct: float, reset_min: Optional[float], shared_reset: bool = False):
        self.label = label
        self.pct = max(0, min(999, int(round(pct))))
        self.reset_min = reset_min
        self.reset = format_reset(reset_min)
        self.shared_reset = shared_reset

    @property
    def color(self) -> Color:
        return gauge_color(self.pct)


# Meter slots on screen (the canonical order and the choice are in meters.py,
# shared with sync.quantize_usage so the signature sees the same choice).
MAX_METERS = rules.SHOWN


def _meters_from(usage) -> List[_Meter]:
    meters = []
    for entry in usage if isinstance(usage, (list, tuple)) else ():
        if not isinstance(entry, dict):
            continue
        label = rules.label(entry.get("label"))
        pct = _number(entry.get("pct"))
        if label and pct is not None:
            meters.append(_Meter(label, pct, rules.reset_minutes(entry.get("reset_min")),
                                 entry.get("shared_reset") is True))
    return _pick_meters(meters)


def _pick_meters(meters: List[_Meter]) -> List[_Meter]:
    """At most MAX_METERS meters, in canonical order. With more, the fullest
    ones win (on a tie, the one earlier in canonical order)."""
    return [meters[i] for i in rules.pick([(m.label, m.pct) for m in meters], MAX_METERS)]


def _shared_reset(meters: Sequence[_Meter]) -> Optional[str]:
    """Countdown to show once for both ``meters``, or None.

    Only when sync.quantize_usage marked both as resetting together (it
    decides that once, on exact times) and they carry the same countdown;
    nothing is judged again here on rounded values.
    """
    if len(meters) != 2 or not all(m.shared_reset for m in meters):
        return None
    a, b = (m.reset_min for m in meters)
    if a is None or a != b:
        return None
    return format_reset(a)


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

        self.meters = _meters_from(raw.get("usage"))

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


def _fit_label(label: str, max_w: int) -> str:
    """``label`` cut to ``max_w`` px at scale 1: whole words while they fit
    ("SONNET 4.5" -> "SONNET", not a misleading "SONNET 4"), else the first
    word cut short."""
    if font.text_width(label, 1) <= max_w:
        return label
    words = label.split()
    fit = ""
    for word in words:
        if font.text_width((fit + " " + word).strip(), 1) > max_w:
            break
        fit = (fit + " " + word).strip()
    if fit:
        return fit
    cut = words[0] if words else label
    while cut and font.text_width(cut, 1) > max_w:
        cut = cut[:-1]
    return cut


_COLUMN_W = 64
_COLUMNS_X = (8, 88)
# Two-meter grid, y of (caption, percentage, bar, reset). Each meter with its
# own countdown: every row on a multiple of 8 (caption 1 JPEG block row, text
# 2, bar 1). One shared countdown: it becomes a small line of its own, and
# the percentage and bar take the room it frees (the bar then straddles two
# block rows; the payload stays about the same).
_COLUMNS_OWN_RESET = (72, 80, 96, 112)
_COLUMNS_SHARED_RESET = (72, 82, 100, 116)
SHARED_RESET_PREFIX = "RESETS IN"


def _draw_meter_column(draw: ImageDraw.ImageDraw, meter: _Meter, x0: int,
                       rows: Tuple[int, int, int, int] = _COLUMNS_OWN_RESET,
                       width: int = _COLUMN_W, own_reset: bool = True) -> None:
    """Caption, percentage, bar and (``own_reset``) reset countdown.

    The caption has a line of its own: next to a "100%" at scale 2 (46 px)
    only two letters would fit in the column, too few for "FABLE".
    """
    cap_y, pct_y, bar_y, reset_y = rows
    font.draw_text(draw, (x0, cap_y), _fit_label(meter.label, width), DIM, 1)
    font.draw_text(draw, (x0, pct_y), f"{meter.pct}%", TEXT, 2)
    _draw_bar(draw, meter, x0, x0 + width, bar_y)
    if own_reset and meter.reset:
        font.draw_text(draw, (x0, reset_y), meter.reset, SOFT, 2)


def _draw_shared_reset(draw: ImageDraw.ImageDraw, reset: str, y: int) -> None:
    """``RESETS IN 2d6h`` once, centred under both meters."""
    prefix_w = font.text_width(SHARED_RESET_PREFIX, 1) + 5
    x = (WIDTH - prefix_w - font.text_width(reset, 1)) // 2
    x -= x % 2
    font.draw_text(draw, (x, y), SHARED_RESET_PREFIX, DIM, 1)
    font.draw_text(draw, (x + prefix_w, y), reset, SOFT, 1)


def _draw_meter_row(draw: ImageDraw.ImageDraw, meter: _Meter, top: int, x0: int = 8, x1: int = 152) -> None:
    """Label + percentage on the left, reset on the right, bar below; 24 px.

    The label gets whatever room the other two leave (a 5-letter one always
    fits; longer ones are cut).
    """
    pct = f"{meter.pct}%"
    reset_w = font.text_width(meter.reset, 2) + 6 if meter.reset else 0
    label = _fit_label(meter.label, x1 - x0 - font.text_width(pct, 2) - 5 - reset_w)
    font.draw_text(draw, (x0, top + 7), label, DIM, 1)
    px = x0 + font.text_width(label, 1) + 5 if label else x0
    font.draw_text(draw, (px, top), pct, TEXT, 2)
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
# Normal layout grid (y). One meter: Clawd 8..71 | row from 88 (bar at 104).
# Two meters: Clawd 4..67 | columns from 72 (see _COLUMNS_*).
_CLAWD_ZONE_Y = (8, 72)
_CLAWD_ZONE_Y_COLUMNS = (4, 68)
_COUNTS_X = 128


def _normal_frame(scene: _Scene, actor: _Actor, frame: int) -> Image.Image:
    img = Image.new("RGB", (WIDTH, HEIGHT), BG)
    draw = ImageDraw.Draw(img)
    meters = scene.meters
    items = _counts_items(scene) if scene.state != "sleep" else []
    # Leave the right column free when there is a count list or decoration.
    right = _COUNTS_X - 4 if items or actor.decor is not None else WIDTH

    if meters:
        zone_y = _CLAWD_ZONE_Y_COLUMNS if len(meters) == 2 else _CLAWD_ZONE_Y
        _place_actor(img, actor, frame, (0, zone_y[0], right, zone_y[1]))
        if items:
            _draw_counts(draw, items, _COUNTS_X, 8)
        if len(meters) == 2:
            shared = _shared_reset(meters)
            rows = _COLUMNS_SHARED_RESET if shared else _COLUMNS_OWN_RESET
            for meter, x0 in zip(meters, _COLUMNS_X):
                _draw_meter_column(draw, meter, x0, rows, own_reset=not shared)
            if shared:
                _draw_shared_reset(draw, shared, rows[3])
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
        usage      [{"label": "7D", "pct": 0..100, "reset_min": n | None,
                     "shared_reset": True (optional)}, ...]
        animation  "all" (default) | "attention" | "off"

    ``usage`` is the list of meters, as sync.quantize_usage leaves it: "5H"
    is the session window, "7D" the weekly one, any other label a per-model
    meter ("FABLE"). Entries without a drawable label or a percentage are
    skipped; a ``reset_min`` past config.MAX_RESET_MIN counts as unknown. At
    most :data:`MAX_METERS` are drawn, in canonical order (5H, 7D, the rest
    as given); with more, the ones with the highest percentage are kept
    (meters.pick). Labels too long for their slot are cut here, by whole
    words. The two drawn meters show one shared countdown only if both are
    marked ``shared_reset`` with the same ``reset_min``.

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
