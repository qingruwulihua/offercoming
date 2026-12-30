import AppKit
import AVFoundation
import Carbon.HIToolbox
import CoreAudio
import CoreGraphics
import CoreMedia
import Foundation
import ScreenCaptureKit

private func jsonPrint(_ obj: Any) {
    if let data = try? JSONSerialization.data(withJSONObject: obj, options: []),
       let text = String(data: data, encoding: .utf8) {
        print(text)
        fflush(stdout)
    }
}

private func errPrint(_ text: String) {
    if let data = (text + "\n").data(using: .utf8) {
        FileHandle.standardError.write(data)
    }
}

private func argValue(_ flag: String) -> String? {
    let args = CommandLine.arguments
    guard let idx = args.firstIndex(of: flag), idx + 1 < args.count else {
        return nil
    }
    return args[idx + 1]
}

// MARK: - Permissions

private func micStatusString() -> String {
    switch AVCaptureDevice.authorizationStatus(for: .audio) {
    case .authorized:
        return "authorized"
    case .notDetermined:
        return "notDetermined"
    case .denied:
        return "denied"
    case .restricted:
        return "restricted"
    @unknown default:
        return "unknown"
    }
}

private func cmdCheckPermissions() -> Int32 {
    let screen = CGPreflightScreenCaptureAccess()
    let mic = micStatusString()
    let accessibility = AXIsProcessTrusted()
    let inputMonitoring = CGPreflightListenEventAccess()
    jsonPrint([
        "screen": screen,
        "microphone": mic,
        "accessibility": accessibility,
        "input_monitoring": inputMonitoring,
        "macos": ProcessInfo.processInfo.operatingSystemVersionString,
    ])
    return 0
}

private func cmdRequestScreenPerm() -> Int32 {
    let granted = CGRequestScreenCaptureAccess()
    jsonPrint(["screen": granted])
    return 0
}

private func cmdOpenSettings(_ target: String) -> Int32 {
    guard let url = URL(string: target) else { return 1 }
    let ok = NSWorkspace.shared.open(url)
    jsonPrint(["ok": ok])
    return ok ? 0 : 1
}

// MARK: - Active window rect

private func cmdActiveWindow() -> Int32 {
    let selfPid = ProcessInfo.processInfo.processIdentifier
    let excludePid = argValue("--exclude-pid").flatMap { Int32($0) } ?? -1
    guard let frontPid = NSWorkspace.shared.frontmostApplication?.processIdentifier,
          frontPid > 0, frontPid != selfPid, frontPid != excludePid else {
        jsonPrint([:])
        return 1
    }

    let ignoredOwners: Set<String> = [
        "Window Server",
        "Control Center",
        "Dock",
        "SystemUIServer",
        "Notification Center",
        "Spotlight",
        "Screenshot",
        "screencaptureui",
        "offercoming",
        "笨猫面试助手",
        "笨猫笔试助手",
    ]

    let options: CGWindowListOption = [.optionOnScreenOnly, .excludeDesktopElements]
    guard let rawList = CGWindowListCopyWindowInfo(options, kCGNullWindowID) as? [[String: Any]] else {
        jsonPrint([:])
        return 1
    }

    func pickWindow() -> [String: Any]? {
        for info in rawList {
            let layer = info[kCGWindowLayer as String] as? Int ?? -1
            if layer != 0 { continue }

            let pid = info[kCGWindowOwnerPID as String] as? Int32 ?? -1
            guard pid == frontPid else { continue }

            let owner = info[kCGWindowOwnerName as String] as? String ?? ""
            if ignoredOwners.contains(owner) { continue }

            let alpha = info[kCGWindowAlpha as String] as? Double ?? 1.0
            if alpha <= 0.05 { continue }

            guard let bounds = info[kCGWindowBounds as String] as? [String: Any] else { continue }
            let x = (bounds["X"] as? NSNumber)?.doubleValue ?? 0
            let y = (bounds["Y"] as? NSNumber)?.doubleValue ?? 0
            let w = (bounds["Width"] as? NSNumber)?.doubleValue ?? 0
            let h = (bounds["Height"] as? NSNumber)?.doubleValue ?? 0
            if w < 40 || h < 40 { continue }

            let title = info[kCGWindowName as String] as? String ?? ""
            return [
                "left": Int(x.rounded()),
                "top": Int(y.rounded()),
                "right": Int((x + w).rounded()),
                "bottom": Int((y + h).rounded()),
                "width": Int(w.rounded()),
                "height": Int(h.rounded()),
                "owner": owner,
                "title": title,
                "pid": Int(pid),
            ]
        }
        return nil
    }

    if let match = pickWindow(),
       NSWorkspace.shared.frontmostApplication?.processIdentifier == frontPid {
        jsonPrint(match)
        return 0
    }

    jsonPrint([:])
    return 1
}

