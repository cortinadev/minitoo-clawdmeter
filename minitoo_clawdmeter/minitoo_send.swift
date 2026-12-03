// minitoo_send -- native macOS RFCOMM helper for the Divoom MiniToo.
//
// Opens the MiniToo's app-protocol RFCOMM channel directly (default 1) and
// plays a "job": a file of pre-built protocol packets, each stored as
// <len_le16><packet bytes> (see encode_job() in minitoo_clawdmeter/protocol.py).
// Works while the MiniToo is connected as an audio device.
//
// Device quirks this helper encodes (verified on fw 2.4.0):
// - No SDP query before opening: with the MiniToo it makes the open hang
//   forever. The channel number is given (default 1).
// - The first open attempt often never completes (openRFCOMMChannelAsync
//   returns success but rfcommChannelOpenComplete never fires). Every attempt
//   has a short timeout; the stalled channel is closed before retrying, and
//   the next attempt usually opens at once.
// - Writing the very moment the channel opens can leave it "dead": open, but
//   the device never answers again, for seconds to ~2 minutes and across new
//   connections. Measured: 2/10 dead with no pause, 0/42 with a 0.2-0.4 s
//   pause, so the helper waits --settle (0.3 s) before the first write.
// - As a safety net every opened channel is probed with the read-only volume
//   query (01 03 00 09 0c 00 02). A dead link never recovered inside the same
//   process, so the helper then exits with code 9 at once and the caller
//   retries later in a new process.
// - After an animation announce (cmd 0x8B, body 00 ...) the device replies
//   04 8B 55 00 when it is ready; chunks are only written after that reply.
// - After the last chunk the device replies 04 BD 55 once the animation is
//   shown. A missing reply is reported (final_ack=0) but is not an error if
//   every write succeeded.
// - The device sends a keepalive (04 F7 55 ...) every few seconds: counted,
//   and only printed with --keepalives 1.
// - Opcodes 0x40, 0xA3, 0xA4, 0xAD, 0xAE hang the device until it is power
//   cycled; a job containing any of them is refused.
//
// Usage:
//   minitoo_send ADDR JOB [options]
//     ADDR                  e.g. AA-BB-CC-DD-EE-FF
//     JOB                   job file path, "-" = read job from stdin,
//                           "none" = no packets (open/listen only)
//     --channel N           RFCOMM channel (default 1)
//     --attempts N          open attempts (default 5)
//     --open-timeout S      per-attempt open timeout (default 2; 1 s or less
//                           made dead links much more frequent in testing)
//     --retry-pause S       pause after closing a failed attempt (default 0.5)
//     --probe S             liveness probe timeout after open, 0 = no probe
//                           (default 1)
//     --settle S            pause between open and the first write (default 0.3)
//     --gap S               pause between packets (default 0.01)
//     --ack-timeout S       wait for the announce reply (default 3)
//     --final-timeout S     wait for the "shown" reply (default 3)
//     --expect HEX          wait for a response to opcode HEX (e.g. 09)
//     --response-timeout S  how long to wait for it (default 3)
//     --listen S            keep the channel open S seconds printing RX frames
//     --keepalives 1        also print keepalive frames as RX lines
//     --capture 1           capture mode (also env MINITOO_SEND_CAPTURE=1), for
//                           `minitoo-clawdmeter listen`: print RX lines from the
//                           moment the channel opens (the probe answer too),
//                           print bytes that do not form a frame as RX lines
//                           as well, and end --listen early with code 5
//                           (closed-during-listen) if the device closes the
//                           channel. Sends nothing extra.
//     --linger S            pause before closing (default 0.3)
//     --close-wait S        max wait for the close to be confirmed (default 2)
//     --close-linger S      pause after the close before exiting (default 0.15)
//     --timeout S           global timeout, the process never outlives it
//                           (default 45; --listen time is added on top)
//
// Output on stdout: "RX <hex>" for every received non-keepalive frame, then
// exactly one final line of space-separated key=value fields, e.g.
//   RESULT ok=1 code=0 stage=done attempts=2 open_ms=1210 mtu=666 sent=34 ...
// Diagnostics go to stderr.
//
// Exit codes: 0 ok, 2 open failed, 3 bad address, 4 announce not accepted,
// 5 write failed / channel closed, 6 no response to --expect, 7 global
// timeout, 8 forbidden opcode in job, 9 channel opened but dead (retry in a
// new process), 64 usage error, 65 bad job file.

