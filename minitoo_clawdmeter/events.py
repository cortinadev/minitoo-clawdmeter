"""What the MiniToo sends on its own: labels for a passive capture (`listen`).

With the app channel open, the MiniToo pushes frames nobody asked for. This
module names the ones we know so that anything new (a button press, a mode
change...) stands out in a capture. It sends nothing itself: `listen()` runs
an empty transport job (open, the read-only 0x09 liveness probe, listen,
close) and reconnects if the device drops the link.

Device -> host frames are ``01 <len_le16> 04 <cmd> <status> <data> <csum_le16>
02`` (status 0x55 = OK). Known ones; "verified" = seen by this project on a
MiniToo, firmware 2.4.0; "notes" = third-party reverse-engineering notes
(bugzmanov/divoom-minitoo FINDINGS.md, credited in the README), not
re-verified here:

    04 f7 55 <8 bytes>     keepalive, every ~2 s (verified); the 8 bytes stayed
                           the same across sessions on the device tested and
                           look device-specific (the notes show another device
                           sharing only the first 4), so any change is flagged
    04 09 55 <level>       volume 0-15, the answer to our probe (verified)
    04 8b 55 00 ..         "send the data" after an animation announce (verified)
    04 bd 55 13 ..         animation shown, after an upload (verified); 0xBD
                           carries extended sub-commands (notes)
    04 bd 55 28 ..         device asks for a file by id (notes)
    04 01 55 {json}        JSON message; Tomato/FocusAction is periodic (notes)
    04 0b 55 <s>           play status, 0 = paused (notes)
    04 13 55 <m>           working mode / audio source, 0 = Bluetooth (notes)
    04 32 55 <v>           brightness applied (notes)
    04 71 55 <t> <on> ..   tool view state: 0 stopwatch, 1 scoreboard, 2 noise,
                           3 countdown (notes)
    04 a2 55 ..            sleep-scene broadcast: the device is stuck in its
                           sleep monitor and only a power cycle recovers (notes)

Pure stdlib, no Pillow.
"""

from __future__ import annotations

import contextlib
import datetime
import json
import os
import time
from typing import IO, Callable, Dict, Iterator, List, Optional

from . import protocol

# Environment variable that switches the native helper to capture mode (see
# minitoo_send.swift): frames are printed from the moment the channel
# opens, unframed bytes are reported too, and a listen ends early (code 5)
# when the device closes the channel. Other transports ignore it.
CAPTURE_ENV = "MINITOO_SEND_CAPTURE"

# Categories of a capture entry.
KEEPALIVE = "keepalive"   # 04 f7 55, periodic
BROADCAST = "broadcast"   # another known periodic message
KNOWN = "known"           # a frame we can name
UNKNOWN = "unknown"       # a well-formed frame we cannot name
UNFRAMED = "unframed"     # bytes outside any valid frame
LINK = "link"             # connection events (open, drop, end)

# JSON messages the device repeats on its own (notes): shown only on change.
PERIODIC_JSON = frozenset({"Tomato/FocusAction"})

TOOL_TYPES = {0: "stopwatch", 1: "scoreboard", 2: "noise", 3: "countdown"}

BD_SHOWN = 0x13         # 04 bd 55 13 ..: animation shown (after an upload)
BD_FILE_REQUEST = 0x28  # 04 bd 55 28 ..: device asks for a file by id (notes)

# Keepalives came every 1.96 s on average at idle (max 2.06 s, 30 s capture,
# fw 2.4.0): a longer silence within one connection is flagged.
KEEPALIVE_GAP_S = 3.5

# Reconnection policy of listen().
MIN_SEGMENT_S = 3.0     # do not reconnect for less listening time than this
RECONNECT_PAUSE_S = 2.0
RECONNECT_PAUSE_MAX_S = 30.0


# ---------------------------------------------------------------------------
# one frame -> what it is (stateless)
# ---------------------------------------------------------------------------
def _hex(data: bytes) -> str:
    return data.hex(" ")


def checksum_ok(frame: bytes) -> bool:
    """Whether the trailing checksum of a framed message matches its bytes."""
    if len(frame) < 7:
        return False
    return int.from_bytes(frame[-3:-1], "little") == sum(frame[1:-3]) & 0xFFFF


