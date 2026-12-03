"""Configuration resolution: defaults < config file < MINITOO_* env < CLI flags.

The config file lives at ~/.config/minitoo-clawdmeter/config.json
(%APPDATA%\\minitoo-clawdmeter\\config.json on Windows; the whole directory,
sessions and caches included, can be moved with MINITOO_CONFIG_DIR) and looks
like:

    {
      "transport": "macos",
      "mac": "AA-BB-CC-DD-EE-FF",
      "channel": 1,
      "brightness": null,
      "animation": "all",
      "usage": true,
      "usage_ttl": 300,
      "stale_hours": 12
    }

"transport" is "macos" (native Swift/IOBluetooth helper), "rfcomm" (Linux
BlueZ socket) or "windows" (Winsock RFCOMM socket, experimental); the default
is "windows" on Windows and "macos" everywhere else. All of them open RFCOMM
"channel" directly (1 on the MiniToo).
"brightness" (0-100), when set, is sent to the device only when it changes.
"animation" is "all" (animate every state), "attention" (animate only when a
session is waiting for you) or "off" (still frames).
"usage" toggles the usage meters (5H, 7D, per model); "usage_ttl" is how long a fetched
value is reused (seconds, at least 60). Sessions not updated for
"stale_hours" are dead.

This module is imported by the hook fast path: keep it stdlib-only and cheap.
"""

from __future__ import annotations

import json
import os

from . import oscompat

ANIMATIONS = ("all", "attention", "off")
TRANSPORTS = ("macos", "rfcomm", "windows")


def default_transport() -> str:
    """The transport used when none is configured: decided by the platform."""
    return "windows" if oscompat.is_windows() else "macos"


DEFAULTS: dict = {
    "transport": default_transport(),
    "mac": None,
    "channel": 1,
    "brightness": None,
    "animation": "all",
    "usage": True,
    "usage_ttl": 300,
    "stale_hours": 12,
}

_ENV = {key: "MINITOO_" + key.upper() for key in DEFAULTS}

_FALSE = {"0", "false", "no", "off", ""}

# Runtime file shared by usage.py (writer) and the hook (reads its mtime only).
USAGE_CACHE = "usage_cache.json"

# Each usage refresh is an API request (and its fallback a tiny paid
# completion); never more often than this.
MIN_USAGE_TTL = 60

# Meters whose resets are at most this many minutes apart reset together: the
# screen shows that time once. Decided once, on the exact reset times, by
# sync.quantize_usage (see meters.same_reset). The API gives limits that
# reset together microseconds apart.
SAME_RESET_MIN = 5

# A reset further away than this (minutes; 31 days) is treated as unknown:
# no real limit is that long, and the countdown text would not fit.
MAX_RESET_MIN = 31 * 24 * 60


# ---------------------------------------------------------------------------
# paths (everything we write lives under config_dir())
# ---------------------------------------------------------------------------
def config_dir() -> str:
    return os.environ.get("MINITOO_CONFIG_DIR") or oscompat.default_config_dir()


def config_path() -> str:
    return os.path.join(config_dir(), "config.json")


def sessions_dir() -> str:
    return os.path.join(config_dir(), "sessions")


def data_path(name: str) -> str:
    """Path of a runtime file (lock, cache, log...) inside the config dir."""
    return os.path.join(config_dir(), name)


# ---------------------------------------------------------------------------
# load / save
# ---------------------------------------------------------------------------
def _defaults() -> dict:
    return dict(DEFAULTS, transport=default_transport())


def _read_file() -> dict:
    try:
        data = json.loads(oscompat.read_text(config_path()))
        return data if isinstance(data, dict) else {}
    except (ValueError, OSError):
        return {}


_HEX = frozenset("0123456789abcdefABCDEF")


def normalize_mac(text) -> str:
    """A Bluetooth address as stored: "AA-BB-CC-DD-EE-FF".

    Accepts colons or dashes ("aa:bb:cc:dd:ee:ff", as macOS shows it) or no
    separator at all ("AABBCCDDEEFF", as Windows' Device Manager shows it).
    Raises ValueError for anything else (None and non-strings included).

    The one address normalisation of the package: configure, setup, device
    discovery (platforms, the Windows registry) and the transports use it.
    """
    raw = str(text or "").strip()
    groups = raw.replace("-", ":").split(":")
    if len(groups) == 1 and len(raw) == 12:
        groups = [raw[i:i + 2] for i in range(0, 12, 2)]
    if len(groups) != 6 or any(len(g) != 2 or not set(g) <= _HEX for g in groups):
        raise ValueError("not a Bluetooth address: %r (expected AA-BB-CC-DD-EE-FF, "
                         "AA:BB:CC:DD:EE:FF or AABBCCDDEEFF)" % raw)
    return "-".join(groups).upper()


def _as_bool(value) -> bool:
    if isinstance(value, str):
        return value.strip().lower() not in _FALSE
    return bool(value)


def _normalize(cfg: dict) -> dict:
    for key, kind in (("channel", int), ("brightness", int), ("usage_ttl", float), ("stale_hours", float)):
        if cfg.get(key) is not None:
            try:
                cfg[key] = kind(cfg[key])
            except (TypeError, ValueError):
                cfg[key] = DEFAULTS[key]
    if cfg.get("brightness") is not None:
        cfg["brightness"] = max(0, min(100, cfg["brightness"]))
    if cfg.get("usage_ttl") is None or cfg["usage_ttl"] < 0:
        cfg["usage_ttl"] = float(DEFAULTS["usage_ttl"])
    cfg["usage_ttl"] = max(float(MIN_USAGE_TTL), cfg["usage_ttl"])
    if cfg.get("stale_hours") is None or cfg["stale_hours"] <= 0:
        cfg["stale_hours"] = float(DEFAULTS["stale_hours"])
    animation = str(cfg.get("animation") or DEFAULTS["animation"]).strip().lower()
    cfg["animation"] = animation if animation in ANIMATIONS else DEFAULTS["animation"]
    cfg["usage"] = _as_bool(cfg.get("usage", True))
    if isinstance(cfg.get("mac"), str):
        cfg["mac"] = cfg["mac"].strip() or None
    return cfg


def load(overrides: dict | None = None) -> dict:
    """Resolve the effective config. `overrides` are CLI flags; None = not given."""
    cfg = _defaults()
    cfg.update({k: v for k, v in _read_file().items() if v is not None})
    for key, env in _ENV.items():
        value = os.environ.get(env)
        if value is not None and value != "":
            cfg[key] = value
    for key, value in (overrides or {}).items():
        if value is not None:
            cfg[key] = value
    return _normalize(cfg)


def file_exists() -> bool:
    return os.path.exists(config_path())


def save(**kwargs) -> dict:
    """Merge non-None kwargs into the config file (atomically) and return it."""
    cfg = _defaults()
    cfg.update(_read_file())
    for key, value in kwargs.items():
        if value is not None:
            cfg[key] = value
    cfg = _normalize(cfg)
    for key in ("usage_ttl", "stale_hours"):  # keep "300" rather than "300.0"
        if float(cfg[key]).is_integer():
            cfg[key] = int(cfg[key])
    os.makedirs(config_dir(), exist_ok=True)
    tmp = "%s.%d.tmp" % (config_path(), os.getpid())
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(cfg, fh, indent=2)
        fh.write("\n")
    oscompat.replace_file(tmp, config_path())
    return cfg
