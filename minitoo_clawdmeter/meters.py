"""Rules about usage meters shared by every stage that handles them.

The parser (usage), the signature (sync.quantize_usage), the renderer and the
CLI all call these, so they can never disagree about:

* :func:`label`: the text a meter is shown with, and compared by;
* :func:`pick`: which meters the screen paints;
* :func:`reset_minutes`: whether a countdown is usable at all;
* :func:`same_reset`: whether two painted meters reset together.

Stdlib only (font is pure Python and config is the hook-path module): sync
imports this lazily, usage and render at import time.
"""

from __future__ import annotations

import math
from typing import Any, List, Optional, Sequence, Tuple

from . import config, font

# Meter slots on the screen.
SHOWN = 2
# Canonical order of the meters: the session window, the weekly window, then
# every other meter in the order given.
CANONICAL = ("5H", "7D")
_RANK = {name: i for i, name in enumerate(CANONICAL)}

# Longest label kept (characters, after normalising). The widest slot on
# screen (one meter, full-width row) leaves at most 117 px for the label,
# which holds at most 59 of the narrowest glyphs ("." or "!"), so this cap
# never decides what is visible: render's _fit_label does, by whole words.
# It only keeps runaway names out of the cache, the scene and the log.
MAX_LABEL = 60

# Float noise allowance when comparing reset times (minutes).
_EPSILON = 1e-6


def number(value: Any) -> Optional[float]:
    """A finite float from a number or numeric string; None otherwise
    (bools, NaN, infinities, and integers too large for a float)."""
    if value is None or isinstance(value, bool):
        return None
    try:
        num = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return num if math.isfinite(num) else None


def label(text: Any) -> str:
    """The label a meter is shown with: uppercase, reduced to what the
    screen font can draw (accents stripped, control characters, emoji and
    CJK dropped, whitespace collapsed), at most MAX_LABEL characters.

    "" means the meter cannot be drawn: it is skipped everywhere. Two meters
    with the same label() would look the same on screen.
    """
    if not isinstance(text, str):
        return ""
    return font.normalize(text)[:MAX_LABEL].strip()


def display_pct(pct: float) -> int:
    """The whole percentage the screen shows for ``pct``, 0..100."""
    return int(max(0, min(100, round(pct))))


def reset_minutes(value: Any) -> Optional[float]:
    """A usable countdown in minutes (negative counts as 0), or None when it
    is unknown or further away than config.MAX_RESET_MIN (no real limit
    resets that late; such a value is garbage, and its text would not fit)."""
    num = number(value)
    if num is None or num > config.MAX_RESET_MIN:
        return None
    return max(0.0, num)


def same_reset(a: Optional[float], b: Optional[float]) -> bool:
    """Whether two countdowns (exact minutes, before any rounding) belong to
    limits that reset together: at most config.SAME_RESET_MIN apart."""
    if a is None or b is None:
        return False
    return abs(a - b) <= config.SAME_RESET_MIN + _EPSILON


def rank(name: str) -> int:
    """Position of a label in the canonical order (5H, 7D, then the rest)."""
    return _RANK.get(name, len(_RANK))


def pick(items: Sequence[Tuple[str, float]], limit: int = SHOWN) -> List[int]:
    """Indices of the meters to keep, in canonical order.

    ``items`` are ``(label, pct)`` pairs, pct as the screen shows it (see
    display_pct). With at most ``limit`` meters all are kept; with more, the
    fullest win, and on a tie the one earlier in canonical order.
    """
    order = sorted(range(len(items)), key=lambda i: rank(items[i][0]))  # stable
    if len(order) <= limit:
        return order
    position = {i: n for n, i in enumerate(order)}
    keep = sorted(order, key=lambda i: (-items[i][1], position[i]))[:limit]
    return sorted(keep, key=position.__getitem__)