// MARK: - Audio loopback via ScreenCaptureKit

private final class AudioLoopbackCapture: NSObject, SCStreamOutput, SCStreamDelegate {
    private let targetRate: Double
    private let excludePid: Int32
    private let stdoutFD = FileHandle.standardOutput.fileDescriptor
    private var stream: SCStream?
    private var converter: AVAudioConverter?
    private var inputFormat: AVAudioFormat?
    private let targetFormat: AVAudioFormat
    private let queue = DispatchQueue(label: "com.benmao.audio-loopback")
    private var stopping = false

    init(targetRate: Double, excludePid: Int32) {
        self.targetRate = targetRate
        self.excludePid = excludePid
        self.targetFormat = AVAudioFormat(
            commonFormat: .pcmFormatFloat32,
            sampleRate: targetRate,
            channels: 1,
            interleaved: false
        )!
        super.init()
    }

    func start() async throws {
        let content = try await SCShareableContent.excludingDesktopWindows(false, onScreenWindowsOnly: false)
        guard let display = content.displays.first else {
            throw NSError(domain: "benmao.helper", code: 2, userInfo: [
                NSLocalizedDescriptionKey: "没有找到可用的显示器"
            ])
        }

        let excludedApps = content.applications.filter { app in
            if excludePid > 0 && app.processID == excludePid { return true }
            if app.processID == ProcessInfo.processInfo.processIdentifier { return true }
            return false
        }

        let filter = SCContentFilter(display: display, excludingApplications: excludedApps, exceptingWindows: [])
        let config = SCStreamConfiguration()
        config.capturesAudio = true
        config.excludesCurrentProcessAudio = true
        config.sampleRate = Int(targetRate)
        config.channelCount = 1
        // 视频输出降到最低，只用于满足 SCStream 的必需配置
        config.width = 2
        config.height = 2
        config.minimumFrameInterval = CMTime(value: 1, timescale: 1)
        config.queueDepth = 3

        let scStream = SCStream(filter: filter, configuration: config, delegate: self)
        try scStream.addStreamOutput(self, type: .audio, sampleHandlerQueue: queue)
        try await scStream.startCapture()
        self.stream = scStream
        errPrint("READY:\(Int(targetRate)):mono:f32")
    }

    func stopAndExit(_ code: Int32) {
        if stopping { return }
        stopping = true
        let scStream = self.stream
        self.stream = nil
        if let scStream = scStream {
            Task {
                try? await scStream.stopCapture()
                exit(code)
            }
            // 兜底防止 stopCapture 卡住
            DispatchQueue.global().asyncAfter(deadline: .now() + 1.0) {
                exit(code)
            }
        } else {
            exit(code)
        }
    }

    private func writeAll(_ ptr: UnsafeRawPointer, count: Int) -> Bool {
        var remaining = count
        var cursor = ptr
        while remaining > 0 {
            let written = Darwin.write(stdoutFD, cursor, remaining)
            if written <= 0 {
                if errno == EINTR { continue }
                return false
            }
            remaining -= written
            cursor = cursor.advanced(by: written)
        }
        return true
    }

