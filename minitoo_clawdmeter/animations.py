"""Clawd sprite clips for the renderer.

Two sources, same output:

* the local animation file ``clawd_animations.json`` written by
  ``tools/build_animations.py`` (never committed nor packaged, see that tool
  for the format). It is looked for first in the config folder
  (``~/.config/minitoo-clawdmeter``, ``$MINITOO_CONFIG_DIR``), where the tool
  writes it and where a pipx install can see it, then next to this module,
  where older versions of the tool wrote it inside a clone;
* the small static sprites in :mod:`creatures`, used whenever that file is
  missing or unreadable. This is what a fresh install runs.

Everything here works in *cell* units (one image pixel per art pixel);
:mod:`render` scales the result up with nearest-neighbour. A :class:`Clip` is
a list of equally sized RGBA images (transparent background) plus the source
timing, ready to be composed onto the screen.
"""

from __future__ import annotations

import base64
import json
import os
from typing import Callable, Dict, List, Optional, Sequence, Tuple

from PIL import Image

from . import config

FILE_NAME = "clawd_animations.json"
# Where tools/build_animations.py wrote the file before it defaulted to the
# config folder (inside a clone); still read, after the config folder.
PACKAGE_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), FILE_NAME)
# Point the loader at another file, or set it to "" / "off" to force the
# static sprites (handy for previews of what a fresh install shows).
ENV_VAR = "MINITOO_CLAWDMETER_ANIMATIONS"

RGB = Tuple[int, int, int]

_UNSET = object()
_override = _UNSET            # set by use_file()
# path -> (modification stamp, parsed animations or None)
_cache: Dict[str, Tuple[Optional[int], Optional[Dict[str, "Animation"]]]] = {}


# ---------------------------------------------------------------------------
# loading
# ---------------------------------------------------------------------------
class Animation:
    """One animation of the local file: frames cropped on a shared stage."""

    def __init__(self, name: str, raw: dict, stage: Tuple[int, int]):
        self.name = name
        self.w = int(raw["w"])
        self.h = int(raw["h"])
        self.ox = int(raw["ox"])
        self.oy = int(raw["oy"])
        self.stage = stage
        self.palette: List[RGB] = [tuple(int(c) for c in rgb[:3]) for rgb in raw["palette"]]
        self.holds: List[int] = [max(1, int(h)) for h in raw["holds"]]
        self.cells: List[bytes] = [base64.b64decode(f) for f in raw["frames"]]
        loop = raw.get("loop") or [0, len(self.cells) - 1]
        self.loop = (int(loop[0]), int(loop[1]))
        if not self.cells or len(self.holds) != len(self.cells):
            raise ValueError("frames/holds mismatch")
        if any(len(c) != self.w * self.h for c in self.cells):
            raise ValueError("frame size mismatch")
        if any(v >= len(self.palette) for c in self.cells for v in c):
            raise ValueError("palette index out of range")
        if not (0 <= self.loop[0] <= self.loop[1] < len(self.cells)):
            self.loop = (0, len(self.cells) - 1)

    def __len__(self) -> int:
        return len(self.cells)

    def loop_indices(self) -> List[int]:
        return list(range(self.loop[0], self.loop[1] + 1))

    def frame(self, index: int) -> Image.Image:
        """Frame ``index`` as an RGBA image the size of the whole stage."""
        img = Image.new("RGBA", self.stage, (0, 0, 0, 0))
        px = img.load()
        cells = self.cells[index]
        sw, sh = self.stage
        for i, v in enumerate(cells):
            if v:  # palette index 0 is the background
                x = self.ox + i % self.w
                y = self.oy + i // self.w
                if 0 <= x < sw and 0 <= y < sh:
                    px[x, y] = self.palette[v] + (255,)
        return img


def user_path() -> str:
    """Where tools/build_animations.py writes the file by default."""
    return os.path.join(config.config_dir(), FILE_NAME)


