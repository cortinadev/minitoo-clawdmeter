#!/usr/bin/env python3
"""Passively log what the MiniToo sends on its app channel (button hunting).

Opens the channel (sending only the read-only volume probe), then listens and
prints every frame the device sends, decoding the ones we understand:

  04 09 55 <level>  volume level (also the answer to our probe)
  04 bd 55 ...      "shown/switched" status report (seen after an upload)
  04 f7 55 ...      periodic keepalive (hidden unless --keepalives)

Which physical controls of the MiniToo emit anything over Bluetooth has NOT
been mapped yet; unknown frames are printed raw so they can be identified.
Nothing but the volume query is ever sent.

The device accepts one client at a time, so this holds the same device lock
as `minitoo-clawdmeter sync` while it listens: display updates wait (and give
up after a few minutes) until it exits.

Usage:
    python3 tools/listen_buttons.py [--mac MAC] [--seconds 600] [--keepalives] [--log FILE]
"""

from __future__ import annotations

import argparse
import contextlib
import datetime
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from minitoo_clawdmeter import config, protocol  # noqa: E402
from minitoo_clawdmeter.transport import TransportError, make_transport  # noqa: E402

_last_volume = {"value": None}


def decode(frame: bytes) -> str:
    parsed = protocol.parse_response(frame)
    if parsed is None:
        return f"unknown frame: {frame.hex(' ')}"
    cmd, status, data = parsed
    if cmd == protocol.CMD_GET_VOLUME and data:
        level, prev = data[0], _last_volume["value"]
        _last_volume["value"] = level
        change = "" if prev is None or prev == level else f" (was {prev})"
        return f"VOLUME level={level}{change}"
    if cmd == protocol.RESP_KEEPALIVE:
        return f"keepalive data={data.hex(' ')}"
    if cmd == protocol.RESP_SHOWN:
        return f"STATUS 0xbd data={data.hex(' ')}"
    return f"event cmd=0x{cmd:02x} status=0x{status:02x} data={data.hex(' ')}"


def _device_lock():
    try:
        from minitoo_clawdmeter.sync import device_lock
    except Exception:  # noqa: BLE001 -- the app layer may be absent/changing
        print("(device lock unavailable: not coordinating with sync)", file=sys.stderr)
        return contextlib.nullcontext()
    return device_lock(on_wait=lambda: print("waiting for the device lock...", file=sys.stderr))


def main():
    cfg = config.load()
    ap = argparse.ArgumentParser(description="Log frames sent by the MiniToo.")
    ap.add_argument("--mac", default=cfg.get("mac"), help="MiniToo MAC (default: from config)")
    ap.add_argument("--seconds", type=float, default=600.0, help="how long to listen")
    ap.add_argument("--keepalives", action="store_true", help="also print keepalive frames")
    ap.add_argument("--log", default=config.data_path("buttons.log"))
    args = ap.parse_args()
    if not args.mac:
        sys.exit("no MAC: pass --mac or run `minitoo-clawdmeter configure --mac ...`")

    transport = make_transport(cfg.get("transport") or "macos", args.mac, cfg.get("channel") or 1)
    os.makedirs(os.path.dirname(args.log), exist_ok=True)
    print(f"Listening for {args.seconds:.0f}s (Ctrl-C to stop). Logging to {args.log}")
    with open(args.log, "a") as logf:
        def on_rx(frame: bytes):
            entry = f"[{datetime.datetime.now():%Y-%m-%d %H:%M:%S}] {decode(frame)}"
            print(entry, flush=True)
            logf.write(entry + "\n")
            logf.flush()

        try:
            with _device_lock():
                transport.run_job([], listen=args.seconds, on_rx=on_rx,
                                  show_keepalives=args.keepalives)
        except TransportError as exc:
            sys.exit(f"error: {exc}")
        except KeyboardInterrupt:
            print("\nstopped.")


if __name__ == "__main__":
    main()