import Foundation
import IOBluetooth

// MARK: - output

let t0 = Date()

func msSince(_ from: Date) -> Int {
    return Int((Date().timeIntervalSince(from) * 1000).rounded())
}

// Unbuffered writes: safe to follow with _exit() from any thread.
func emit(_ s: String) {
    FileHandle.standardOutput.write((s + "\n").data(using: .utf8)!)
}

func log(_ s: String) {
    let line = String(format: "[%6.2fs] ", Date().timeIntervalSince(t0)) + s + "\n"
    FileHandle.standardError.write(line.data(using: .utf8)!)
}

func hex(_ bytes: [UInt8]) -> String {
    return bytes.map { String(format: "%02x", $0) }.joined()
}

func status(_ r: IOReturn) -> String {
    return String(format: "0x%08x", UInt32(bitPattern: r))
}

// MARK: - result bookkeeping (shared with the timeout thread)

let stateLock = NSLock()
var resultFields: [(String, String)] = []
var currentStage = "init"
var finished = false

func setField(_ key: String, _ value: String) {
    stateLock.lock()
    if let i = resultFields.firstIndex(where: { $0.0 == key }) {
        resultFields[i].1 = value
    } else {
        resultFields.append((key, value))
    }
    stateLock.unlock()
}

func setStage(_ stage: String) {
    stateLock.lock()
    currentStage = stage
    stateLock.unlock()
}

func finish(_ code: Int32, _ error: String? = nil) -> Never {
    stateLock.lock()
    if finished {
        // Another thread is already printing the result and exiting.
        stateLock.unlock()
        while true { sleep(60) }
    }
    finished = true
    var line = "RESULT ok=\(code == 0 ? 1 : 0) code=\(code) stage=\(currentStage)"
    for (k, v) in resultFields { line += " \(k)=\(v)" }
    line += " total_ms=\(msSince(t0))"
    if let e = error { line += " error=" + e.replacingOccurrences(of: " ", with: "_") }
    emit(line)
    stateLock.unlock()
    _exit(code)
}

// MARK: - arguments

func usage() -> Never {
    log("usage: minitoo_send ADDR JOB|-|none [--channel N] [--attempts N] [--open-timeout S] "
        + "[--gap S] [--ack-timeout S] [--final-timeout S] [--expect HEX] [--response-timeout S] "
        + "[--listen S] [--keepalives 1] [--capture 1] [--linger S] [--timeout S]")
    setStage("args")
    finish(64, "usage")
}

var positional: [String] = []
var opts: [String: String] = [:]
do {
    var it = CommandLine.arguments.dropFirst().makeIterator()
    while let a = it.next() {
        if a.hasPrefix("--") {
            guard let v = it.next() else { usage() }
            opts[String(a.dropFirst(2))] = v
        } else {
            positional.append(a)
        }
    }
}
guard positional.count == 2 else { usage() }

func optDouble(_ key: String, _ def: Double) -> Double {
    guard let raw = opts[key] else { return def }
    guard let v = Double(raw), v >= 0 else { usage() }
    return v
}

func optInt(_ key: String, _ def: Int) -> Int {
    guard let raw = opts[key] else { return def }
    guard let v = Int(raw), v > 0 else { usage() }
    return v
}

let address = positional[0]
let jobArg = positional[1]
let channelID = BluetoothRFCOMMChannelID(clamping: optInt("channel", 1))
let attempts = optInt("attempts", 5)
let openTimeout = optDouble("open-timeout", 2.0)
let retryPause = optDouble("retry-pause", 0.5)
let probeTimeout = optDouble("probe", 1.0)
let settle = optDouble("settle", 0.3)
let gap = optDouble("gap", 0.01)
let ackTimeout = optDouble("ack-timeout", 3.0)
let finalTimeout = optDouble("final-timeout", 3.0)
let responseTimeout = optDouble("response-timeout", 3.0)
let listenSeconds = optDouble("listen", 0)
let linger = optDouble("linger", 0.3)
let closeWait = optDouble("close-wait", 2.0)
let closeLinger = optDouble("close-linger", 0.15)
let printKeepalives = optDouble("keepalives", 0) > 0
let captureMode = optDouble("capture", 0) > 0
    || ProcessInfo.processInfo.environment["MINITOO_SEND_CAPTURE"] == "1"
