"""Transport layer: run a "job" (a list of protocol packets) on the MiniToo.

A job is played over one RFCOMM connection: open the channel (with retries),
check it is alive, write the packets in order (after an animation announce,
wait for the device to ask for the data), wait for the "shown" reply after an
animation, optionally wait for the answer to a query, then close. Every step
has a timeout; nothing here can hang.

Backends (all return the same result dict and raise TransportError):

* MacSwiftTransport -- macOS. Runs the native helper (minitoo_send.swift,
  built by `setup`; native.py says where the binary lives) once per job and
  parses its RESULT line. IOBluetooth on macOS is the only thing that
  reaches the MiniToo's app channel; /dev/cu.DivoomMiniToo-Audio does not.
  Writing the instant the channel opens can leave the link "dead" (open, but
  the device never answers, for seconds up to ~2 minutes): both backends wait
  ``settle`` seconds after opening (0/42 dead with 0.2-0.4 s vs 2/10 without).
  As a safety net a dead or failed open is retried in a NEW helper process
  after a growing pause (a dead link never recovered within one process).
* RfcommTransport -- Linux (BlueZ AF_BLUETOOTH socket), same sequence in
  Python. Not testable on macOS; only covered by unit tests with a fake socket.
* WindowsRfcommTransport -- Windows (Winsock AF_BLUETOOTH/BTPROTO_RFCOMM
  socket, CPython 3.9+), the very same Python sequence, retries and pauses
  as RfcommTransport. Experimental: never run on Windows hardware, only
  covered by unit tests with a fake socket.

Result dict keys (always present): ok, code, stage, attempts, processes,
open_ms, sent, announce_ack, final_ack, elapsed_s, rx (list of hex frames),
response (hex frame or None), error (str or None).

Pure stdlib: no Pillow here, so importing this module stays cheap.
"""

from __future__ import annotations

import os
import socket
import subprocess
import tempfile
import time
from typing import Callable, Dict, List, Optional, Sequence

from . import config, protocol


class TransportError(RuntimeError):
    def __init__(self, message: str, result: Optional[dict] = None):
        super().__init__(message)
        self.result = result or {}


# Helper exit codes (see minitoo_send.swift).
EXIT_OK = 0
EXIT_OPEN_FAILED = 2
EXIT_BAD_ADDRESS = 3
EXIT_ANNOUNCE = 4
EXIT_WRITE = 5
EXIT_NO_RESPONSE = 6
EXIT_TIMEOUT = 7
EXIT_FORBIDDEN = 8
EXIT_DEAD_CHANNEL = 9
EXIT_USAGE = 64
EXIT_BAD_JOB = 65

# Worth a fresh attempt (new process / new socket); the rest are permanent.
RETRYABLE = {EXIT_OPEN_FAILED, EXIT_ANNOUNCE, EXIT_WRITE, EXIT_NO_RESPONSE, EXIT_TIMEOUT, EXIT_DEAD_CHANNEL}

# Defaults shared by both backends (seconds). open_timeout below ~1 s made
# dead links much more frequent on the MiniToo; 2 s is the measured sweet spot.
DEFAULTS = {
    "open_timeout": 2.0,
    "attempts": 3,          # open attempts per process/connection
    "retry_pause": 0.5,     # after closing a stalled attempt
    "settle": 0.3,          # pause between open and first write (see below)
    "probe": 1.0,           # liveness probe (volume query) timeout
    "gap": 0.01,            # between packets
    "ack_timeout": 3.0,     # announce -> "send it" reply
    "final_timeout": 3.0,   # last chunk -> "shown" reply
    "response_timeout": 3.0,
    "linger": 0.3,          # before closing (lets simple commands land)
    # Whole-job tries in fresh processes/connections, with exponential backoff
    # (2 s, 4 s, 8 s): after a dead link the MiniToo stayed unreachable for
    # 4-14 s in testing, and connecting again sooner just fails again.
    "process_retries": 4,
    "process_pause": 2.0,
    # A plain open failure (nothing ever answered) only happened with the
    # device off/out of range: don't spend 40 s on it.
    "open_failed_retries": 2,
    "budget_margin": 3.0,   # slack added to the computed per-run budget
    "kill_margin": 5.0,     # extra time before Python kills a stuck helper
}