def search_paths() -> List[str]:
    """Default places of the file, in the order they are tried."""
    return [user_path(), PACKAGE_PATH]


def local_file() -> Optional[str]:
    """The default animation file that exists (the first of search_paths()),
    or None. Ignores use_file() and the environment variable."""
    return next((path for path in search_paths() if os.path.isfile(path)), None)


def _configured_path() -> Optional[str]:
    if _override is not _UNSET:
        return _override or None
    env = os.environ.get(ENV_VAR)
    if env is not None:
        return None if env.strip().lower() in ("", "0", "off", "none", "false") else env
    # Decided on every call (two stats): a file built while a process runs is picked up.
    return local_file() or user_path()


def use_file(path=_UNSET) -> None:
    """Choose the animation file.

    ``use_file("/some/file.json")`` loads that file, ``use_file("")`` or
    ``use_file(None)`` disables it (static sprites only) and ``use_file()``
    goes back to the default (``$MINITOO_CLAWDMETER_ANIMATIONS``, else the
    first of search_paths() that exists).
    """
    global _override
    _override = _UNSET if path is _UNSET else (path or "")
    _cache.clear()


def library() -> Optional[Dict[str, Animation]]:
    """Animations by name, or None when there is no usable file."""
    path = _configured_path()
    if not path:
        return None
    try:
        stamp: Optional[int] = os.stat(path).st_mtime_ns
    except OSError:
        stamp = None
    cached = _cache.get(path)
    if cached is not None and cached[0] == stamp:
        return cached[1]  # unchanged since last read (or still missing)
    result: Optional[Dict[str, Animation]] = None
    try:
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        if int(data.get("version", 0)) == 1:
            stage = tuple(int(v) for v in data.get("stage", (55, 37)))[:2]
            anims = {}
            for name, raw in (data.get("animations") or {}).items():
                try:
                    anims[name] = Animation(name, raw, stage)
                except (KeyError, TypeError, ValueError):
                    continue  # skip a broken entry, keep the rest
            result = anims or None
    except (OSError, ValueError, TypeError, AttributeError):
        result = None
    _cache[path] = (stamp, result)
    return result


def available() -> bool:
    return library() is not None


def get(name: str) -> Optional[Animation]:
    lib = library()
    return lib.get(name) if lib else None


# ---------------------------------------------------------------------------
# clips
# ---------------------------------------------------------------------------
class Clip:
    """Equally sized RGBA frames (cell units) with their source timing.

    ``grid`` is the size, in cells, of one pixel of the original art: the
    animation file draws Clawd with 2x2-cell pixels, the static sprites with
    single cells. Clips are cropped so that this grid starts at (0, 0) and
    their size is a multiple of it, which lets the renderer put every art
    pixel on the JPEG block grid.
    """

    def __init__(self, frames: Sequence[Image.Image], holds: Sequence[int], source: str, grid: int = 1):
        if not frames:
            raise ValueError("empty clip")
        self.frames = list(frames)
        self.holds = [max(1, int(h)) for h in holds] or [1000]
        self.source = source
        self.grid = max(1, int(grid))

    @property
    def size(self) -> Tuple[int, int]:
        return self.frames[0].size

    def interval(self) -> int:
        """The single per-frame interval that keeps the loop's length.

        The device only takes one interval per animation, so per-frame holds
        are averaged over the frames actually used.
        """
        return max(20, int(round(sum(self.holds) / len(self.holds))))

    def first(self) -> "Clip":
        return Clip(self.frames[:1], self.holds[:1], self.source, self.grid)


# The animation file's art uses 2x2-cell pixels; which cell parity they start
# on is measured once from the data (see _art_phase).
FILE_GRID = 2


def _union_box(images: Sequence[Image.Image]):
    box = None
    for img in images:
        b = img.getchannel("A").getbbox()
        if b is None:
            continue
        box = b if box is None else (min(box[0], b[0]), min(box[1], b[1]), max(box[2], b[2]), max(box[3], b[3]))
    return box