let globalTimeout = optDouble("timeout", 45) + listenSeconds
var expectCmd: UInt8? = nil
if let e = opts["expect"] {
    guard let v = UInt8(e.hasPrefix("0x") ? String(e.dropFirst(2)) : e, radix: 16) else { usage() }
    expectCmd = v
}

// The process must never hang, whatever IOBluetooth does.
DispatchQueue.global().asyncAfter(deadline: .now() + globalTimeout) {
    log("global timeout (\(globalTimeout)s) reached")
    finish(7, "global-timeout")
}

// MARK: - job

let forbidden: Set<UInt8> = [0x40, 0xA3, 0xA4, 0xAD, 0xAE]
let CMD_GET_VOLUME: UInt8 = 0x09
let PROBE: [UInt8] = [0x01, 0x03, 0x00, CMD_GET_VOLUME, 0x0C, 0x00, 0x02]
let CMD_ANIMATION: UInt8 = 0x8B
let RESP_SHOWN: UInt8 = 0xBD
let RESP_KEEPALIVE: UInt8 = 0xF7

func loadJob() -> [[UInt8]] {
    setStage("job")
    if jobArg == "none" { return [] }
    let raw: Data
    if jobArg == "-" {
        raw = FileHandle.standardInput.readDataToEndOfFile()
    } else {
        guard let d = FileManager.default.contents(atPath: jobArg) else { finish(65, "cannot-read-job") }
        raw = d
    }
    let data = [UInt8](raw)
    var packets: [[UInt8]] = []
    var i = 0
    while i < data.count {
        guard i + 2 <= data.count else { finish(65, "truncated-record-header") }
        let n = Int(data[i]) | (Int(data[i + 1]) << 8)
        guard i + 2 + n <= data.count else { finish(65, "truncated-record") }
        let p = Array(data[(i + 2)..<(i + 2 + n)])
        // Validate framing: 01 len_le16 cmd ... csum_le16 02, len = count - 4.
        guard p.count >= 7, p[0] == 0x01, p[p.count - 1] == 0x02,
              Int(p[1]) | (Int(p[2]) << 8) == p.count - 4 else {
            finish(65, "malformed-packet-\(packets.count)")
        }
        if forbidden.contains(p[3]) {
            setStage("job")
            finish(8, String(format: "forbidden-opcode-0x%02x", p[3]))
        }
        packets.append(p)
        i += 2 + n
    }
    return packets
}

func isAnnounce(_ p: [UInt8]) -> Bool {
    return p.count > 4 && p[3] == CMD_ANIMATION && p[4] == 0x00
}

let packets = loadJob()
let totalBytes = packets.reduce(0) { $0 + $1.count }
setField("packets", "\(packets.count)")
setField("bytes", "\(totalBytes)")

// MARK: - channel delegate

final class Link: NSObject, IOBluetoothRFCOMMChannelDelegate {
    var openDone = false
    var openStatus: IOReturn = -1
    var closed = false
    var keepalives = 0
    var echo = false             // print frames as RX lines (off while probing, unless --capture)
    var frames: [[UInt8]] = []   // every non-keepalive frame received, in order
    private var buffer: [UInt8] = []
    private var dropped: [UInt8] = []   // capture mode: bytes the framer threw away

    /// Drop `n` bytes from the front of the buffer (kept for reporting in
    /// capture mode, so nothing the device sends goes unseen).
    private func discard(_ n: Int) {
        if captureMode { dropped += buffer[0..<n] }
        buffer.removeFirst(n)
    }

    /// Capture mode: print the discarded bytes collected so far as one RX line.
    private func flushDropped() {
        guard !dropped.isEmpty else { return }
        if echo { emit("RX " + hex(dropped)) }
        dropped.removeAll()
    }

    func rfcommChannelOpenComplete(_ ch: IOBluetoothRFCOMMChannel!, status error: IOReturn) {
        openStatus = error
        openDone = true
    }

    func rfcommChannelClosed(_ ch: IOBluetoothRFCOMMChannel!) {
        closed = true
    }