def _normalise_mac(mac: str, sep: str) -> str:
    """The address in the form the OS API wants: config.normalize_mac (any
    accepted spelling, e.g. AABBCCDDEEFF as Windows shows it), then `sep`
    between the bytes. Something that is not an address is passed on as
    given (stripped): the helper or the socket reports it."""
    try:
        mac = config.normalize_mac(mac)
    except ValueError:
        mac = mac.strip()
    return mac.replace(":", "-").replace("-", sep)


def _new_result() -> dict:
    return {
        "ok": False, "code": None, "stage": "init", "attempts": 0, "processes": 0,
        "open_ms": None, "sent": 0, "announce_ack": None, "final_ack": None,
        "elapsed_s": 0.0, "rx": [], "response": None, "error": None,
    }


def _should_retry(opts: dict, code, attempt: int) -> bool:
    """Whether a whole-job try that ended with ``code`` deserves another one."""
    if code == EXIT_OK or code not in RETRYABLE:
        return False
    if code == EXIT_OPEN_FAILED and attempt >= opts["open_failed_retries"]:
        return False
    return attempt < opts["process_retries"]


def _backoff(opts: dict, attempt: int) -> float:
    """Pause before whole-job try ``attempt + 1``."""
    return opts["process_pause"] * (2 ** (attempt - 1))


def _job_budget(n_packets: int, opts: dict, expect: bool, listen: float) -> float:
    """Upper bound for one job run, used as the helper's global timeout."""
    per_attempt = opts["open_timeout"] + opts["retry_pause"]
    budget = opts["attempts"] * per_attempt + opts["settle"] + opts["probe"]
    budget += n_packets * (opts["gap"] + 0.05) + opts["ack_timeout"] + opts["final_timeout"]
    if expect:
        budget += opts["response_timeout"]
    return budget + opts["linger"] + listen + opts["budget_margin"]


_NUMERIC_FIELDS = {
    "ok", "code", "packets", "bytes", "attempts", "open_ms", "mtu", "sent", "send_ms",
    "announce_ack", "announce_ms", "final_ack", "final_ms", "keepalives", "total_ms",
}


def parse_result_line(line: str) -> Dict[str, object]:
    """Parse ``RESULT k=v k=v ...``; known numeric fields become ints.

    Other values (stage, error, response hex...) stay strings -- a hex
    response can consist of digits only.
    """
    fields: Dict[str, object] = {}
    for token in line.strip().split()[1:]:
        key, _, value = token.partition("=")
        if key in _NUMERIC_FIELDS and value.lstrip("-").isdigit():
            fields[key] = int(value)
        else:
            fields[key] = value
    return fields


