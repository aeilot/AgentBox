import Foundation
@preconcurrency import Virtualization

// AgentBox boots its own diskless PID 1. Keep the tenant protocol and the
// supervisor on separate socketpairs, both inherited from the shim.
struct AgentBoxGuest: Sendable {
    let initrd: URL
    let runtimeLayer: Bool

    static func attachment() throws -> VZFileHandleSerialPortAttachment {
        func duplicate() throws -> FileHandle {
            let fd = dup(STDIN_FILENO)
            guard fd >= 0 else { throw WorkerError.invalidConfiguration }
            return FileHandle(fileDescriptor: fd, closeOnDealloc: true)
        }
        return try VZFileHandleSerialPortAttachment(
            fileHandleForReading: duplicate(), fileHandleForWriting: duplicate())
    }

    func configure(_ config: VZVirtualMachineConfiguration) throws {
        guard let loader = config.bootLoader as? VZLinuxBootLoader,
              config.networkDevices.isEmpty, config.storageDevices.isEmpty else {
            throw WorkerError.invalidConfiguration
        }
        loader.initialRamdiskURL = initrd
        loader.commandLine = "console=hvc0 panic=-1 quiet"
        config.serialPorts = []
        config.socketDevices = []
        // Containerization provisions an empty hotplug share by default.
        // Neither profile needs a file-sharing device, even when idle.
        config.directorySharingDevices = []
        if runtimeLayer {
            // Only the shim can select this fixed, slot-private artifact.
            let attach = StageTimer()
            let layer = try VZDiskImageStorageDeviceAttachment(
                url: URL(fileURLWithPath: "../runtime.sqfs"),
                readOnly: true, cachingMode: .cached, synchronizationMode: .none)
            attach.finish("FrameworkDisk")
            config.storageDevices = [VZVirtioBlockDeviceConfiguration(attachment: layer)]
        }
        let console = VZVirtioConsoleDeviceConfiguration()
        let log = VZVirtioConsolePortConfiguration()
        log.isConsole = true
        let sink = try FileHandle(forWritingTo: URL(fileURLWithPath: "/dev/null"))
        log.attachment = VZFileHandleSerialPortAttachment(
            fileHandleForReading: nil, fileHandleForWriting: sink)
        console.ports[0] = log
        let port = VZVirtioConsolePortConfiguration()
        port.name = "agentbox"
        port.attachment = try Self.attachment()
        console.ports[1] = port
        config.consoleDevices = [console]
    }
}

enum WorkerError: Error {
    case invalidConfiguration, invalidRequest, unexpectedState
}

// Durations inside a shim operation overlap that operation. Never add them
// to the shim's wall clock or include input, paths or VM identifiers.
struct StageTimer: Sendable {
    static let enabled = getenv("AGENTBOX_TRACE_VZ") != nil
    private let start = enabled ? DispatchTime.now().uptimeNanoseconds : nil

    func finish(_ stage: StaticString, at end: StageTimer = StageTimer()) {
        guard let start, let stop = end.start else { return }
        let us = (stop - start) / 1000
        FileHandle.standardError.write(Data("vz_us \(stage) \(us)\n".utf8))
    }
}

@main
struct Worker {
    // Boot through VZ itself. Our guest speaks the AgentBox challenge on
    // the inherited data port and does not wait for a vminitd service.
    static func startAdmitted(_ instance: WorkerMachine) async throws {
        let start = StageTimer()
        typealias Boundaries = (entered: StageTimer, callback: StageTimer)
        let bounds: Boundaries = try await withCheckedThrowingContinuation { done in
            instance.vmQueue.async {
                let entered = StageTimer()
                instance.vzVirtualMachine.start { result in
                    let callback = StageTimer()
                    done.resume(with: result.map { (entered, callback) })
                }
                entered.finish("FrameworkSubmit")
            }
        }
        // Record only intervals. The remaining time inside FrameworkStart
        // is the wait from the synchronous return to the VZ callback.
        let resumed = StageTimer()
        start.finish("FrameworkStart", at: resumed)
        start.finish("FrameworkDispatch", at: bounds.entered)
        bounds.callback.finish("FrameworkContinuation", at: resumed)
    }

