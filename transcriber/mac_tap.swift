// mac_tap — capture macOS system audio via a Core Audio process tap (macOS 14.2+).
//
// Usage: mac_tap | reader
//
// Prints one line, "FORMAT <sample_rate> <channels>", then writes interleaved
// float32 PCM to stdout until SIGINT/SIGTERM, or until the reader goes away
// (a broken pipe ends it, so it never outlives meeting-transcriber).
// No BlackHole or Multi-Output Device needed; the tap follows whatever device
// is playing. First run triggers the "System Audio Recording" permission prompt
// for the terminal app.
//
// Adapted from nayot/meetingRecorder (which writes to a file instead).
// Built automatically by transcriber/system.py into ~/.cache/meeting-transcriber/.

import AudioToolbox
import CoreAudio
import Foundation

func fail(_ msg: String, _ status: OSStatus = 0) -> Never {
    FileHandle.standardError.write("mac_tap: \(msg)\(status != 0 ? " (OSStatus \(status))" : "")\n".data(using: .utf8)!)
    exit(1)
}

guard CommandLine.arguments.count == 1 else { fail("usage: mac_tap | reader") }
signal(SIGPIPE, SIG_DFL)            // reader gone: end at once
let out = FileHandle.standardOutput

// 1. Global stereo tap of all processes, audio still plays normally.
let desc = CATapDescription(stereoGlobalTapButExcludeProcesses: [])
desc.isPrivate = true
desc.muteBehavior = .unmuted
desc.name = "meeting-transcriber tap"
var tapID = AudioObjectID(kAudioObjectUnknown)
var err = AudioHardwareCreateProcessTap(desc, &tapID)
guard err == noErr else { fail("cannot create process tap — macOS 14.2+ and System Audio Recording permission required", err) }

// 2. Tap stream format.
var fmt = AudioStreamBasicDescription()
var size = UInt32(MemoryLayout<AudioStreamBasicDescription>.size)
var addr = AudioObjectPropertyAddress(
    mSelector: kAudioTapPropertyFormat,
    mScope: kAudioObjectPropertyScopeGlobal,
    mElement: kAudioObjectPropertyElementMain)
err = AudioObjectGetPropertyData(tapID, &addr, 0, nil, &size, &fmt)
guard err == noErr else { fail("cannot read tap format", err) }
let channels = Int(fmt.mChannelsPerFrame)
let nonInterleaved = (fmt.mFormatFlags & kAudioFormatFlagIsNonInterleaved) != 0
guard (fmt.mFormatFlags & kAudioFormatFlagIsFloat) != 0, fmt.mBitsPerChannel == 32 else {
    fail("unexpected tap format (flags \(fmt.mFormatFlags), \(fmt.mBitsPerChannel) bits)")
}

// 3. A tap is read through a private aggregate device that contains it.
let aggDesc: [String: Any] = [
    kAudioAggregateDeviceNameKey: "meeting-transcriber aggregate",
    kAudioAggregateDeviceUIDKey: "meeting-transcriber-\(UUID().uuidString)",
    kAudioAggregateDeviceIsPrivateKey: true,
    kAudioAggregateDeviceIsStackedKey: false,
    // Not autostart: that waits until some app plays sound, and while it waits Core Audio holds up the start of
    // the microphone (the recording hung at its start in a quiet room). Started here, the tap gives silence at once.
    kAudioAggregateDeviceTapAutoStartKey: false,
    kAudioAggregateDeviceTapListKey: [[
        kAudioSubTapUIDKey: desc.uuid.uuidString,
        kAudioSubTapDriftCompensationKey: true,
    ]],
]
var aggID = AudioObjectID(kAudioObjectUnknown)
err = AudioHardwareCreateAggregateDevice(aggDesc as CFDictionary, &aggID)
guard err == noErr else {
    AudioHardwareDestroyProcessTap(tapID)
    fail("cannot create aggregate device", err)
}

func cleanup() {
    AudioHardwareDestroyAggregateDevice(aggID)
    AudioHardwareDestroyProcessTap(tapID)
}

// 4. IO proc: write captured frames to stdout (interleaving if needed).
let queue = DispatchQueue(label: "mac_tap.io")
var procID: AudioDeviceIOProcID?
err = AudioDeviceCreateIOProcIDWithBlock(&procID, aggID, queue) { _, inData, _, _, _ in
    let abl = UnsafeMutableAudioBufferListPointer(UnsafeMutablePointer(mutating: inData))
    if abl.count == 0 { return }
    if !nonInterleaved || abl.count == 1 {
        for buf in abl where buf.mData != nil && buf.mDataByteSize > 0 {
            out.write(Data(bytes: buf.mData!, count: Int(buf.mDataByteSize)))
        }
    } else {
        let frames = Int(abl[0].mDataByteSize) / 4
        var inter = [Float](repeating: 0, count: frames * abl.count)
        for (c, buf) in abl.enumerated() {
            guard let p = buf.mData?.assumingMemoryBound(to: Float.self) else { continue }
            for f in 0..<frames { inter[f * abl.count + c] = p[f] }
        }
        inter.withUnsafeBufferPointer { out.write(Data(buffer: $0)) }
    }
}
guard err == noErr, let ioProc = procID else { cleanup(); fail("cannot create IO proc", err) }

print("FORMAT \(Int(fmt.mSampleRate)) \(channels)")
fflush(stdout)

err = AudioDeviceStart(aggID, ioProc)
guard err == noErr else {
    AudioDeviceDestroyIOProcID(aggID, ioProc)
    cleanup()
    fail("cannot start capture", err)
}

// 5. Run until SIGINT/SIGTERM, then tear down cleanly.
signal(SIGINT, SIG_IGN)
signal(SIGTERM, SIG_IGN)
let stop: () -> Void = {
    AudioDeviceStop(aggID, ioProc)
    AudioDeviceDestroyIOProcID(aggID, ioProc)
    queue.sync {}
    try? out.close()
    cleanup()
    exit(0)
}
let sigint = DispatchSource.makeSignalSource(signal: SIGINT, queue: .main)
let sigterm = DispatchSource.makeSignalSource(signal: SIGTERM, queue: .main)
sigint.setEventHandler(handler: stop)
sigterm.setEventHandler(handler: stop)
sigint.resume()
sigterm.resume()
dispatchMain()