    func stream(_ stream: SCStream, didOutputSampleBuffer sampleBuffer: CMSampleBuffer, of type: SCStreamOutputType) {
        guard !stopping, type == .audio else { return }
        guard CMSampleBufferDataIsReady(sampleBuffer) else { return }
        let frameCount = CMSampleBufferGetNumSamples(sampleBuffer)
        if frameCount <= 0 { return }

        guard let desc = CMSampleBufferGetFormatDescription(sampleBuffer),
              let asbdPtr = CMAudioFormatDescriptionGetStreamBasicDescription(desc) else {
            return
        }
        let asbd = asbdPtr.pointee

        if inputFormat == nil ||
            inputFormat!.sampleRate != asbd.mSampleRate ||
            inputFormat!.channelCount != asbd.mChannelsPerFrame ||
            inputFormat!.streamDescription.pointee.mFormatFlags != asbd.mFormatFlags {
            var mutableAsbd = asbd
            if let fmt = AVAudioFormat(streamDescription: &mutableAsbd) {
                inputFormat = fmt
                converter = AVAudioConverter(from: fmt, to: targetFormat)
            } else {
                return
            }
        }

        guard let srcFmt = inputFormat, let conv = converter else { return }

        // 快速路径：已经是目标采样率、单声道、Float32
        let isFloat = (asbd.mFormatFlags & kAudioFormatFlagIsFloat) != 0
        if isFloat &&
            asbd.mChannelsPerFrame == 1 &&
            abs(asbd.mSampleRate - targetRate) < 1.0 &&
            asbd.mBitsPerChannel == 32 {
            var bufferListSize = 0
            CMSampleBufferGetAudioBufferListWithRetainedBlockBuffer(
                sampleBuffer,
                bufferListSizeNeededOut: &bufferListSize,
                bufferListOut: nil,
                bufferListSize: 0,
                blockBufferAllocator: nil,
                blockBufferMemoryAllocator: nil,
                flags: 0,
                blockBufferOut: nil
            )
            let rawMem = UnsafeMutableRawPointer.allocate(byteCount: bufferListSize, alignment: MemoryLayout<AudioBufferList>.alignment)
            defer { rawMem.deallocate() }
            let ablPtr = rawMem.bindMemory(to: AudioBufferList.self, capacity: 1)
            var blockBuffer: CMBlockBuffer?
            let status = CMSampleBufferGetAudioBufferListWithRetainedBlockBuffer(
                sampleBuffer,
                bufferListSizeNeededOut: nil,
                bufferListOut: ablPtr,
                bufferListSize: bufferListSize,
                blockBufferAllocator: nil,
                blockBufferMemoryAllocator: nil,
                flags: kCMSampleBufferFlag_AudioBufferList_Assure16ByteAlignment,
                blockBufferOut: &blockBuffer
            )
            if status == noErr, let data = ablPtr.pointee.mBuffers.mData {
                let bytes = Int(ablPtr.pointee.mBuffers.mDataByteSize)
                if bytes > 0 && !writeAll(data, count: bytes) {
                    stopAndExit(0)
                }
            }
            return
        }

        // 通用路径：用 AVAudioConverter 统一转为 16kHz mono Float32
        guard let inBuffer = AVAudioPCMBuffer(pcmFormat: srcFmt, frameCapacity: AVAudioFrameCount(frameCount)) else {
            return
        }
        inBuffer.frameLength = AVAudioFrameCount(frameCount)
        let status = CMSampleBufferCopyPCMDataIntoAudioBufferList(
            sampleBuffer,
            at: 0,
            frameCount: Int32(frameCount),
            into: inBuffer.mutableAudioBufferList
        )
        if status != noErr { return }

        let ratio = targetRate / srcFmt.sampleRate
        let outCap = max(1, Int(Double(frameCount) * ratio) + 64)
        guard let outBuffer = AVAudioPCMBuffer(pcmFormat: targetFormat, frameCapacity: AVAudioFrameCount(outCap)) else {
            return
        }

        var supplied = false
        var convError: NSError?
        let convStatus = conv.convert(to: outBuffer, error: &convError) { _, outStatus in
            if supplied {
                outStatus.pointee = .noDataNow
                return nil
            }
            supplied = true
            outStatus.pointee = .haveData
            return inBuffer
        }

        if convStatus == .error || convError != nil { return }
        let outFrames = Int(outBuffer.frameLength)
        if outFrames > 0, let ptr = outBuffer.floatChannelData?[0] {
            if !writeAll(ptr, count: outFrames * MemoryLayout<Float>.size) {
                stopAndExit(0)
            }
        }
    }

    func stream(_ stream: SCStream, didStopWithError error: Error) {
        errPrint("STREAM_ERROR:\(error.localizedDescription)")
        stopAndExit(2)
    }
}

private var globalCapture: AudioLoopbackCapture?

private func startParentWatcher() {
    let initialPPID = getppid()
    let timer = DispatchSource.makeTimerSource(queue: .global())
    timer.schedule(deadline: .now() + 2.0, repeating: 2.0)
    timer.setEventHandler {
        if getppid() != initialPPID {
            if let cap = globalCapture {
                cap.stopAndExit(0)
            } else {
                for ref in registeredHotkeys {
                    UnregisterEventHotKey(ref)
                }
                exit(0)
            }
        }
    }
    timer.resume()
    parentWatcherTimer = timer
}