def _is_frame(raw: bytes) -> bool:
    """Exactly one well-formed ``01 <len> ... 02`` frame."""
    if len(raw) < 7 or raw[0] != 0x01 or raw[-1] != 0x02:
        return False
    return int.from_bytes(raw[1:3], "little") + 4 == len(raw)


def _json_label(data: bytes):
    """(label, command or None, periodic) for the body of a 04 01 55 frame."""
    try:
        obj = json.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return None, None, False
    if not isinstance(obj, dict):
        return "JSON %s" % json.dumps(obj)[:160], None, False
    command = obj.get("Command")
    rest = {k: v for k, v in obj.items() if k != "Command"}
    text = json.dumps(rest, separators=(",", ":"), sort_keys=True)
    if len(text) > 160:
        text = text[:157] + "..."
    return "JSON %s %s" % (command or "(no Command)", text), command, command in PERIODIC_JSON


def describe(raw: bytes) -> dict:
    """Name one chunk of received bytes (normally one frame).

    Returns {"cmd", "status", "data", "category", "label", "key", "alert"}:
    ``cmd``/``status`` are None when they do not apply, ``key`` groups
    periodic messages for change detection (None for the rest), ``alert``
    marks something worth noticing whatever else happens.
    """
    out = {"cmd": None, "status": None, "data": bytes(raw), "category": UNFRAMED,
           "label": "", "key": None, "alert": False}
    if not _is_frame(raw):
        out["label"] = "%d byte(s) outside any valid frame" % len(raw)
        return out
    bad_sum = "" if checksum_ok(raw) else " (BAD CHECKSUM)"
    parsed = protocol.parse_response(raw)
    if parsed is None:
        # Well formed, but not a 04 response (e.g. our own command echoed back).
        out.update(cmd=raw[3], data=bytes(raw[4:-3]), category=UNKNOWN,
                   label="frame with opcode 0x%02x, not a 04 response%s" % (raw[3], bad_sum))
        return out
    cmd, status, data = parsed
    out.update(cmd=cmd, status=status, data=data, category=KNOWN)
    first = data[0] if data else None

    if cmd == protocol.RESP_KEEPALIVE:
        out.update(category=KEEPALIVE, key="keepalive", label="keepalive %s" % _hex(data))
    elif cmd == protocol.CMD_GET_VOLUME and first is not None:
        out["label"] = "volume %d" % first
    elif cmd == 0x01:
        label, command, periodic = _json_label(data)
        if label is None:
            out.update(category=UNKNOWN, label="0x01 message that is not JSON: %s" % _hex(data))
        else:
            out["label"] = label
            if periodic:
                out.update(category=BROADCAST, key="json:%s" % command)
    elif cmd == 0x0B and first is not None:
        out["label"] = "play status %d%s" % (first, " (paused)" if first == 0 else "")
    elif cmd == 0x13 and first is not None:
        out["label"] = "working mode %d%s" % (first, " (Bluetooth)" if first == 0 else "")
    elif cmd == protocol.CMD_BRIGHTNESS and first is not None:
        out["label"] = "brightness %d applied" % first
    elif cmd == 0x71 and first is not None:
        tool = TOOL_TYPES.get(first, "type %d" % first)
        out["label"] = "tool view %s, data %s" % (tool, _hex(data[1:]))
    elif cmd == protocol.CMD_ANIMATION:
        out["label"] = ("animation upload: device asks for the data" if first == 0
                        else "animation upload reply %s" % _hex(data))
    elif cmd == 0xA2:
        out.update(alert=True, label="SLEEP-SCENE broadcast: the device is in its sleep monitor "
                                     "(only a power cycle recovers) %s" % _hex(data))
    elif cmd == protocol.RESP_SHOWN and first == BD_SHOWN:
        out["label"] = "animation shown (0xBD sub 0x13) %s" % _hex(data[1:])
    elif cmd == protocol.RESP_SHOWN and first == BD_FILE_REQUEST:
        out["label"] = "device asks for a file (0xBD sub 0x28) %s" % _hex(data[1:])
    elif cmd == protocol.RESP_SHOWN and first is not None:
        out.update(category=UNKNOWN, label="extended reply 0xBD sub 0x%02x: %s" % (first, _hex(data[1:])))
    else:
        out.update(category=UNKNOWN, label="response 0x%02x: %s" % (cmd, _hex(data) or "(no data)"))

    if status != protocol.RESP_OK:
        out["label"] += " [status 0x%02x, not 0x55]" % status
        out["alert"] = True
    if bad_sum:
        out["label"] += bad_sum
        out["alert"] = True
    return out


