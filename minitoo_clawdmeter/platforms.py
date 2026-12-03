"""What differs per operating system in `setup`, `list-devices` and `doctor`:
which transport to configure (and which ones can work at all), how to list
the paired Bluetooth devices, and what to tell the user about pairing,
finding the address by hand and permissions.

Supporting another system means adding a Platform subclass and registering it
in PLATFORMS under its sys.platform prefix; setup's steps, prompts, config
and hooks are shared. A system without an entry still runs setup, with
discovery replaced by --mac (or a typed address).

Low-level OS services (file locks, processes, the Windows registry) are not
here but in oscompat.py; this module only decides what to do with them.

Stdlib only; subprocess is imported lazily.
"""

from __future__ import annotations

import json
import re
import sys
from collections import namedtuple

from . import config

Device = namedtuple("Device", "name mac connected")  # connected: True/False, None = unknown

# Transports that talk to the OS through Python's Bluetooth sockets (and so
# need socket.AF_BLUETOOTH / BTPROTO_RFCOMM in the running Python).
SOCKET_TRANSPORTS = ("rfcomm", "windows")


class DiscoveryError(RuntimeError):
    """Paired devices could not be listed (the message says why)."""


def is_minitoo(name) -> bool:
    return "minitoo" in str(name or "").lower()


def minitoos(devices) -> list:
    """The devices named like a MiniToo, one per address, in order."""
    seen, out = set(), []
    for dev in devices or []:
        if is_minitoo(dev.name) and dev.mac not in seen:
            seen.add(dev.mac)
            out.append(dev)
    return out


def _device(name, address, connected):
    """A Device with the address in the stored form, or None if it is not one."""
    try:
        return Device(name, config.normalize_mac(address), connected)
    except ValueError:
        return None


def bluetooth_sockets() -> bool:
    """Whether this Python can open RFCOMM sockets (the rfcomm/windows transports)."""
    from . import transport
    return transport._have_rfcomm_sockets()  # noqa: SLF001 -- the transport's own test


def _run(argv, timeout=30):
    import subprocess
    try:
        return subprocess.run(argv, capture_output=True, text=True, timeout=timeout)
    except (OSError, subprocess.SubprocessError) as exc:
        raise DiscoveryError("could not run %s: %s" % (argv[0], exc)) from None


class Platform:
    """Defaults for a system we know nothing specific about."""

    key = "other"
    label = sys.platform
    # Transport `setup` configures; None keeps the one in the config.
    transport = None
    # Transports that can work here; None = do not check.
    transports = None
    can_discover = False
    pair_hint = "Pair the MiniToo with this computer over Bluetooth."
    # How to find the MiniToo's address by hand when discovery cannot (None: no advice).
    address_hint = None
    ping_hints: list = []

    def discover(self) -> list:
        """[Device]; raises DiscoveryError."""
        raise DiscoveryError("listing paired devices is not supported on %s" % self.label)

    def transport_problem(self, transport) -> str | None:
        """Why `transport` cannot work on this system, or None."""
        if self.transports is not None and transport not in self.transports:
            return "the %s transport does not work on %s" % (transport, self.label)
        return None


# ---------------------------------------------------------------------------
# macOS
# ---------------------------------------------------------------------------
def parse_system_profiler(data) -> list:
    """`system_profiler SPBluetoothDataType -json` -> [Device]."""
    devices = []
    if not isinstance(data, dict):
        return devices
    for controller in data.get("SPBluetoothDataType", []) or []:
        if not isinstance(controller, dict):
            continue
        for key, connected in (("device_connected", True), ("device_not_connected", False)):
            for entry in controller.get(key, []) or []:
                if not isinstance(entry, dict):
                    continue
                for name, props in entry.items():
                    if isinstance(props, dict) and props.get("device_address"):
                        dev = _device(name, props["device_address"], connected)
                        if dev is not None:
                            devices.append(dev)
    return devices