    func rfcommChannelData(_ ch: IOBluetoothRFCOMMChannel!, data ptr: UnsafeMutableRawPointer!, length: Int) {
        guard let ptr = ptr, length > 0 else { return }
        buffer += [UInt8](UnsafeRawBufferPointer(start: ptr, count: length))
        // Split on the length field: payloads may contain 0x02 bytes.
        while true {
            guard let start = buffer.firstIndex(of: 0x01) else {
                discard(buffer.count)
                flushDropped()
                return
            }
            if start > 0 { discard(start) }
            if buffer.count < 3 { flushDropped(); return }
            let len = Int(buffer[1]) | (Int(buffer[2]) << 8)
            let total = len + 4
            if len < 3 || total > 4096 { discard(1); continue }
            if buffer.count < total { flushDropped(); return }
            if buffer[total - 1] != 0x02 { discard(1); continue }
            flushDropped()
            let frame = Array(buffer[0..<total])
            buffer.removeFirst(total)
            if frame.count >= 9 && frame[3] == 0x04 && frame[4] == RESP_KEEPALIVE {
                keepalives += 1
                if echo && printKeepalives { emit("RX " + hex(frame)) }
                continue
            }
            frames.append(frame)
            if echo { emit("RX " + hex(frame)) }
        }
    }

    /// First response frame (04 <cmd> ...) at or after index `from`.
    func response(to cmd: UInt8, from: Int = 0) -> [UInt8]? {
        guard from < frames.count else { return nil }
        for f in frames[from...] where f.count >= 9 && f[3] == 0x04 && f[4] == cmd {
            return f
        }
        return nil
    }
}

// MARK: - run loop helpers

// A long timer keeps the main run loop "busy" so run(until:) sleeps instead
// of returning immediately when no Bluetooth source is attached yet.
let keepRunLoopAlive = Timer(timeInterval: 3600, repeats: true) { _ in }
RunLoop.main.add(keepRunLoopAlive, forMode: .default)

func pump(_ seconds: Double) {
    let end = Date().addingTimeInterval(seconds)
    while Date() < end {
        RunLoop.main.run(mode: .default, before: min(end, Date().addingTimeInterval(0.05)))
    }
}

func waitUntil(_ timeout: Double, _ condition: () -> Bool) -> Bool {
    let end = Date().addingTimeInterval(timeout)
    while !condition() {
        if Date() >= end { return false }
        RunLoop.main.run(mode: .default, before: min(end, Date().addingTimeInterval(0.01)))
    }
    return true
}

// MARK: - writing

func write(_ ch: IOBluetoothRFCOMMChannel, _ packet: [UInt8]) -> IOReturn {
    let mtu = max(Int(ch.getMTU()), 32)
    var offset = 0
    while offset < packet.count {
        let n = min(mtu, packet.count - offset)
        var piece = Array(packet[offset..<(offset + n)])
        let r = piece.withUnsafeMutableBytes { buf -> IOReturn in
            ch.writeSync(buf.baseAddress, length: UInt16(n))
        }
        if r != kIOReturnSuccess { return r }
        offset += n
    }
    return kIOReturnSuccess
}

// MARK: - open

setStage("device")
guard let device = IOBluetoothDevice(addressString: address) else {
    finish(3, "bad-address")
}

setStage("open")
var keep: [AnyObject] = []          // IOBluetooth does not retain delegates
var channel: IOBluetoothRFCOMMChannel? = nil
var link: Link? = nil
let openStart = Date()
for attempt in 1...attempts {
    setField("attempts", "\(attempt)")
    let candidate = Link()
    candidate.echo = captureMode   // capture mode prints the probe answer too
    keep.append(candidate)
    var ch: IOBluetoothRFCOMMChannel? = nil
    let r = device.openRFCOMMChannelAsync(&ch, withChannelID: channelID, delegate: candidate)
    if let c = ch { keep.append(c) }
    if r == kIOReturnSuccess {
        let completed = waitUntil(openTimeout) { candidate.openDone }
        if completed && candidate.openStatus == kIOReturnSuccess, let c = ch {
            if probeTimeout <= 0 {
                channel = c
                link = candidate
                log("attempt \(attempt): channel \(channelID) open (not probed)")
                break
            }
            if settle > 0 { pump(settle) }
            let mark = candidate.frames.count
            let w = write(c, PROBE)
            let alive = w == kIOReturnSuccess && waitUntil(probeTimeout) {
                candidate.response(to: CMD_GET_VOLUME, from: mark) != nil
            }
            if alive {
                channel = c
                link = candidate
                log("attempt \(attempt): channel \(channelID) open, probe answered")
                break
            }
            // Measured: once this happens every further open in this process
            // is dead too (even after a 3 s pause), while a new process
            // usually works. Give up now so the caller can start a fresh one.
            log("attempt \(attempt): channel opened but probe got no answer (write \(status(w)))")
            _ = c.close()
            pump(0.15)
            setField("open_ms", "\(msSince(openStart))")
            finish(9, "dead-channel")
        }
        log("attempt \(attempt): " + (completed
            ? "open failed, status \(status(candidate.openStatus))"
            : "no open-complete within \(openTimeout)s"))
    } else {
        log("attempt \(attempt): openRFCOMMChannelAsync returned \(status(r))")
    }
    if let c = ch { _ = c.close() }
    if attempt < attempts { pump(retryPause) }
}
guard let rf = channel, let rx = link else {
    setField("open_ms", "\(msSince(openStart))")
    finish(2, "open-failed")
}
setField("open_ms", "\(msSince(openStart))")
setField("mtu", "\(rf.getMTU())")
rx.echo = true   // from here on, received frames are printed as RX lines

