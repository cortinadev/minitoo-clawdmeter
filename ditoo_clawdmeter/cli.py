"""Command-line interface for ditoo-clawdmeter."""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import time

from . import config, render, usage
from .device import Ditoo
from .transport import TransportError

# Claude Code hook event -> (render kind, state)
#   "status" -> plain full-frame mascot (dev.show_status)
#   "usage"  -> mascot + usage ring, falls back to "status" if usage is
#               unavailable (no token / API error) (dev.show_gauge)
HOOK_MAP = {
    "UserPromptSubmit": ("status", "working"),
    "PreToolUse": ("status", "working"),
    "PostToolUse": ("status", "working"),
    "Notification": ("status", "waiting"),
    "Stop": ("usage", "idle"),
    "SubagentStop": ("usage", "idle"),
    "SessionStart": ("usage", "idle"),
    "SessionEnd": ("status", "sleep"),
}


def _open_device():
    cfg = config.load()
    dev = Ditoo.from_config(cfg)
    dev.connect()
    if cfg.get("brightness") is not None:
        try:
            dev.set_brightness(cfg["brightness"])
        except TransportError:
            pass
    return dev


def _show_usage_or_status(dev, state: str):
    pct = usage.get_utilization()
    if pct is None:
        dev.show_status(state)
    else:
        dev.show_gauge(pct, state)


# --------------------------------------------------------------------------
# commands
# --------------------------------------------------------------------------
_BLUEUTIL_LINE_RE = re.compile(
    r'address: ([0-9a-fA-F:-]+),.*?name: "([^"]*)"'
)


def _find_blueutil():
    found = shutil.which("blueutil")
    if found:
        return found
    for path in ("/opt/homebrew/bin/blueutil", "/usr/local/bin/blueutil"):
        if os.path.exists(path):
            return path
    return None


def cmd_list_devices(args):
    blueutil = _find_blueutil()
    if not blueutil:
        sys.exit("blueutil not found. Install with: brew install blueutil")
    try:
        out = subprocess.run(
            [blueutil, "--paired"], capture_output=True, text=True, timeout=15,
        ).stdout
    except (OSError, subprocess.SubprocessError) as exc:
        sys.exit(f"error running blueutil: {exc}")

    entries = _BLUEUTIL_LINE_RE.findall(out)
    if not entries:
        print("No paired Bluetooth devices found.")
        return
    print("Paired Bluetooth devices (Ditoo likely first):")
    entries.sort(key=lambda e: 0 if "ditoo" in e[1].lower() else 1)
    for addr, name in entries:
        mac = addr.replace(":", "-")
        marker = "  <-- use this" if "ditoo" in name.lower() else ""
        print(f"  {name:30s} {mac}{marker}")


def cmd_configure(args):
    cfg = config.save(
        transport=args.transport,
        mac=args.mac,
        channel=args.channel,
        brightness=args.brightness,
    )
    print(f"Saved config to {config.CONFIG_PATH}:")
    print(json.dumps(cfg, indent=2))


def _render_for_args(args):
    if args.what == "gauge":
        return render.render_gauge(args.percent, args.state)
    return render.render_status(args.what)


def cmd_preview(args):
    img = _render_for_args(args)
    out = args.output or f"preview-{args.what}.png"
    render.scale_up(img, args.scale).save(out)
    print(f"Wrote {out}")


def cmd_show(args):
    try:
        with _open_device() as dev:
            dev.show_status(args.state)
        print(f"Showed status: {args.state}")
    except TransportError as exc:
        sys.exit(f"error: {exc}")


def cmd_gauge(args):
    try:
        with _open_device() as dev:
            dev.show_gauge(args.percent, args.state)
        print(f"Showed gauge: {args.percent:.0f}% ({args.state})")
    except TransportError as exc:
        sys.exit(f"error: {exc}")


def cmd_brightness(args):
    try:
        with _open_device() as dev:
            dev.set_brightness(args.value)
        print(f"Set brightness: {args.value}")
    except TransportError as exc:
        sys.exit(f"error: {exc}")


def cmd_test(args):
    try:
        with _open_device() as dev:
            for state in ("working", "waiting", "idle", "sleep", "error"):
                print(f"  status: {state} ...")
                dev.show_status(state)
                time.sleep(1.2)
            for pct, state in ((29, "idle"), (72, "working"), (95, "error")):
                print(f"  gauge: {pct}% ({state}) ...")
                dev.show_gauge(pct, state)
                time.sleep(1.4)
        print("Test complete.")
    except TransportError as exc:
        sys.exit(f"error: {exc}")


