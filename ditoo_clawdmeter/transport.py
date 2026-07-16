"""Transport layer for talking to a Divoom Ditoo over Bluetooth Classic SPP.

Two backends:

* MacSwiftTransport -- macOS. Shells out to a small native Swift binary
                       (tools/ditoo_send.swift) that talks IOBluetooth
                       directly. This is the transport that actually reaches
                       the Ditoo's display firmware on macOS: it resolves the
                       correct RFCOMM channel via an SDP lookup of the
                       standard Serial Port Profile UUID
                       (00001101-0000-1000-8000-00805F9B34FB) rather than a
                       hardcoded channel number. The /dev/cu.* serial port
                       macOS auto-creates for the Ditoo is a DIFFERENT,
                       audio-only channel and never reaches the display --
                       do not use it.
* RfcommTransport  -- native Bluetooth RFCOMM socket. Linux only (uses
                      socket.AF_BLUETOOTH, which does not exist on macOS).
                      BlueZ multiplexes the audio and control channels
                      without macOS's channel-stealing behavior, so a direct
                      channel connect is reliable there.

The Ditoo only needs writes for everything this project does (images,
brightness, view), so reads are not implemented for RfcommTransport. The
macOS transport does capture incoming notifications (useful for a future
button-event listener) via its `listen_seconds` support.
"""

from __future__ import annotations

import os
import socket
import subprocess
from typing import Optional


class TransportError(RuntimeError):
    pass


class RfcommTransport:
    """Native Bluetooth RFCOMM socket transport (Linux only)."""

    def __init__(self, mac: str, channel: int = 1, timeout: float = 3.0):
        self.mac = mac
        self.channel = channel
        self.timeout = timeout
        self._sock = None

    def connect(self):
        if self._sock is not None:
            return
        if not hasattr(socket, "AF_BLUETOOTH"):
            raise TransportError(
                "RFCOMM sockets are not available on this platform (macOS has no "
                "AF_BLUETOOTH). Use the macOS transport instead."
            )
        try:
            sock = socket.socket(
                socket.AF_BLUETOOTH, socket.SOCK_STREAM, socket.BTPROTO_RFCOMM
            )
            sock.connect((self.mac, self.channel))
            sock.settimeout(self.timeout)
            self._sock = sock
        except Exception as exc:
            raise TransportError(
                f"could not connect RFCOMM to {self.mac} channel {self.channel}: {exc}"
            ) from exc

    def send(self, data: bytes):
        if self._sock is None:
            self.connect()
        try:
            self._sock.sendall(data)
        except Exception as exc:
            raise TransportError(f"RFCOMM send failed: {exc}") from exc

    def close(self):
        if self._sock is not None:
            try:
                self._sock.shutdown(socket.SHUT_RDWR)
            except Exception:
                pass
            try:
                self._sock.close()
            finally:
                self._sock = None


class MacSwiftTransport:
    """macOS transport: shells out to the native `ditoo_send` helper.

    Each send() invokes the helper fresh (SDP-resolve the SPP channel, open,
    write, exit) rather than holding a persistent connection -- this matches
    how the Divoom app itself reconnects per-session and has proven far more
    reliable than trying to keep a long-lived IOBluetooth channel open across
    calls. The helper's own retry loop (a handful of attempts) absorbs the
    occasional transient open failure.
    """

    def __init__(self, mac: str, timeout: float = 15.0, max_attempts: int = 6,
                 send_retries: int = 3):
        self.mac = mac.replace(":", "-")
        self.timeout = timeout
        self.max_attempts = max_attempts
        self.send_retries = send_retries
        self._binary = self._find_binary()

    @staticmethod
    def _find_binary() -> str:
        here = os.path.dirname(os.path.abspath(__file__))
        candidate = os.path.join(here, "bin", "ditoo_send")
        if os.path.exists(candidate):
            return candidate
        raise TransportError(
            f"native helper not found at {candidate}. Build it with: "
            "tools/build_native.sh (requires Xcode command line tools)."
        )

    def connect(self):
        pass  # no persistent connection; see class docstring

    def send(self, data: bytes):
        """Push a frame, self-retrying a few times.

        Even with the correct SDP-resolved channel, opening it can fail
        transiently (macOS's Bluetooth stack juggling the Ditoo's audio
        profile) roughly as often as it succeeds. Retrying here means a
        single CLI/hook invocation absorbs that instead of surfacing a
        one-off failure to the caller.
        """
        hexpayload = bytes(data).hex()
        last_error = None
        for attempt in range(1, self.send_retries + 1):
            try:
                proc = subprocess.run(
                    [self._binary, self.mac, hexpayload, "0", str(self.max_attempts)],
                    capture_output=True, text=True, timeout=self.timeout,
                )
            except subprocess.TimeoutExpired as exc:
                last_error = f"native helper timed out: {exc}"
                continue
            if proc.returncode == 0 and "WROTE" in proc.stdout:
                return
            last_error = (
                f"native helper failed (exit {proc.returncode}): "
                f"{proc.stderr.strip() or proc.stdout.strip()}"
            )
        raise TransportError(f"{last_error} (after {self.send_retries} attempts)")

    def close(self):
        pass


def make_transport(
    transport: str = "macos",
    mac: Optional[str] = None,
    channel: int = 1,
    **_ignored,
):
    """Factory. transport is 'macos' (native Swift helper) or 'rfcomm' (Linux)."""
    if transport in ("macos", "iobt", "iobluetooth", "swift"):
        if not mac:
            raise TransportError("macos transport needs a --mac address")
        return MacSwiftTransport(mac)
    if transport == "rfcomm":
        if not mac:
            raise TransportError("rfcomm transport needs a --mac address")
        return RfcommTransport(mac, channel)
    raise TransportError(f"unknown transport: {transport}")