class MacOS(Platform):
    key = "macos"
    label = "macOS"
    transport = "macos"
    transports = ("macos",)  # no AF_BLUETOOTH sockets on macOS: rfcomm cannot work
    can_discover = True
    pair_hint = "Turn the MiniToo on and pair it in System Settings > Bluetooth."
    ping_hints = ["If macOS asks to allow Bluetooth for your terminal, allow it "
                  "(System Settings > Privacy & Security > Bluetooth)."]

    def discover(self) -> list:
        out = _run(["system_profiler", "SPBluetoothDataType", "-json"])
        if out.returncode != 0:
            raise DiscoveryError("system_profiler failed: %s" % ((out.stderr or "").strip() or out.returncode))
        try:
            data = json.loads(out.stdout or "{}")
        except ValueError:
            raise DiscoveryError("could not parse system_profiler output") from None
        return parse_system_profiler(data)


# ---------------------------------------------------------------------------
# Linux (BlueZ). The rfcomm transport is untested on hardware; so is this.
# ---------------------------------------------------------------------------
_BLUETOOTHCTL_RE = re.compile(r"^Device\s+([0-9A-Fa-f]{2}(?::[0-9A-Fa-f]{2}){5})\s+(.*)$")


def parse_bluetoothctl(text) -> list:
    """`bluetoothctl devices Paired` output -> [Device] (connection unknown: False)."""
    devices = []
    for line in (text or "").splitlines():
        match = _BLUETOOTHCTL_RE.match(line.strip())
        if match:
            devices.append(Device(match.group(2).strip(), config.normalize_mac(match.group(1)), False))
    return devices


class Linux(Platform):
    key = "linux"
    label = "Linux"
    transport = "rfcomm"
    transports = ("rfcomm",)
    can_discover = True
    pair_hint = "Pair and trust the MiniToo with bluetoothctl (power on, scan on, pair MAC, trust MAC)."

    def discover(self) -> list:
        # BlueZ 5.65+ takes a filter; older versions have `paired-devices`.
        for argv in (["bluetoothctl", "devices", "Paired"], ["bluetoothctl", "paired-devices"]):
            out = _run(argv, timeout=15)
            if out.returncode == 0:
                devices = parse_bluetoothctl(out.stdout)
                if devices or argv[-1] == "paired-devices":
                    return devices
        raise DiscoveryError("bluetoothctl could not list paired devices: %s" % (
            (out.stderr or "").strip() or "exit %s" % out.returncode))


# ---------------------------------------------------------------------------
# Windows (experimental: never run on Windows hardware). No helper to build:
# the windows transport is a Winsock RFCOMM socket in Python. The paired
# devices come from the registry (oscompat.windows_paired_devices).
# ---------------------------------------------------------------------------
class Windows(Platform):
    key = "windows"
    label = "Windows"
    transport = "windows"
    transports = ("windows",)
    can_discover = True
    pair_hint = "Turn the MiniToo on and pair it in Settings > Bluetooth & devices > Add device."
    address_hint = ("Find the address in Device Manager instead: Bluetooth > the MiniToo > Properties > "
                    "Details > \"Bluetooth device address\" (e.g. AABBCCDDEEFF), then pass it with --mac.")
    ping_hints = ["Windows support is experimental and has not been tried on real hardware yet."]

    def discover(self) -> list:
        from . import oscompat
        try:
            found = oscompat.windows_paired_devices()
        except OSError as exc:
            raise DiscoveryError("could not read the paired Bluetooth devices from the registry (%s)"
                                 % exc) from None
        return [Device(*entry) for entry in found]  # connected: None (the registry does not say)


PLATFORMS = {"darwin": MacOS, "linux": Linux, "win32": Windows}


def current(sys_platform: str | None = None) -> Platform:
    name = sys_platform or sys.platform
    for prefix, cls in PLATFORMS.items():
        if name.startswith(prefix):
            return cls()
    return Platform()