private var parentWatcherTimer: DispatchSourceTimer?

private func cmdAudioLoopback() -> Int32 {
    signal(SIGPIPE, SIG_IGN)
    startParentWatcher()

    if !CGPreflightScreenCaptureAccess() {
        errPrint("PERMISSION_DENIED:需要「屏幕录制与系统音频录制」权限才能采集系统声音")
        return 3
    }

    let rate = argValue("--samplerate").flatMap { Double($0) } ?? 16000.0
    let excludePid = argValue("--exclude-pid").flatMap { Int32($0) } ?? -1
    let capture = AudioLoopbackCapture(targetRate: rate, excludePid: excludePid)
    globalCapture = capture

    let termSource = DispatchSource.makeSignalSource(signal: SIGTERM, queue: .main)
    termSource.setEventHandler {
        capture.stopAndExit(0)
    }
    termSource.resume()
    signal(SIGTERM, SIG_IGN)

    let intSource = DispatchSource.makeSignalSource(signal: SIGINT, queue: .main)
    intSource.setEventHandler {
        capture.stopAndExit(0)
    }
    intSource.resume()
    signal(SIGINT, SIG_IGN)

    Task {
        do {
            try await capture.start()
        } catch {
            errPrint("START_ERROR:\(error.localizedDescription)")
            exit(1)
        }
    }

    dispatchMain()
}

// MARK: - Audio input devices

private func cmdListAudioInputs() -> Int32 {
    var propertyAddress = AudioObjectPropertyAddress(
        mSelector: kAudioHardwarePropertyDevices,
        mScope: kAudioObjectPropertyScopeGlobal,
        mElement: kAudioObjectPropertyElementMain
    )
    var dataSize: UInt32 = 0
    guard AudioObjectGetPropertyDataSize(AudioObjectID(kAudioObjectSystemObject), &propertyAddress, 0, nil, &dataSize) == noErr else {
        jsonPrint([])
        return 1
    }
    let count = Int(dataSize) / MemoryLayout<AudioDeviceID>.size
    var deviceIDs = [AudioDeviceID](repeating: 0, count: count)
    guard AudioObjectGetPropertyData(AudioObjectID(kAudioObjectSystemObject), &propertyAddress, 0, nil, &dataSize, &deviceIDs) == noErr else {
        jsonPrint([])
        return 1
    }

    var results: [[String: Any]] = []
    for devID in deviceIDs {
        var streamAddr = AudioObjectPropertyAddress(
            mSelector: kAudioDevicePropertyStreamConfiguration,
            mScope: kAudioDevicePropertyScopeInput,
            mElement: kAudioObjectPropertyElementMain
        )
        var streamSize: UInt32 = 0
        guard AudioObjectGetPropertyDataSize(devID, &streamAddr, 0, nil, &streamSize) == noErr, streamSize > 0 else {
            continue
        }
        let raw = UnsafeMutableRawPointer.allocate(byteCount: Int(streamSize), alignment: MemoryLayout<AudioBufferList>.alignment)
        defer { raw.deallocate() }
        let abl = raw.bindMemory(to: AudioBufferList.self, capacity: 1)
        guard AudioObjectGetPropertyData(devID, &streamAddr, 0, nil, &streamSize, abl) == noErr else {
            continue
        }
        let buffers = UnsafeMutableAudioBufferListPointer(abl)
        let inputChannels = buffers.reduce(0) { $0 + Int($1.mNumberChannels) }
        if inputChannels <= 0 { continue }

        var nameAddr = AudioObjectPropertyAddress(
            mSelector: kAudioObjectPropertyName,
            mScope: kAudioObjectPropertyScopeGlobal,
            mElement: kAudioObjectPropertyElementMain
        )
        var cfName: Unmanaged<CFString>?
        var nameSize = UInt32(MemoryLayout<Unmanaged<CFString>?>.size)
        guard AudioObjectGetPropertyData(devID, &nameAddr, 0, nil, &nameSize, &cfName) == noErr,
              let name = cfName?.takeRetainedValue() as String? else {
            continue
        }
        results.append(["name": name, "channels": inputChannels, "id": Int(devID)])
    }
    jsonPrint(results)
    return 0
}

