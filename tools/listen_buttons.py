#!/usr/bin/env python3
"""Listen for Ditoo button/lever presses and log them.

Runs the native macOS RFCOMM helper in a long-lived listen session and
decodes the known button/lever signatures (identified by live testing):

  type 0x09 -> volume button (+/-): payload holds the new volume level
  type 0x46 -> brightness button: device echoes a full view/state dump
  type 0xbd -> lever pulled: device reports switching to a built-in design

M and the arrow buttons don't emit anything over Bluetooth (local-only),
so they can't be detected this way.

Usage:
    python3 tools/listen_buttons.py [MAC] [--log FILE]

Ctrl-C to stop.
"""

from __future__ import annotations

import argparse
import datetime
import os
import re
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
BINARY = os.path.join(os.path.dirname(HERE), "ditoo_clawdmeter", "bin", "ditoo_send")
RX_RE = re.compile(r"RX ([0-9a-f ]+)")

_last_volume = {"value": None}


def decode(hexbytes: str) -> str:
    b = bytes.fromhex(hexbytes.replace(" ", ""))
    # frame: 01 len_lo len_hi 04 <type> 55 ...data... cksum_lo cksum_hi 02
    if len(b) < 6 or b[0] != 0x01 or b[3] != 0x04:
        return f"unknown frame: {hexbytes}"
    kind = b[4]
    data = b[6:-3]
    if kind == 0x09:
        level = data[0] if data else None
        prev = _last_volume["value"]
        direction = ""
        if prev is not None and level is not None:
            if level > prev:
                direction = " (+ pressed)"
            elif level < prev:
                direction = " (- pressed)"
        _last_volume["value"] = level
        return f"VOLUME button -> level={level}{direction}"
    if kind == 0x46:
        return f"BRIGHTNESS button -> view/state changed ({len(data)} bytes)"
    if kind == 0xBD:
        return "LEVER pulled"
    return f"unknown event type=0x{kind:02x} data={data.hex(' ')}"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("mac", nargs="?", default=os.environ.get("DITOO_MAC"),
                     help="Ditoo Bluetooth MAC (e.g. 11-75-58-f3-0b-65)")
    ap.add_argument("--log", default=os.path.expanduser("~/.config/ditoo-clawdmeter/buttons.log"))
    args = ap.parse_args()

    if not args.mac:
        sys.exit("usage: listen_buttons.py <MAC>  (or set DITOO_MAC)")
    if not os.path.exists(BINARY):
        sys.exit(f"native helper not found at {BINARY}; run tools/build_native.sh first")

    os.makedirs(os.path.dirname(args.log), exist_ok=True)
    print(f"Listening for Ditoo button events (Ctrl-C to stop). Logging to {args.log}")

    proc = subprocess.Popen(
        [BINARY, args.mac, "-", "86400", "6"],
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, bufsize=1,
    )
    try:
        with open(args.log, "a") as logf:
            for line in proc.stdout:
                line = line.rstrip("\n")
                m = RX_RE.search(line)
                if not m:
                    if "channel open OK" in line or "LISTENING" in line or "resolved" in line:
                        print(line)
                    continue
                event = decode(m.group(1))
                ts = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
                entry = f"[{ts}] {event}"
                print(entry)
                logf.write(entry + "\n")
                logf.flush()
    except KeyboardInterrupt:
        print("\nstopping.")
    finally:
        proc.terminate()


if __name__ == "__main__":
    main()