// MARK: - send

setStage("send")
let sendStart = Date()
let jobMark = rx.frames.count
var animationMark: Int? = nil   // frame index when the last announce was written
var sent = 0
for (i, p) in packets.enumerated() {
    if rx.closed { setField("sent", "\(sent)"); finish(5, "channel-closed") }
    let mark = rx.frames.count
    let r = write(rf, p)
    if r != kIOReturnSuccess {
        setField("sent", "\(sent)")
        finish(5, "write-\(status(r))")
    }
    sent += 1
    if isAnnounce(p) {
        setStage("announce")
        animationMark = mark
        let annStart = Date()
        var reply: [UInt8]? = nil
        let ok = waitUntil(ackTimeout) {
            reply = rx.response(to: CMD_ANIMATION, from: mark)
            return reply != nil
        }
        setField("announce_ack", ok ? "1" : "0")
        setField("announce_ms", "\(msSince(annStart))")
        if !ok { setField("sent", "\(sent)"); finish(4, "no-announce-reply") }
        if let f = reply, f[6] != 0x00 {
            setField("sent", "\(sent)")
            finish(4, "announce-refused-\(hex(f))")
        }
        setStage("send")
    } else if i < packets.count - 1 && gap > 0 {
        pump(gap)
    }
}
setField("sent", "\(sent)")
setField("send_ms", "\(msSince(sendStart))")

if let mark = animationMark {
    setStage("final-ack")
    let ackStart = Date()
    let ok = waitUntil(finalTimeout) { rx.response(to: RESP_SHOWN, from: mark) != nil }
    setField("final_ack", ok ? "1" : "0")
    setField("final_ms", "\(msSince(ackStart))")
    if !ok { log("no 'shown' reply within \(finalTimeout)s (writes were fine)") }
}

if let cmd = expectCmd {
    setStage("response")
    var reply: [UInt8]? = nil
    let ok = waitUntil(responseTimeout) {
        reply = rx.response(to: cmd, from: jobMark)
        return reply != nil
    }
    if !ok { finish(6, String(format: "no-response-to-0x%02x", cmd)) }
    setField("response", hex(reply!))
}

if listenSeconds > 0 {
    setStage("listen")
    if captureMode {
        // Stop as soon as the device closes the channel, so the caller learns
        // when it happened (and can reconnect) instead of listening to nothing.
        let listenStart = Date()
        if waitUntil(listenSeconds, { rx.closed || !rf.isOpen() }) {
            setField("listen_ms", "\(msSince(listenStart))")
            setField("keepalives", "\(rx.keepalives)")
            log("channel closed by the device after \(msSince(listenStart)) ms of listening")
            finish(5, "closed-during-listen")
        }
    } else {
        pump(listenSeconds)
    }
} else if linger > 0 {
    pump(linger)
}

setStage("close")
let closeStart = Date()
let closeStatus = rf.close()
// Wait for the close to be confirmed before exiting (bounded).
let closedOK = waitUntil(closeWait) { rx.closed || !rf.isOpen() }
setField("close_ms", "\(msSince(closeStart))")
setField("closed", closedOK ? "1" : "0")
log("close returned \(status(closeStatus)), confirmed=\(closedOK) after \(msSince(closeStart))ms")
pump(closeLinger)
setField("keepalives", "\(rx.keepalives)")
setStage("done")
finish(0)