// MARK: - Global hotkeys via Carbon RegisterEventHotKey

private var hotkeyActionMap: [UInt32: String] = [:]
private var registeredHotkeys: [EventHotKeyRef] = []

private let hotkeyKeyMap: [String: UInt32] = [
    "a": UInt32(kVK_ANSI_A), "b": UInt32(kVK_ANSI_B), "c": UInt32(kVK_ANSI_C),
    "d": UInt32(kVK_ANSI_D), "e": UInt32(kVK_ANSI_E), "f": UInt32(kVK_ANSI_F),
    "g": UInt32(kVK_ANSI_G), "h": UInt32(kVK_ANSI_H), "i": UInt32(kVK_ANSI_I),
    "j": UInt32(kVK_ANSI_J), "k": UInt32(kVK_ANSI_K), "l": UInt32(kVK_ANSI_L),
    "m": UInt32(kVK_ANSI_M), "n": UInt32(kVK_ANSI_N), "o": UInt32(kVK_ANSI_O),
    "p": UInt32(kVK_ANSI_P), "q": UInt32(kVK_ANSI_Q), "r": UInt32(kVK_ANSI_R),
    "s": UInt32(kVK_ANSI_S), "t": UInt32(kVK_ANSI_T), "u": UInt32(kVK_ANSI_U),
    "v": UInt32(kVK_ANSI_V), "w": UInt32(kVK_ANSI_W), "x": UInt32(kVK_ANSI_X),
    "y": UInt32(kVK_ANSI_Y), "z": UInt32(kVK_ANSI_Z),
    "0": UInt32(kVK_ANSI_0), "1": UInt32(kVK_ANSI_1), "2": UInt32(kVK_ANSI_2),
    "3": UInt32(kVK_ANSI_3), "4": UInt32(kVK_ANSI_4), "5": UInt32(kVK_ANSI_5),
    "6": UInt32(kVK_ANSI_6), "7": UInt32(kVK_ANSI_7), "8": UInt32(kVK_ANSI_8),
    "9": UInt32(kVK_ANSI_9),
    "enter": UInt32(kVK_Return), "return": UInt32(kVK_Return),
    "space": UInt32(kVK_Space), "tab": UInt32(kVK_Tab),
    "esc": UInt32(kVK_Escape), "escape": UInt32(kVK_Escape),
    "backspace": UInt32(kVK_Delete), "delete": UInt32(kVK_ForwardDelete),
    "left": UInt32(kVK_LeftArrow), "right": UInt32(kVK_RightArrow),
    "up": UInt32(kVK_UpArrow), "down": UInt32(kVK_DownArrow),
    "f1": UInt32(kVK_F1), "f2": UInt32(kVK_F2), "f3": UInt32(kVK_F3),
    "f4": UInt32(kVK_F4), "f5": UInt32(kVK_F5), "f6": UInt32(kVK_F6),
    "f7": UInt32(kVK_F7), "f8": UInt32(kVK_F8), "f9": UInt32(kVK_F9),
    "f10": UInt32(kVK_F10), "f11": UInt32(kVK_F11), "f12": UInt32(kVK_F12),
    "-": UInt32(kVK_ANSI_Minus), "=": UInt32(kVK_ANSI_Equal),
    "[": UInt32(kVK_ANSI_LeftBracket), "]": UInt32(kVK_ANSI_RightBracket),
    ";": UInt32(kVK_ANSI_Semicolon), "'": UInt32(kVK_ANSI_Quote),
    ",": UInt32(kVK_ANSI_Comma), ".": UInt32(kVK_ANSI_Period),
    "/": UInt32(kVK_ANSI_Slash), "\\": UInt32(kVK_ANSI_Backslash),
    "`": UInt32(kVK_ANSI_Grave),
]

private func parseHotkey(_ combo: String) -> (modifiers: UInt32, keyCode: UInt32)? {
    let parts = combo.lowercased()
        .split(separator: "+")
        .map { $0.trimmingCharacters(in: .whitespaces) }
        .filter { !$0.isEmpty }
    guard !parts.isEmpty else { return nil }

    var mods: UInt32 = 0
    var keyToken: String?
    for part in parts {
        switch part {
        case "ctrl", "control":
            mods |= UInt32(controlKey)
        case "alt", "option", "opt":
            mods |= UInt32(optionKey)
        case "shift":
            mods |= UInt32(shiftKey)
        case "cmd", "command", "meta", "super", "win":
            mods |= UInt32(cmdKey)
        default:
            keyToken = part
        }
    }
    guard let key = keyToken, let code = hotkeyKeyMap[key] else {
        return nil
    }
    return (mods, code)
}

