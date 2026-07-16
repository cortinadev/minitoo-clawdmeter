"""Configuration resolution: file < env < explicit args.

Config file lives at ~/.config/ditoo-clawdmeter/config.json and looks like:

    {
      "transport": "macos",
      "mac": "11-75-58-f3-0b-65",
      "channel": 1,
      "brightness": 60
    }

"transport" is "macos" (native Swift/IOBluetooth helper) or "rfcomm" (Linux
BlueZ socket). "channel" is only used by the rfcomm transport -- the macOS
transport resolves the correct RFCOMM channel itself via an SDP lookup.
"""

from __future__ import annotations

import json
import os
from typing import Any, Dict

CONFIG_DIR = os.path.expanduser("~/.config/ditoo-clawdmeter")
CONFIG_PATH = os.path.join(CONFIG_DIR, "config.json")

DEFAULTS: Dict[str, Any] = {
    "transport": "macos",
    "mac": None,
    "channel": 1,
    "brightness": None,
}

_ENV = {
    "transport": "DITOO_TRANSPORT",
    "mac": "DITOO_MAC",
    "channel": "DITOO_CHANNEL",
    "brightness": "DITOO_BRIGHTNESS",
}


def load() -> Dict[str, Any]:
    cfg = dict(DEFAULTS)
    if os.path.exists(CONFIG_PATH):
        try:
            with open(CONFIG_PATH) as fh:
                cfg.update({k: v for k, v in json.load(fh).items() if v is not None})
        except (json.JSONDecodeError, OSError):
            pass
    for key, env in _ENV.items():
        if os.environ.get(env):
            cfg[key] = os.environ[env]
    if cfg.get("channel") is not None:
        cfg["channel"] = int(cfg["channel"])
    if cfg.get("brightness") is not None:
        cfg["brightness"] = int(cfg["brightness"])
    return cfg


def save(**kwargs) -> Dict[str, Any]:
    cfg = dict(DEFAULTS)
    if os.path.exists(CONFIG_PATH):
        try:
            with open(CONFIG_PATH) as fh:
                cfg.update(json.load(fh))
        except (json.JSONDecodeError, OSError):
            pass
    for key, value in kwargs.items():
        if value is not None:
            cfg[key] = value
    os.makedirs(CONFIG_DIR, exist_ok=True)
    with open(CONFIG_PATH, "w") as fh:
        json.dump(cfg, fh, indent=2)
    return cfg