# ---------------------------------------------------------------------------
# macOS: native helper
# ---------------------------------------------------------------------------
class MacSwiftTransport:
    """Runs one native helper process per job (no persistent connection)."""

    def __init__(self, mac: str, channel: int = 1, binary: Optional[str] = None, **options):
        self.mac = _normalise_mac(mac, "-")
        self.channel = int(channel or 1)
        self.options = dict(DEFAULTS)
        self.options.update({k: v for k, v in options.items() if v is not None})
        self._binary = binary

    @property
    def binary(self) -> str:
        if self._binary is None:
            from . import native
            self._binary = native.helper_path()
        return self._binary

    def connect(self):
        if not os.access(self.binary, os.X_OK):
            raise TransportError(
                f"native helper not found at {self.binary}. Run: minitoo-clawdmeter setup "
                "(it builds the helper; needs the Xcode Command Line Tools)."
            )

    def close(self):
        pass

    def _argv(self, job_path: str, expect: Optional[int], listen: float, budget: float,
              keepalives: bool = False) -> List[str]:
        o = self.options
        argv = [
            self.binary, self.mac, job_path,
            "--channel", str(self.channel),
            "--attempts", str(int(o["attempts"])),
            "--open-timeout", str(o["open_timeout"]),
            "--retry-pause", str(o["retry_pause"]),
            "--settle", str(o["settle"]),
            "--probe", str(o["probe"]),
            "--gap", str(o["gap"]),
            "--ack-timeout", str(o["ack_timeout"]),
            "--final-timeout", str(o["final_timeout"]),
            "--response-timeout", str(o["response_timeout"]),
            "--linger", str(o["linger"]),
            "--timeout", str(round(budget, 2)),
        ]
        if expect is not None:
            argv += ["--expect", f"{expect:02x}"]
        if listen > 0:
            argv += ["--listen", str(listen)]
        if keepalives:
            argv += ["--keepalives", "1"]
        return argv

    def _run_once(self, job_path: str, expect: Optional[int], listen: float,
                  n_packets: int, on_rx: Optional[Callable[[bytes], None]],
                  keepalives: bool = False) -> dict:
        budget = _job_budget(n_packets, self.options, expect is not None, 0.0)
        argv = self._argv(job_path, expect, listen, budget, keepalives)
        hard_limit = budget + listen + self.options["kill_margin"]  # helper's own timeout + margin
        result = {"rx": []}
        lines: List[str] = []
        streaming = on_rx is not None
        try:
            # When streaming, stderr is merged into stdout so a long listen can
            # never stall on a full, unread stderr pipe.
            proc = subprocess.Popen(
                argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT if streaming else subprocess.PIPE, text=True,
            )
        except OSError as exc:
            raise TransportError(f"cannot run native helper: {exc}") from exc
        err = ""
        try:
            if not streaming:
                out, err = proc.communicate(timeout=hard_limit)
                lines = out.splitlines()
            else:
                # Stream RX lines as they arrive (listen mode). The helper's own
                # global timeout ends the stream; the deadline is a backstop.
                deadline = time.monotonic() + hard_limit
                log_lines = []
                for line in proc.stdout:  # type: ignore[union-attr]
                    line = line.rstrip("\n")
                    if line.startswith("RX "):
                        lines.append(line)
                        on_rx(bytes.fromhex(line[3:].strip()))
                    elif line.startswith("RESULT "):
                        lines.append(line)
                    else:
                        log_lines.append(line)
                    if time.monotonic() > deadline:
                        raise subprocess.TimeoutExpired(argv, hard_limit)
                err = "\n".join(log_lines)
                proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.communicate()
            return {"code": EXIT_TIMEOUT, "stage": "timeout", "ok": 0,
                    "error": f"helper killed after {hard_limit:.0f}s", "rx": []}
        except BaseException:
            # Interrupted from outside (the caller's SIGALRM deadline, Ctrl-C...):
            # never leave the helper running on its own with the channel open.
            proc.kill()
            try:
                proc.wait(timeout=5)
            except BaseException:  # noqa: BLE001 -- best effort, we are already failing
                pass
            raise
        finally:
            for pipe in (proc.stdout, proc.stderr):
                if pipe is not None and not pipe.closed:
                    pipe.close()
        for line in lines:
            if line.startswith("RX "):
                result["rx"].append(line[3:].strip())
            elif line.startswith("RESULT "):
                result.update(parse_result_line(line))
        if "code" not in result:
            result.update({"code": proc.returncode if proc.returncode is not None else -1,
                           "stage": "helper", "ok": 0})
        if not result.get("ok"):
            detail = (err or "").strip().splitlines()[-3:]
            result.setdefault("error", "helper failed")
            result["log"] = " | ".join(detail)
        return result

    def run_job(self, packets: Sequence[bytes], expect: Optional[int] = None,
                listen: float = 0.0, on_rx: Optional[Callable[[bytes], None]] = None,
                show_keepalives: bool = False) -> dict:
        """Play ``packets`` on one connection; see the module docstring.

        ``expect``: opcode whose response must arrive (stored as ``response``).
        ``listen``: keep the channel open that many seconds afterwards.
        ``on_rx``: called with every received frame as it arrives (keepalives
        only when ``show_keepalives``).
        """
        self.connect()
        for packet in packets:
            if protocol.packet_command(packet) in protocol.FORBIDDEN_OPCODES:
                raise TransportError(f"refusing forbidden opcode 0x{packet[3]:02x}")
        start = time.monotonic()
        summary = _new_result()
        fd, job_path = tempfile.mkstemp(prefix="minitoo-job-", suffix=".bin")
        try:
            with os.fdopen(fd, "wb") as fh:
                fh.write(protocol.encode_job(packets))
            if not packets:
                job_arg = "none"
            else:
                job_arg = job_path
            tries = max(1, int(self.options["process_retries"]))
            last: dict = {}
            for attempt in range(1, tries + 1):
                last = self._run_once(job_arg, expect, listen, len(packets), on_rx, show_keepalives)
                summary["processes"] = attempt
                if not _should_retry(self.options, last.get("code"), attempt):
                    break
                if attempt < tries:
                    time.sleep(_backoff(self.options, attempt))
        finally:
            try:
                os.unlink(job_path)
            except OSError:
                pass
        summary["elapsed_s"] = round(time.monotonic() - start, 3)
        for key in ("code", "stage", "attempts", "open_ms", "sent", "send_ms", "final_ms",
                    "announce_ms", "mtu", "keepalives", "error", "log"):
            if key in last:
                summary[key] = last[key]
        summary["ok"] = last.get("code") == EXIT_OK
        summary["rx"] = last.get("rx", [])
        if "announce_ack" in last:
            summary["announce_ack"] = bool(last["announce_ack"])
        if "final_ack" in last:
            summary["final_ack"] = bool(last["final_ack"])
        if last.get("response"):
            summary["response"] = last["response"]
        if not summary["ok"]:
            raise TransportError(
                f"MiniToo job failed at stage '{summary['stage']}' "
                f"(code {summary['code']}: {summary.get('error')}) after {summary['processes']} "
                f"helper run(s); {summary.get('log', '')}".rstrip("; "),
                summary,
            )
        return summary