private struct MouseHotkeyBinding {
    let action: String
    let buttonNumber: Int
    let modifiers: NSEvent.ModifierFlags
}

private var mouseHotkeyBindings: [MouseHotkeyBinding] = []
private var mouseGlobalMonitor: Any?
private var mouseLocalMonitor: Any?

private func parseMouseHotkey(_ combo: String) -> (buttonNumber: Int, modifiers: NSEvent.ModifierFlags)? {
    let parts = combo.lowercased()
        .split(separator: "+")
        .map { $0.trimmingCharacters(in: .whitespaces) }
        .filter { !$0.isEmpty }
    guard !parts.isEmpty else { return nil }

    var mods: NSEvent.ModifierFlags = []
    var button: Int?
    for part in parts {
        switch part {
        case "ctrl", "control":
            mods.insert(.control)
        case "alt", "option", "opt":
            mods.insert(.option)
        case "shift":
            mods.insert(.shift)
        case "cmd", "command", "meta", "super", "win":
            mods.insert(.command)
        case "mouse_middle":
            button = 2
        case "mouse_button_4":
            button = 3
        case "mouse_button_5":
            button = 4
        default:
            return nil
        }
    }
    guard let btn = button else { return nil }
    return (btn, mods)
}

private let hotkeySignature: OSType = 0x424D484B // 'BMHK'

private func cmdHotkeys() -> Int32 {
    signal(SIGPIPE, SIG_IGN)
    startParentWatcher()
    guard let specStr = argValue("--spec"),
          let specData = specStr.data(using: .utf8),
          let spec = try? JSONSerialization.jsonObject(with: specData) as? [String: String] else {
        errPrint("INVALID_SPEC")
        return 64
    }

    var eventSpec = EventTypeSpec(
        eventClass: OSType(kEventClassKeyboard),
        eventKind: UInt32(kEventHotKeyPressed)
    )

    let callback: EventHandlerUPP = { _, event, _ -> OSStatus in
        guard let event = event else { return OSStatus(eventNotHandledErr) }
        var hkID = EventHotKeyID()
        let status = GetEventParameter(
            event,
            EventParamName(kEventParamDirectObject),
            EventParamType(typeEventHotKeyID),
            nil,
            MemoryLayout<EventHotKeyID>.size,
            nil,
            &hkID
        )
        if status == noErr, hkID.signature == hotkeySignature, let action = hotkeyActionMap[hkID.id] {
            jsonPrint(["action": action])
            return noErr
        }
        return OSStatus(eventNotHandledErr)
    }

    InstallEventHandler(GetApplicationEventTarget(), callback, 1, &eventSpec, nil, nil)

    var nextID: UInt32 = 1
    for (action, combo) in spec.sorted(by: { $0.key < $1.key }) {
        let trimmed = combo.trimmingCharacters(in: .whitespaces)
        if trimmed.isEmpty { continue }
        if let mouse = parseMouseHotkey(trimmed) {
            mouseHotkeyBindings.append(
                MouseHotkeyBinding(action: action, buttonNumber: mouse.buttonNumber, modifiers: mouse.modifiers)
            )
            continue
        }
        guard let parsed = parseHotkey(trimmed) else {
            jsonPrint(["error": "无法解析热键", "action": action, "combo": trimmed])
            continue
        }
        var ref: EventHotKeyRef?
        let hkID = EventHotKeyID(signature: hotkeySignature, id: nextID)
        let status = RegisterEventHotKey(
            parsed.keyCode,
            parsed.modifiers,
            hkID,
            GetApplicationEventTarget(),
            0,
            &ref
        )
        if status == noErr, let ref = ref {
            registeredHotkeys.append(ref)
            hotkeyActionMap[nextID] = action
            nextID += 1
        } else {
            jsonPrint(["error": "OSStatus \(status)", "action": action, "combo": trimmed])
        }
    }

    if !mouseHotkeyBindings.isEmpty {
        let relevantMask: NSEvent.ModifierFlags = [.control, .option, .shift, .command]
        let handleMouse: (NSEvent) -> Void = { event in
            let mods = event.modifierFlags.intersection(relevantMask)
            let btn = event.buttonNumber
            for binding in mouseHotkeyBindings {
                if binding.buttonNumber == btn && binding.modifiers == mods {
                    jsonPrint(["action": binding.action])
                }
            }
        }
        mouseGlobalMonitor = NSEvent.addGlobalMonitorForEvents(matching: .otherMouseDown, handler: handleMouse)
        mouseLocalMonitor = NSEvent.addLocalMonitorForEvents(matching: .otherMouseDown) { event in
            handleMouse(event)
            return event
        }
    }

    jsonPrint(["ready": true, "count": registeredHotkeys.count + mouseHotkeyBindings.count])

    let cleanupAndExit: () -> Void = {
        for ref in registeredHotkeys {
            UnregisterEventHotKey(ref)
        }
        if let mon = mouseGlobalMonitor {
            NSEvent.removeMonitor(mon)
        }
        if let mon = mouseLocalMonitor {
            NSEvent.removeMonitor(mon)
        }
        exit(0)
    }

    let termSource = DispatchSource.makeSignalSource(signal: SIGTERM, queue: .main)
    termSource.setEventHandler(handler: cleanupAndExit)
    termSource.resume()
    signal(SIGTERM, SIG_IGN)

    let intSource = DispatchSource.makeSignalSource(signal: SIGINT, queue: .main)
    intSource.setEventHandler(handler: cleanupAndExit)
    intSource.resume()
    signal(SIGINT, SIG_IGN)

    let app = NSApplication.shared
    app.setActivationPolicy(.prohibited)
    app.run()
    return 0
}