def crop_together(images: Sequence[Image.Image], grid: int = 1,
                  phase: Tuple[int, int] = (0, 0)) -> List[Image.Image]:
    """Crop all images to the union of their opaque bounding boxes.

    With ``grid`` > 1 the box is widened so that it starts on the art grid
    (cells ``phase + k*grid``) and its size is a multiple of ``grid``.
    """
    box = _union_box(images)
    if box is None:
        return [img.crop((0, 0, grid, grid)) for img in images]
    x0, y0, x1, y1 = box
    if grid > 1:
        x0 -= (x0 - phase[0]) % grid
        y0 -= (y0 - phase[1]) % grid
        x1 += (-(x1 - x0)) % grid
        y1 += (-(y1 - y0)) % grid
    return [img.crop((x0, y0, x1, y1)) for img in images]


def _art_phase(images: Sequence[Image.Image], grid: int = FILE_GRID) -> Tuple[int, int]:
    """Grid offset (in cells) that puts the most 2x2 blocks on one colour."""
    best, best_score = (0, 0), -1
    for py in range(grid):
        for px in range(grid):
            score = 0
            for img in images:
                data = img.load()
                w, h = img.size
                for y in range(py, h - grid + 1, grid):
                    for x in range(px, w - grid + 1, grid):
                        first = data[x, y]
                        if any(data[x + dx, y + dy] != first for dy in range(grid) for dx in range(grid)):
                            continue
                        score += 1 if first[3] else 0
            if score > best_score:
                best, best_score = (px, py), score
    return best


def clip(name: str, indices: Optional[Sequence[int]] = None,
         transform: Optional[Callable[[Image.Image], Image.Image]] = None) -> Optional[Clip]:
    """Frames ``indices`` (default: the loop region) of animation ``name``.

    Returns None when the file or that animation is not available.
    """
    anim = get(name)
    if anim is None:
        return None
    idx = [i for i in (indices if indices is not None else anim.loop_indices()) if 0 <= i < len(anim)]
    if not idx:
        return None
    frames = [anim.frame(i) for i in idx]
    if transform is not None:
        frames = [transform(f) for f in frames]
    return make_clip(frames, [anim.holds[i] for i in idx], f"{name}{idx}", grid=FILE_GRID)


def make_clip(frames: Sequence[Image.Image], holds: Sequence[int], source: str, grid: int = 1) -> Clip:
    """Clip from stage-sized (or sprite-sized) RGBA frames, cropped together."""
    phase = _art_phase(frames, grid) if grid > 1 else (0, 0)
    return Clip(crop_together(frames, grid, phase), holds, source, grid)