# ---------------------------------------------------------------------------
# Linux: BlueZ RFCOMM socket, same sequence in Python
# ---------------------------------------------------------------------------
class _Stalled(Exception):
    """Internal: a step of the job failed with a helper-compatible code."""

    def __init__(self, code: int, stage: str, error: str):
        super().__init__(error)
        self.code, self.stage, self.error = code, stage, error


class _FrameReader:
    """Collects device frames from a socket, ignoring keepalives."""

    def __init__(self, sock, clock=time.monotonic):
        self.sock = sock
        self.clock = clock
        self.buffer = b""
        self.frames: List[bytes] = []
        self.keepalives = 0
        self.on_rx: Optional[Callable[[bytes], None]] = None
        self.show_keepalives = False

    def poll(self, timeout: float):
        self.sock.settimeout(max(0.001, timeout))
        try:
            data = self.sock.recv(4096)
        except socket.timeout:
            return
        except OSError as exc:
            raise _Stalled(EXIT_WRITE, "read", f"recv failed: {exc}")
        if not data:
            raise _Stalled(EXIT_WRITE, "read", "connection closed by device")
        frames, self.buffer = protocol.split_frames(self.buffer + data)
        for frame in frames:
            resp = protocol.parse_response(frame)
            if resp and resp[0] == protocol.RESP_KEEPALIVE:
                self.keepalives += 1
                if self.on_rx and self.show_keepalives:
                    self.on_rx(frame)
                continue
            self.frames.append(frame)
            if self.on_rx:
                self.on_rx(frame)

    def find(self, cmd: int, start: int = 0) -> Optional[bytes]:
        for frame in self.frames[start:]:
            resp = protocol.parse_response(frame)
            if resp and resp[0] == cmd:
                return frame
        return None

    def wait_for(self, cmd: int, start: int, timeout: float) -> Optional[bytes]:
        deadline = self.clock() + timeout
        while True:
            found = self.find(cmd, start)
            if found is not None:
                return found
            remaining = deadline - self.clock()
            if remaining <= 0:
                return None
            self.poll(min(remaining, 0.05))

    def pump(self, seconds: float):
        deadline = self.clock() + seconds
        while self.clock() < deadline:
            self.poll(min(deadline - self.clock(), 0.05))