// MARK: - Meeting app detection

private func cmdDetectMeetings() -> Int32 {
    let known: [(bundle: String, name: String)] = [
        ("com.tencent.meeting", "腾讯会议"),
        ("com.tencent.voovmeeting", "VooV Meeting"),
        ("com.electron.lark", "飞书"),
        ("com.bytedance.feishu", "飞书"),
        ("us.zoom.xos", "Zoom"),
        ("com.microsoft.teams", "Microsoft Teams"),
        ("com.microsoft.teams2", "Microsoft Teams"),
        ("com.cisco.webexmeetingsapp", "Webex"),
        ("com.tinyspeck.slackmacgap", "Slack"),
        ("com.hnc.Discord", "Discord"),
        ("com.apple.FaceTime", "FaceTime"),
    ]
    var found: [[String: Any]] = []
    for app in NSWorkspace.shared.runningApplications {
        let bid = (app.bundleIdentifier ?? "").lowercased()
        let localized = app.localizedName ?? ""
        for item in known {
            if bid == item.bundle.lowercased() || localized.localizedCaseInsensitiveContains(item.name) {
                found.append([
                    "name": item.name,
                    "bundle": app.bundleIdentifier ?? "",
                    "pid": Int(app.processIdentifier),
                    "active": app.isActive,
                ])
                break
            }
        }
    }
    jsonPrint(found)
    return 0
}

// MARK: - Main

let cmd = CommandLine.arguments.count > 1 ? CommandLine.arguments[1] : ""
switch cmd {
case "active-window":
    exit(cmdActiveWindow())
case "check-permissions":
    exit(cmdCheckPermissions())
case "request-screen-perm":
    exit(cmdRequestScreenPerm())
case "open-screen-settings":
    exit(cmdOpenSettings("x-apple.systempreferences:com.apple.preference.security?Privacy_ScreenCapture"))
case "open-mic-settings":
    exit(cmdOpenSettings("x-apple.systempreferences:com.apple.preference.security?Privacy_Microphone"))
case "open-input-monitoring-settings":
    exit(cmdOpenSettings("x-apple.systempreferences:com.apple.preference.security?Privacy_ListenEvent"))
case "list-audio-inputs":
    exit(cmdListAudioInputs())
case "detect-meetings":
    exit(cmdDetectMeetings())
case "hotkeys":
    exit(cmdHotkeys())
case "audio-loopback":
    exit(cmdAudioLoopback())
default:
    errPrint("Usage: mac_helper <active-window|check-permissions|request-screen-perm|open-screen-settings|open-mic-settings|open-input-monitoring-settings|list-audio-inputs|detect-meetings|hotkeys|audio-loopback>")
    exit(64)
}