# ---------------------------------------------------------------------------
# MAC redaction (captures get shared; the MAC never goes into one)
# ---------------------------------------------------------------------------
MASKED_MAC = "XX-XX-XX-XX-XX-XX"


def make_redactor(mac: Optional[str]) -> Callable[[str], str]:
    """str -> str that hides ``mac`` as text or as bytes (either order) in hex."""
    if not mac:
        return lambda text: text
    digits = mac.strip().replace(":", "").replace("-", "").lower()
    try:
        octets = bytes.fromhex(digits)
    except ValueError:
        return lambda text: text
    if len(octets) != 6:
        return lambda text: text
    needles = []
    for seq in (octets, octets[::-1]):
        needles += [(seq.hex(" "), " ".join(["xx"] * 6)), (seq.hex(), "xx" * 6)]
    for sep in (":", "-"):
        text_mac = sep.join("%02x" % b for b in octets)
        needles += [(text_mac, MASKED_MAC), (text_mac.upper(), MASKED_MAC)]

    def redact(text: str) -> str:
        for needle, mask in needles:
            text = text.replace(needle, mask).replace(needle.upper(), mask)
        return text

    return redact


# ---------------------------------------------------------------------------
# a capture: entries with time, notability and output
# ---------------------------------------------------------------------------
def format_entry(entry: dict) -> str:
    """One human-readable line; ``*`` marks what deserves a look."""
    clock = datetime.datetime.fromtimestamp(entry["t"]).strftime("%H:%M:%S.%f")[:-3]
    op = "--" if entry.get("cmd") is None else "%02x" % entry["cmd"]
    line = "%s %+9.3fs %s %-9s %s  %s" % (clock, entry["elapsed"], "*" if entry["notable"] else " ",
                                          entry["category"], op, entry["label"])
    if entry.get("hex"):
        line += "  | " + entry["hex"]
    return line