    static func stop(_ instance: WorkerMachine) async throws {
        let timer = StageTimer()
        try await withCheckedThrowingContinuation { (done: CheckedContinuation<Void, Error>) in
            instance.vmQueue.async {
                instance.vzVirtualMachine.stop { error in
                    if let error { done.resume(throwing: error) }
                    else { done.resume() }
                }
            }
        }
        guard instance.vmQueue.sync(execute: { instance.vzVirtualMachine.state == .stopped }) else {
            throw WorkerError.unexpectedState
        }
        timer.finish("FrameworkStop")
    }

    static func checkpoint(_ instance: WorkerMachine, restore: Bool) async throws {
        let path = URL(fileURLWithPath: "machine.vzstate")
        let timer = StageTimer()
        try await withCheckedThrowingContinuation { (done: CheckedContinuation<Void, Error>) in
            instance.vmQueue.async {
                let finish: (Error?) -> Void = { error in
                    if let error { done.resume(throwing: error) }
                    else { done.resume() }
                }
                if restore {
                    instance.vzVirtualMachine.restoreMachineStateFrom(url: path, completionHandler: finish)
                } else {
                    instance.vzVirtualMachine.saveMachineStateTo(url: path, completionHandler: finish)
                }
            }
        }
        timer.finish(restore ? "FrameworkRestore" : "FrameworkSave")
    }

    static func main() async throws {
        do { try await run() }
        catch {
            FileHandle.standardError.write(Data("Apple worker failed: \(error)\n".utf8))
            exit(1)
        }
    }

    static func run() async throws {
        let args = CommandLine.arguments
        guard args.count == 5, args[4] == "--await-image",
              let cpus = Int(args[2]), let mib = UInt64(args[3]) else {
            throw WorkerError.invalidConfiguration
        }
        guard cpus == 1, mib == 512 else { throw WorkerError.invalidConfiguration }
        let dir = URL(filePath: args[1], directoryHint: .isDirectory)
        try await runMachine(dir: dir, cpus: cpus, mib: mib)
    }

    enum Admission {
        case diskless, layered, seeded
    }

    static func admitImage() throws -> Admission {
        // Do not use even inherited guest data until the shim has
        // authenticated the worker, kernel, ramdisk and optional layer.
        switch try readControl() {
        case 0: return .diskless
        case 6: return .layered
        case 7: return .seeded
        default: throw WorkerError.invalidRequest
        }
    }

    static func readControl() throws -> UInt8? {
        var op: UInt8 = 0
        while true {
            let n = Darwin.read(STDOUT_FILENO, &op, 1)
            if n < 0 && errno == EINTR { continue }
            if n == 0 { return nil }
            guard n == 1 else { throw WorkerError.invalidRequest }
            return op
        }
    }

    @concurrent static func supervise(_ instance: WorkerMachine) async throws {
        while true {
            guard let op = try readControl() else {
                // Final retirement must include VZ teardown. A rejected
                // restore may already have stopped the machine.
                if instance.vmQueue.sync(execute: { instance.vzVirtualMachine.state != .stopped }) {
                    try await stop(instance)
                }
                return
            }
            switch op {
            case 1:
                try await instance.pause()
                guard instance.vmQueue.sync(execute: { instance.vzVirtualMachine.state == .paused }) else {
                    throw WorkerError.unexpectedState
                }
            case 2:
                try await instance.resume()
                guard instance.vmQueue.sync(execute: { instance.vzVirtualMachine.state == .running }) else {
                    throw WorkerError.unexpectedState
                }
            case 3:
                try await checkpoint(instance, restore: false)
            case 4:
                try await stop(instance)
            case 5:
                try await checkpoint(instance, restore: true)
                let attach = StageTimer()
                try instance.vmQueue.sync {
                    guard let console = instance.vzVirtualMachine.consoleDevices.first as? VZVirtioConsoleDevice,
                          let port = console.ports[1] else { throw WorkerError.invalidConfiguration }
                    port.attachment = nil
                    port.attachment = try AgentBoxGuest.attachment()
                }
                attach.finish("PortAttach")
                guard instance.vmQueue.sync(execute: { instance.vzVirtualMachine.state == .paused }) else {
                    throw WorkerError.unexpectedState
                }
            default:
                throw WorkerError.invalidRequest
            }
            try FileHandle.standardOutput.write(contentsOf: Data("ok\n".utf8))
        }
    }
}
