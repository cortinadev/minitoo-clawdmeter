"""Divoom Ditoo Bluetooth SPP protocol.

Pure-python frame builder for the Divoom Ditoo (16x16). This is a focused,
standalone port of the framing/image-encoding logic from the MIT-licensed
hass-divoom project (https://github.com/d03n3rfr1tz3/hass-divoom,
Copyright (c) 2020 Dirk Sarodnick). Only the pieces needed to push a single
16x16 image / set brightness / switch view are kept here, with no Home
Assistant or socket dependencies -- byte building only.

The device speaks a simple message format over an RFCOMM/SPP stream:

    0x01 | <len_lo> <len_hi> <command> <args...> | <checksum_lo> <checksum_hi> | 0x02

where checksum = (len + command + args...) summed, little-endian. Escaping of
0x01/0x02/0x03 bytes is NOT needed on the Ditoo (newer firmware), so it is
omitted here.
"""

from __future__ import annotations

import itertools
import math
from typing import List

from PIL import Image

SCREEN_SIZE = 16

# Command opcodes (subset of the full Divoom set).
CMD_SET_IMAGE = 0x44
CMD_SET_VIEW = 0x45
CMD_SET_BRIGHTNESS = 0x74


def _checksum(payload: List[int]) -> List[int]:
    total = sum(payload)
    width = 4 if total >= 65535 else 2
    return list(total.to_bytes(width, byteorder="little"))


def make_message(payload: List[int]) -> bytes:
    """Wrap a raw payload (len-prefixed) into a full on-wire message."""
    body = list(payload) + _checksum(payload)
    return bytes([0x01] + body + [0x02])


def build_command(command: int, args: List[int]) -> bytes:
    """Build a full message for a command + args."""
    length = len(args) + 3
    payload = list(length.to_bytes(2, byteorder="little")) + [command] + list(args)
    return make_message(payload)


def _make_frame(frame: List[int]) -> List[int]:
    """Prefix a frame body with 0xAA + 2-byte length (matches make_frame)."""
    length = len(frame) + 3
    return [0xAA] + list(length.to_bytes(2, byteorder="little")) + frame


def _process_pixels(pixels: List[int], colors: List[List[int]]) -> List[int]:
    """Bit-pack palette indices, LSB-first, bitsPerPixel = ceil(log2(#colors))."""
    bits_per_pixel = math.ceil(math.log(len(colors)) / math.log(2)) if len(colors) > 1 else 1
    if bits_per_pixel == 0:
        bits_per_pixel = 1

    mask = (1 << bits_per_pixel) - 1
    acc = 0
    nbits = 0
    result = bytearray()
    for pixel in pixels:
        acc |= (pixel & mask) << nbits
        nbits += bits_per_pixel
        while nbits >= 8:
            result.append(acc & 0xFF)
            acc >>= 8
            nbits -= 8
    if nbits > 0:
        result.append(acc & 0xFF)
    return list(result)


def encode_frame(img: Image.Image) -> List[int]:
    """Encode a PIL image into a single 16x16 Divoom frame body."""
    size = (SCREEN_SIZE, SCREEN_SIZE)
    frame = img.convert("RGBA")
    if frame.size != size:
        frame = frame.resize(size, Image.Resampling.NEAREST)

    pix = frame.load()
    colors: List[List[int]] = []
    palette = {}
    pixels = [0] * (SCREEN_SIZE * SCREEN_SIZE)

    for y, x in itertools.product(range(SCREEN_SIZE), range(SCREEN_SIZE)):
        r, g, b, a = pix[x, y]
        key = (r, g, b) if a > 32 else (0, 0, 0)
        idx = palette.get(key)
        if idx is None:
            idx = len(colors)
            palette[key] = idx
            colors.append([key[0], key[1], key[2]])
        pixels[x + SCREEN_SIZE * y] = idx

    color_count = len(colors)
    if color_count >= SCREEN_SIZE * SCREEN_SIZE:
        color_count = 0

    data: List[int] = [0x00, 0x00]  # time code (single frame => 0)
    data += [0x00]                   # palette flag
    data += [color_count & 0xFF]     # palette size (1 byte)
    for color in colors:
        data += color                # R, G, B
    data += _process_pixels(pixels, colors)
    return data


def build_image_command(img: Image.Image) -> bytes:
    """Full on-wire message that displays a static 16x16 image."""
    frame = encode_frame(img)
    inner = _make_frame(frame)
    # -1 index => fixed single-frame header 0x00 0x0A 0x0A 0x04
    args = [0x00, 0x0A, 0x0A, 0x04] + inner
    return build_command(CMD_SET_IMAGE, args)


def build_brightness_command(value: int) -> bytes:
    value = max(0, min(100, int(value)))
    return build_command(CMD_SET_BRIGHTNESS, [value & 0xFF])