class Capture:
    """Collects what the device sends, labels it, prints and saves it.

    ``echo`` gets the console lines (repeated periodic messages are left out
    unless ``show_all``); ``out`` (optional) gets every entry, as text lines
    or, with ``fmt="jsonl"``, as JSON objects. The configured MAC is redacted
    from everything written.
    """

    def __init__(self, *, echo: Optional[Callable[[str], None]] = print, out: Optional[IO[str]] = None,
                 fmt: str = "text", show_all: bool = False, mac: Optional[str] = None,
                 seconds: Optional[float] = None, wall: Callable[[], float] = time.time,
                 mono: Callable[[], float] = time.monotonic):
        self.echo, self.out, self.fmt, self.show_all = echo, out, fmt, show_all
        self.redact = make_redactor(mac)
        self.wall, self.mono = wall, mono
        self.started_wall, self.started_mono = wall(), mono()
        self.seconds = seconds
        self.entries: List[dict] = []
        self.segments = 0
        self.segment_frames = 0
        # Per connection, the first 0x09 is taken as our probe's answer (the
        # capture-mode helper prints it; other transports swallow it, so there
        # a first unsolicited volume report would be mislabelled).
        self._probe_answered = False
        self._keepalive_at: Optional[float] = None   # per connection: last keepalive (mono)
        self._volume: Optional[int] = None
        self._last: Dict[str, bytes] = {}   # periodic key -> last payload
        self._header()

    # -- output ----------------------------------------------------------
    def _write(self, entry: dict) -> None:
        if self.out is None:
            return
        if self.fmt == "jsonl":
            record = dict(entry)
            record["time"] = datetime.datetime.fromtimestamp(entry["t"]).isoformat(timespec="milliseconds")
            self.out.write(json.dumps(record, sort_keys=True) + "\n")
        else:
            self.out.write(format_entry(entry) + "\n")
        self.out.flush()

    def _header(self) -> None:
        if self.out is None:
            return
        meta = {
            "type": "meta", "tool": "minitoo-clawdmeter listen", "device": MASKED_MAC,
            "started": datetime.datetime.fromtimestamp(self.started_wall).isoformat(timespec="seconds"),
            "seconds": self.seconds,
            "sent": "only the read-only volume query 0x09, once per connection (liveness probe)",
        }
        if self.fmt == "jsonl":
            self.out.write(json.dumps(meta, sort_keys=True) + "\n")
        else:
            for key in ("tool", "started", "seconds", "device", "sent"):
                self.out.write("# %s: %s\n" % (key, meta[key]))
            self.out.write("# columns: time, seconds since start, * = worth a look, category, "
                           "opcode, meaning | raw bytes\n")
        self.out.flush()

    def _add(self, entry: dict, hidden: bool = False) -> dict:
        entry["label"] = self.redact(entry["label"])
        if entry.get("hex"):
            entry["hex"] = self.redact(entry["hex"])
        self.entries.append(entry)
        self._write(entry)
        if self.echo is not None and not hidden:
            self.echo(format_entry(entry))
        return entry

    def _base(self) -> dict:
        now = self.wall()
        return {"t": now, "elapsed": round(self.mono() - self.started_mono, 3), "segment": self.segments}

    # -- events --------------------------------------------------------------
    def frame(self, raw: bytes) -> dict:
        """on_rx callback: one chunk of received bytes (normally one frame)."""
        info = describe(raw)
        cmd, data, category = info["cmd"], info["data"], info["category"]
        label, notable, hidden = info["label"], info["alert"] or category in (UNKNOWN, UNFRAMED), False

        key = info["key"]
        if key is not None:
            previous = self._last.get(key)
            if previous is None:
                label += " (first)"
            elif previous != data:
                label += " CHANGED (was %s)" % _hex(previous)
                notable = True
            else:
                hidden = not self.show_all
            self._last[key] = data
        if category == KEEPALIVE:
            now = self.mono()
            if self._keepalive_at is not None and now - self._keepalive_at > KEEPALIVE_GAP_S:
                label += " after a %.1fs silence" % (now - self._keepalive_at)
                notable, hidden = True, False
            self._keepalive_at = now
        elif cmd == protocol.CMD_GET_VOLUME and category == KNOWN and data:
            level = data[0]
            if not self._probe_answered:
                self._probe_answered = True
                label += " (answer to our probe)"
            else:
                label += " UNSOLICITED"
                notable = True
            if self._volume is not None and level != self._volume:
                label += " CHANGED (was %d)" % self._volume
                notable = True
            self._volume = level

        self.segment_frames += 1
        entry = self._base()
        entry.update(kind="frame", category=category, cmd=cmd, status=info["status"], label=label,
                     notable=notable, hidden=hidden, hex=_hex(raw))
        return self._add(entry, hidden=hidden)

    def link(self, event: str, detail: str, notable: bool = True) -> dict:
        entry = self._base()
        entry.update(kind="link", event=event, category=LINK, cmd=None, status=None,
                     label="%s: %s" % (event, detail), notable=notable, hex="")
        return self._add(entry)

    def begin_segment(self, remaining: float) -> dict:
        """A new connection is about to be opened."""
        self.segments += 1
        self.segment_frames = 0
        self._probe_answered = False
        self._keepalive_at = None
        return self.link("connect", "opening the channel (connection %d, %.0fs left)"
                         % (self.segments, max(0.0, remaining)), notable=self.segments > 1)

    # -- summary -------------------------------------------------------------
    def summary(self) -> dict:
        frames = [e for e in self.entries if e["kind"] == "frame"]
        by_category: Dict[str, int] = {}
        by_opcode: Dict[str, int] = {}
        for e in frames:
            by_category[e["category"]] = by_category.get(e["category"], 0) + 1
            op = "--" if e["cmd"] is None else "%02x" % e["cmd"]
            by_opcode[op] = by_opcode.get(op, 0) + 1
        # Keepalive spacing, within a connection only (a reconnect is a gap).
        gaps = []
        previous = {}
        for e in frames:
            if e["category"] == KEEPALIVE:
                seg = e["segment"]
                if seg in previous:
                    gaps.append(e["elapsed"] - previous[seg])
                previous[seg] = e["elapsed"]
        interval = None
        if gaps:
            interval = {"n": len(gaps), "mean": round(sum(gaps) / len(gaps), 3),
                        "min": round(min(gaps), 3), "max": round(max(gaps), 3)}
        return {
            "type": "summary",
            "elapsed_s": round(self.mono() - self.started_mono, 3),
            "connections": self.segments,
            "frames": len(frames),
            "by_category": by_category,
            "by_opcode": by_opcode,
            "keepalive_interval_s": interval,
            "notable": sum(1 for e in self.entries if e["notable"] and e["kind"] == "frame"),
            "link_problems": sum(1 for e in self.entries if e["kind"] == "link" and e["notable"]),
        }

    def finish(self) -> dict:
        """Summary, also appended to the output file."""
        summary = self.summary()
        if self.out is not None:
            if self.fmt == "jsonl":
                self.out.write(json.dumps(summary, sort_keys=True) + "\n")
            else:
                for line in format_summary(summary):
                    self.out.write("# " + line + "\n")
            self.out.flush()
        return summary