def run_job_on_socket(sock, packets: Sequence[bytes], *, opts: dict, expect: Optional[int] = None,
                      listen: float = 0.0, on_rx=None, show_keepalives: bool = False,
                      probe: bool = True, clock=time.monotonic) -> dict:
    """The job sequence on an already-connected stream socket (testable)."""
    reader = _FrameReader(sock, clock)
    reader.show_keepalives = show_keepalives
    result = _new_result()
    if opts.get("settle", 0) > 0:
        reader.pump(opts["settle"])  # never write the instant the link opens
    if probe and opts["probe"] > 0:
        mark = len(reader.frames)
        sock.sendall(protocol.build_volume_query())
        if reader.wait_for(protocol.CMD_GET_VOLUME, mark, opts["probe"]) is None:
            raise _Stalled(EXIT_DEAD_CHANNEL, "open", "dead-channel")
    reader.on_rx = on_rx
    job_mark = len(reader.frames)
    animation_mark = None
    send_start = clock()
    for i, packet in enumerate(packets):
        mark = len(reader.frames)
        try:
            sock.sendall(packet)
        except OSError as exc:
            raise _Stalled(EXIT_WRITE, "send", f"write failed: {exc}")
        result["sent"] += 1
        if protocol.is_announce(packet):
            animation_mark = mark
            reply = reader.wait_for(protocol.CMD_ANIMATION, mark, opts["ack_timeout"])
            result["announce_ack"] = reply is not None
            if reply is None:
                raise _Stalled(EXIT_ANNOUNCE, "announce", "no-announce-reply")
            if protocol.parse_response(reply)[2][:1] != b"\x00":
                raise _Stalled(EXIT_ANNOUNCE, "announce", f"announce-refused-{reply.hex()}")
        elif i < len(packets) - 1 and opts["gap"] > 0:
            reader.pump(opts["gap"])
    result["send_ms"] = int((clock() - send_start) * 1000)
    if animation_mark is not None:
        result["final_ack"] = reader.wait_for(protocol.RESP_SHOWN, animation_mark, opts["final_timeout"]) is not None
    if expect is not None:
        reply = reader.wait_for(expect, job_mark, opts["response_timeout"])
        if reply is None:
            raise _Stalled(EXIT_NO_RESPONSE, "response", f"no-response-to-0x{expect:02x}")
        result["response"] = reply.hex()
    if listen > 0:
        reader.pump(listen)
    elif opts["linger"] > 0:
        reader.pump(opts["linger"])
    result["rx"] = [f.hex() for f in reader.frames[job_mark:]]
    result["keepalives"] = reader.keepalives
    result.update(ok=True, code=EXIT_OK, stage="done")
    return result


def _have_rfcomm_sockets() -> bool:
    return hasattr(socket, "AF_BLUETOOTH") and hasattr(socket, "BTPROTO_RFCOMM")


