// Native macOS RFCOMM sender for the Divoom Ditoo.
//
// Classic Bluetooth SPP is the correct transport for image/display commands
// on this device. This binary finds the RFCOMM channel via an SDP lookup of
// the standard Serial Port Profile UUID (00001101-0000-1000-8000-00805F9B34FB)
// rather than a hardcoded channel number, opens it, and writes a payload
// (optionally listening for incoming notifications/button events afterward).
//
// Wire format: [0x01, len_lo, len_hi, cmd, ...args, checksum_lo, checksum_hi, 0x02]
// -- matches ditoo_clawdmeter/protocol.py.
//
// Usage:
//   ditoo_send <ADDR> <HEXBYTES|-> [LISTEN_SECONDS] [MAX_ATTEMPTS]
//     ADDR           e.g. 11-75-58-f3-0b-65
//     HEXBYTES       payload to write as hex ("-" or "" = send nothing)
//     LISTEN_SECONDS optional: stay open and print incoming RX (for buttons)
//     MAX_ATTEMPTS   optional: connection attempts (default 6)

import Foundation
import IOBluetooth

func log(_ s: String) {
    FileHandle.standardError.write((s + "\n").data(using: .utf8)!)
}

final class Sender: NSObject, IOBluetoothRFCOMMChannelDelegate {
    var opened = false
    let payload: [UInt8]
    let listenSeconds: Double
    var openTime: Date = Date()

    init(payload: [UInt8], listen: Double) {
        self.payload = payload
        self.listenSeconds = listen
    }

    func rfcommChannelOpenComplete(_ ch: IOBluetoothRFCOMMChannel!, status error: IOReturn) {
        if error != kIOReturnSuccess {
            log("open-failed status \(error)")
            exit(2)
        }
        opened = true
        openTime = Date()
        log("channel open OK")
        if !payload.isEmpty {
            var bytes = payload
            let n = bytes.count
            let w = bytes.withUnsafeMutableBytes { ptr -> IOReturn in
                ch.writeSync(ptr.baseAddress, length: UInt16(n))
            }
            print("WROTE \(payload.count) status \(w)")
            fflush(stdout)
        }
        let delay = listenSeconds > 0 ? listenSeconds : 0.5
        if listenSeconds > 0 {
            print("LISTENING \(listenSeconds)s")
            fflush(stdout)
        }
        DispatchQueue.main.asyncAfter(deadline: .now() + delay) { exit(0) }
    }

    func rfcommChannelData(_ ch: IOBluetoothRFCOMMChannel!, data dataPointer: UnsafeMutableRawPointer!, length: Int) {
        let d = Data(bytes: dataPointer, count: length)
        let t = Date().timeIntervalSince(openTime)
        print(String(format: "[t=%5.1fs] RX ", t) + d.map { String(format: "%02x", $0) }.joined(separator: " "))
        fflush(stdout)
    }

    func rfcommChannelClosed(_ ch: IOBluetoothRFCOMMChannel!) {
        log("channel-closed")
    }
}

// Resolve the RFCOMM channel ID for the standard SPP UUID on this device via
// SDP, rather than assuming a hardcoded channel number.
func resolveSPPChannel(_ device: IOBluetoothDevice) -> BluetoothRFCOMMChannelID? {
    let sppUUID = IOBluetoothSDPUUID.uuid16(0x1101)  // standard Serial Port Profile UUID
    if let record = device.getServiceRecord(for: sppUUID) {
        var channelID: BluetoothRFCOMMChannelID = 0
        if record.getRFCOMMChannelID(&channelID) == kIOReturnSuccess {
            log("found SPP record by UUID, channel \(channelID)")
            return channelID
        }
    }
    // Fall back to scanning all cached records for one whose name matches
    // "Serial Port" (observed name for this UUID on the Ditoo).
    for record in (device.services as? [IOBluetoothSDPServiceRecord]) ?? [] {
        var channelID: BluetoothRFCOMMChannelID = 0
        guard record.getRFCOMMChannelID(&channelID) == kIOReturnSuccess else { continue }
        let name = record.getServiceName() ?? ""
        log("candidate record '\(name)' channel \(channelID)")
        if name.localizedCaseInsensitiveContains("serial") {
            return channelID
        }
    }
    return nil
}

let args = CommandLine.arguments
guard args.count >= 3 else {
    log("usage: ditoo_send ADDR HEX [LISTEN] [MAX_ATTEMPTS]")
    exit(64)
}
let addr = args[1]
let hex = args[2]
let listen = args.count >= 4 ? (Double(args[3]) ?? 0) : 0
let maxAttempts = args.count >= 5 ? (Int(args[4]) ?? 6) : 6

var payload = [UInt8]()
if hex != "-" && !hex.isEmpty {
    var idx = hex.startIndex
    while idx < hex.endIndex, let end = hex.index(idx, offsetBy: 2, limitedBy: hex.endIndex) {
        if let b = UInt8(hex[idx..<end], radix: 16) { payload.append(b) }
        idx = end
    }
}

guard let device = IOBluetoothDevice(addressString: addr) else {
    log("no device")
    exit(3)
}

log("performing fresh SDP query...")
let sdpStatus = device.performSDPQuery(nil)
log("SDP query kicked off, status \(sdpStatus)")
// give the async SDP query time to populate services (poll briefly)
var waited = 0.0
while device.services == nil && waited < 5.0 {
    RunLoop.main.run(until: Date().addingTimeInterval(0.2))
    waited += 0.2
}

guard let channelID = resolveSPPChannel(device) else {
    log("could not resolve SPP RFCOMM channel via SDP; falling back to channel 2")
    // fallback matches our earlier empirical finding
    let sender = Sender(payload: payload, listen: listen)
    var chan: IOBluetoothRFCOMMChannel?
    var lastRes: IOReturn = 0
    for attempt in 1...maxAttempts {
        log("fallback attempt \(attempt)/\(maxAttempts) on channel 2")
        lastRes = device.openRFCOMMChannelAsync(&chan, withChannelID: 2, delegate: sender)
        if lastRes == kIOReturnSuccess {
            RunLoop.main.run()
        }
        Thread.sleep(forTimeInterval: 1.0)
    }
    log("all fallback attempts failed, last res \(lastRes)")
    exit(5)
}

log("resolved SPP channel = \(channelID)")
let sender = Sender(payload: payload, listen: listen)
var chan: IOBluetoothRFCOMMChannel?
for attempt in 1...maxAttempts {
    log("connect attempt \(attempt)/\(maxAttempts) on channel \(channelID)")
    let res = device.openRFCOMMChannelAsync(&chan, withChannelID: channelID, delegate: sender)
    if res == kIOReturnSuccess {
        RunLoop.main.run()
        // RunLoop.run() only returns if exit() wasn't called (shouldn't happen
        // given the delegate calls exit() on success/failure), but guard anyway.
        break
    }
    log("  openRFCOMMChannelAsync res \(res)")
    Thread.sleep(forTimeInterval: 1.0)
}
log("exhausted \(maxAttempts) attempts")
exit(5)