def static_sprite(state: str) -> Image.Image:
    """The 16x16 sprite from :mod:`creatures` for ``state`` (RGBA)."""
    from .creatures import CREATURES

    data = CREATURES.get(state) or CREATURES["idle"]
    palette = data["palette"]
    img = Image.new("RGBA", (16, 16), (0, 0, 0, 0))
    px = img.load()
    for i, idx in enumerate(data["pixels"]):
        if idx:
            px[i % 16, i // 16] = tuple(palette[idx]) + (255,)
    return img


# ---------------------------------------------------------------------------
# sprite operations (cell units, RGBA in -> RGBA out)
# ---------------------------------------------------------------------------
def _row_counts(img: Image.Image) -> List[int]:
    alpha = img.getchannel("A")
    w, h = img.size
    data = alpha.load()
    return [sum(1 for x in range(w) if data[x, y]) for y in range(h)]


def legs_top(img: Image.Image) -> int:
    """First row of the legs: the sparse rows at the bottom of the figure."""
    counts = _row_counts(img)
    rows = [y for y, c in enumerate(counts) if c]
    if not rows:
        return img.size[1]
    body = max(counts)
    y = rows[-1]
    while y > rows[0] and 0 < counts[y] < body * 0.6:
        y -= 1
    return y + 1


def squash(img: Image.Image, rows: int = 1) -> Image.Image:
    """Breathe-out pose: everything above the legs sinks by ``rows`` rows.

    The body rows just above the legs are dropped, so the figure gets
    shorter while the feet stay planted.
    """
    top = legs_top(img)
    if top <= rows:
        return img.copy()
    out = Image.new("RGBA", img.size, (0, 0, 0, 0))
    out.paste(img.crop((0, top, img.size[0], img.size[1])), (0, top))
    out.paste(img.crop((0, 0, img.size[0], top - rows)), (0, rows))
    return out


def main_blob(img: Image.Image) -> Image.Image:
    """Keep only the largest 4-connected group of opaque cells."""
    w, h = img.size
    alpha = img.getchannel("A").load()
    seen = set()
    best: List[Tuple[int, int]] = []
    for y in range(h):
        for x in range(w):
            if not alpha[x, y] or (x, y) in seen:
                continue
            group, stack = [], [(x, y)]
            seen.add((x, y))
            while stack:
                cx, cy = stack.pop()
                group.append((cx, cy))
                for nx, ny in ((cx + 1, cy), (cx - 1, cy), (cx, cy + 1), (cx, cy - 1)):
                    if 0 <= nx < w and 0 <= ny < h and alpha[nx, ny] and (nx, ny) not in seen:
                        seen.add((nx, ny))
                        stack.append((nx, ny))
            if len(group) > len(best):
                best = group
    out = Image.new("RGBA", img.size, (0, 0, 0, 0))
    src, dst = img.load(), out.load()
    for x, y in best:
        dst[x, y] = src[x, y]
    return out


def shift(img: Image.Image, dx: int = 0, dy: int = 0) -> Image.Image:
    out = Image.new("RGBA", img.size, (0, 0, 0, 0))
    out.paste(img, (dx, dy))
    return out


def recolor(img: Image.Image, fn: Callable[[RGB], RGB]) -> Image.Image:
    out = img.copy()
    px = out.load()
    w, h = out.size
    for y in range(h):
        for x in range(w):
            r, g, b, a = px[x, y]
            if a:
                px[x, y] = fn((r, g, b)) + (a,)
    return out


def reddened(rgb: RGB) -> RGB:
    """Clawd's coral turned alarm red; other colours untouched."""
    r, g, b = rgb
    if r > 120 and r > g + 40:
        return (r, int(g * 0.35), int(b * 0.5))
    return rgb


def close_eyes(img: Image.Image, dark: int = 60, widen: int = 0) -> Image.Image:
    """Shut the eyes: dark cells inside the body keep only their bottom row.

    ``widen`` stretches each closed eye sideways by that many cells, so a
    one-cell eye becomes a visible line.
    """
    out = img.copy()
    px = out.load()
    w, h = out.size

    def is_dark(x, y):
        r, g, b, a = px[x, y]
        return bool(a) and max(r, g, b) <= dark

    counts: Dict[Tuple[int, int, int, int], int] = {}
    for y in range(h):
        for x in range(w):
            c = px[x, y]
            if c[3] and max(c[:3]) > dark:
                counts[c] = counts.get(c, 0) + 1
    if not counts:
        return out
    body = max(counts, key=counts.get)  # the most common light colour
    lids = []
    for y in range(h - 1):
        for x in range(w):
            if is_dark(x, y) and is_dark(x, y + 1):
                px[x, y] = body
                lids.append((x, y + 1))
    for x, y in lids:
        if is_dark(x, y - 1):
            continue  # not the bottom row of that eye
        lid = px[x, y]
        for dx in range(1, widen + 1):
            for nx in (x - dx, x + dx):
                if 0 <= nx < w and px[nx, y] == body:
                    px[nx, y] = lid
    return out