def cmd_hook(args):
    """Read a Claude Code hook event on stdin and update the Ditoo.

    Must be silent on stdout (Claude Code injects hook stdout into context) and
    must never fail in a way that disrupts the session -> always exit 0.
    """
    try:
        raw = sys.stdin.read()
        event = ""
        if raw.strip():
            try:
                event = json.loads(raw).get("hook_event_name", "")
            except json.JSONDecodeError:
                event = raw.strip()
        kind, state = HOOK_MAP.get(event, ("status", args.default))
        if state:
            with _open_device() as dev:
                if kind == "usage":
                    _show_usage_or_status(dev, state)
                else:
                    dev.show_status(state)
    except Exception as exc:  # noqa: BLE001  -- never disrupt Claude Code
        print(f"ditoo hook: {exc}", file=sys.stderr)
    sys.exit(0)


def cmd_watch_usage(args):
    print(f"Polling Claude usage every {args.interval}s (Ctrl-C to stop)...")
    try:
        while True:
            pct = usage.get_utilization()
            if pct is None:
                print("  usage unavailable (no token / API error)", file=sys.stderr)
            else:
                try:
                    with _open_device() as dev:
                        dev.show_gauge(pct, "idle")
                    print(f"  {pct:.0f}%")
                except TransportError as exc:
                    print(f"  device error: {exc}", file=sys.stderr)
            if args.once:
                break
            time.sleep(args.interval)
    except KeyboardInterrupt:
        print("\nstopped.")


def cmd_install_hooks(args):
    from .hooks import install_hooks
    install_hooks(remove=False)


def cmd_uninstall_hooks(args):
    from .hooks import install_hooks
    install_hooks(remove=True)


# --------------------------------------------------------------------------
# parser
# --------------------------------------------------------------------------
def build_parser():
    p = argparse.ArgumentParser(prog="ditoo-clawdmeter", description="Claude Code status/usage on a Divoom Ditoo")
    sub = p.add_subparsers(dest="cmd", required=True)

    sub.add_parser("list-devices", help="list paired Bluetooth devices (find the Ditoo's MAC)").set_defaults(func=cmd_list_devices)

    c = sub.add_parser("configure", help="save device config")
    c.add_argument("--transport", choices=["macos", "rfcomm"])
    c.add_argument("--mac", help="bluetooth MAC, e.g. 11-75-58-f3-0b-65")
    c.add_argument("--channel", type=int, help="rfcomm channel, Linux only (default 1)")
    c.add_argument("--brightness", type=int, help="0-100 applied on connect")
    c.set_defaults(func=cmd_configure)

    c = sub.add_parser("preview", help="render a frame to PNG (no device needed)")
    c.add_argument("what", help="a state (working/waiting/idle/sleep/error/off) or 'gauge'")
    c.add_argument("--percent", type=float, default=72.0, help="for gauge")
    c.add_argument("--state", default="idle", help="mascot state shown inside the gauge")
    c.add_argument("--scale", type=int, default=16)
    c.add_argument("-o", "--output")
    c.set_defaults(func=cmd_preview)

    c = sub.add_parser("show", help="push a status frame to the device")
    c.add_argument("state")
    c.set_defaults(func=cmd_show)

    c = sub.add_parser("gauge", help="push a usage gauge to the device")
    c.add_argument("percent", type=float)
    c.add_argument("--state", default="idle", help="mascot shown inside the ring")
    c.set_defaults(func=cmd_gauge)

    c = sub.add_parser("brightness", help="set brightness 0-100")
    c.add_argument("value", type=int)
    c.set_defaults(func=cmd_brightness)

    sub.add_parser("test", help="cycle through states/gauges on the device").set_defaults(func=cmd_test)

    c = sub.add_parser("hook", help="update device from a Claude Code hook (stdin)")
    c.add_argument("--default", default="", help="fallback state for unknown events")
    c.set_defaults(func=cmd_hook)

    c = sub.add_parser("watch-usage", help="poll Claude usage and show a gauge")
    c.add_argument("--interval", type=int, default=60)
    c.add_argument("--once", action="store_true")
    c.set_defaults(func=cmd_watch_usage)

    sub.add_parser("install-hooks", help="wire hooks into ~/.claude/settings.json").set_defaults(func=cmd_install_hooks)
    sub.add_parser("uninstall-hooks", help="remove hooks from ~/.claude/settings.json").set_defaults(func=cmd_uninstall_hooks)

    return p


def main(argv=None):
    parser = build_parser()
    args = parser.parse_args(argv)
    args.func(args)


if __name__ == "__main__":
    main()