class RfcommTransport:
    """Native Bluetooth RFCOMM socket transport (Linux/BlueZ only)."""

    # TransportError text when this Python has no RFCOMM sockets.
    unavailable = ("RFCOMM sockets are not available on this platform (macOS has no "
                   "AF_BLUETOOTH). Use the macos transport instead.")

    def __init__(self, mac: str, channel: int = 1, socket_factory=None, **options):
        # Both BlueZ and Winsock (CPython's setbdaddr) want "AA:BB:CC:DD:EE:FF".
        self.mac = _normalise_mac(mac, ":")
        self.channel = int(channel or 1)
        self.options = dict(DEFAULTS)
        self.options.update({k: v for k, v in options.items() if v is not None})
        self._factory = socket_factory

    def _make_socket(self):
        if self._factory is not None:
            return self._factory()
        if not _have_rfcomm_sockets():
            raise TransportError(self.unavailable)
        return socket.socket(socket.AF_BLUETOOTH, socket.SOCK_STREAM, socket.BTPROTO_RFCOMM)

    def connect(self):
        if self._factory is None and not _have_rfcomm_sockets():
            self._make_socket()  # raises the explanatory TransportError

    def close(self):
        pass

    def _open(self, result: dict):
        o = self.options
        last_error = "no attempt made"
        start = time.monotonic()
        for attempt in range(1, int(o["attempts"]) + 1):
            result["attempts"] = attempt
            sock = self._make_socket()
            try:
                sock.settimeout(o["open_timeout"])
                sock.connect((self.mac, self.channel))
                result["open_ms"] = int((time.monotonic() - start) * 1000)
                return sock
            except OSError as exc:
                last_error = str(exc)
                try:
                    sock.close()
                except OSError:
                    pass
                if attempt < o["attempts"]:
                    time.sleep(o["retry_pause"])
        result["open_ms"] = int((time.monotonic() - start) * 1000)
        raise _Stalled(EXIT_OPEN_FAILED, "open", f"open-failed: {last_error}")

    def run_job(self, packets: Sequence[bytes], expect: Optional[int] = None,
                listen: float = 0.0, on_rx: Optional[Callable[[bytes], None]] = None,
                show_keepalives: bool = False) -> dict:
        for packet in packets:
            if protocol.packet_command(packet) in protocol.FORBIDDEN_OPCODES:
                raise TransportError(f"refusing forbidden opcode 0x{packet[3]:02x}")
        start = time.monotonic()
        tries = max(1, int(self.options["process_retries"]))
        summary = _new_result()
        for attempt in range(1, tries + 1):
            summary["processes"] = attempt
            sock = None
            try:
                sock = self._open(summary)
                done = run_job_on_socket(sock, packets, opts=self.options, expect=expect,
                                         listen=listen, on_rx=on_rx,
                                         show_keepalives=show_keepalives)
                for key in ("attempts", "open_ms", "processes"):
                    done[key] = summary[key]
                done["elapsed_s"] = round(time.monotonic() - start, 3)
                return done
            except _Stalled as stalled:
                summary.update(code=stalled.code, stage=stalled.stage, error=stalled.error)
                if attempt == tries or not _should_retry(self.options, stalled.code, attempt):
                    break
                time.sleep(_backoff(self.options, attempt))
            finally:
                if sock is not None:
                    try:
                        sock.close()
                    except OSError:
                        pass
        summary["elapsed_s"] = round(time.monotonic() - start, 3)
        raise TransportError(
            f"MiniToo job failed at stage '{summary['stage']}' (code {summary['code']}: "
            f"{summary['error']}) after {summary['processes']} connection(s)",
            summary,
        )


class WindowsRfcommTransport(RfcommTransport):
    """Winsock RFCOMM socket transport (Windows, experimental).

    CPython 3.9+ on Windows has socket.AF_BLUETOOTH + BTPROTO_RFCOMM; the
    address is "AA:BB:CC:DD:EE:FF" and the channel is given, so no SDP lookup
    happens. Everything else -- open attempts and their timeout, the pause
    after opening, the liveness probe, the announce/ack handshake, retries on
    fresh connections with backoff -- is RfcommTransport's, i.e. the same
    numbers the MiniToo needed on macOS (DEFAULTS). The device must be paired
    in Windows first. Never run on real Windows hardware.
    """

    unavailable = ("Bluetooth RFCOMM sockets are not available in this Python (no socket.AF_BLUETOOTH / "
                   "BTPROTO_RFCOMM). Use CPython 3.9 or newer for Windows from python.org.")


def make_transport(transport: str = "macos", mac: Optional[str] = None, channel: int = 1, **options):
    """Factory. transport is 'macos' (native Swift helper), 'rfcomm' (Linux)
    or 'windows' (Winsock socket, experimental)."""
    if not mac:
        raise TransportError(f"{transport} transport needs a MAC address (run: configure --mac ...)")
    if transport in ("macos", "iobt", "iobluetooth", "swift"):
        return MacSwiftTransport(mac, channel=channel, **options)
    if transport == "rfcomm":
        return RfcommTransport(mac, channel=channel, **options)
    if transport == "windows":
        return WindowsRfcommTransport(mac, channel=channel, **options)
    raise TransportError(f"unknown transport: {transport}")