def format_summary(summary: dict) -> List[str]:
    lines = ["%d frame(s) in %.1fs over %d connection(s); %d worth a look, %d link problem(s)." % (
        summary["frames"], summary["elapsed_s"], summary["connections"], summary["notable"],
        summary["link_problems"])]
    if summary["by_category"]:
        lines.append("by category: " + ", ".join(
            "%s %d" % kv for kv in sorted(summary["by_category"].items())))
        lines.append("by opcode: " + ", ".join(
            ("0x%s %d" % (op, n)) if op != "--" else "unframed %d" % n
            for op, n in sorted(summary["by_opcode"].items())))
    interval = summary.get("keepalive_interval_s")
    if interval:
        lines.append("keepalive every %.2fs on average (min %.2fs, max %.2fs, %d gaps)" % (
            interval["mean"], interval["min"], interval["max"], interval["n"]))
    return lines


# ---------------------------------------------------------------------------
# the listening loop
# ---------------------------------------------------------------------------
@contextlib.contextmanager
def capture_env() -> Iterator[None]:
    """Run the native helper in capture mode (see CAPTURE_ENV) inside the block."""
    saved = os.environ.get(CAPTURE_ENV)
    os.environ[CAPTURE_ENV] = "1"
    try:
        yield
    finally:
        if saved is None:
            os.environ.pop(CAPTURE_ENV, None)
        else:
            os.environ[CAPTURE_ENV] = saved


def listen(transport, capture: Capture, seconds: float, *, sleep: Callable[[float], None] = time.sleep,
           mono: Callable[[], float] = time.monotonic, min_segment: float = MIN_SEGMENT_S,
           pause: float = RECONNECT_PAUSE_S) -> None:
    """Listen for about ``seconds``, reconnecting when the link drops.

    The transport sends only its liveness probe (the read-only 0x09 volume
    query) once per connection. It should be built with ``process_retries=1``
    so that every drop or failed open comes back here and is recorded.
    """
    from .transport import TransportError

    end = mono() + seconds
    failures = 0
    while True:
        remaining = end - mono()
        if capture.segments and remaining < min_segment:
            capture.link("end", "not enough time left to reconnect", notable=False)
            return
        capture.begin_segment(remaining)
        try:
            transport.run_job([], listen=max(1.0, remaining), on_rx=capture.frame, show_keepalives=True)
        except TransportError as exc:
            result = getattr(exc, "result", None) or {}
            stage, code, error = result.get("stage"), result.get("code"), result.get("error")
            event = "lost" if stage == "listen" else "failed"
            what = ("the device closed the channel" if error == "closed-during-listen"
                    else "stage %s, code %s, %s" % (stage, code, error))
            capture.link(event, what)
            failures = 1 if capture.segment_frames else failures + 1
            wait = min(RECONNECT_PAUSE_MAX_S, pause * 2 ** (failures - 1))
            if end - mono() - wait < min_segment:
                capture.link("end", "not enough time left to reconnect", notable=False)
                return
            sleep(wait)
            continue
        capture.link("end", "listened for the requested time; channel closed by us", notable=False)
        return
