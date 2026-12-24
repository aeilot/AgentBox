import Foundation
import Security
@preconcurrency import Virtualization

// Descriptor 3 is the shim's verified, already unlinked copy. No seed is
// carried by a path, command line, environment, image digest or guest RPC.
private struct BootRamdisk {
    static let fd: Int32 = 3
    static let recordSize = 80
    let offset: off_t
    private let device: dev_t
    private let inode: ino_t
    let url = URL(fileURLWithPath: "/dev/fd/3")

    private static func privateFile() throws -> stat {
        var info = stat()
        guard fstat(fd, &info) == 0, info.st_mode == S_IFREG | 0o600,
              info.st_nlink == 0, info.st_uid == geteuid() else {
            throw WorkerError.invalidConfiguration
        }
        return info
    }

    init() throws {
        let info = try Self.privateFile()
        let fd = Self.fd
        guard info.st_size > 0, info.st_size <= 1 << 30,
              fcntl(fd, F_SETFD, FD_CLOEXEC) == 0 else {
            throw WorkerError.invalidConfiguration
        }
        offset = info.st_size
        device = info.st_dev
        inode = info.st_ino
        try withUnsafeTemporaryAllocation(of: UInt8.self, capacity: Self.recordSize) { bytes in
            guard let base = bytes.baseAddress else { throw WorkerError.invalidConfiguration }
            defer { memset_s(base, bytes.count, 0, bytes.count) }
            let tag = "ABX-BOOT-SEED-v1".utf8
            guard tag.count + 64 == bytes.count else { throw WorkerError.invalidConfiguration }
            for (i, byte) in tag.enumerated() { bytes[i] = byte }
            guard SecRandomCopyBytes(kSecRandomDefault, 64, base + tag.count) == errSecSuccess,
                  pwrite(fd, base, bytes.count, offset) == bytes.count else {
                throw WorkerError.invalidConfiguration
            }
        }
    }

    // A successful VZ start can precede a fatal early boot. Reject a lost or
    // truncated record before handing control to VZ. Linux checks its contents.
    func checkExtent() throws {
        let info = try Self.privateFile()
        guard info.st_dev == device, info.st_ino == inode,
              info.st_size == offset + off_t(Self.recordSize) else {
            throw WorkerError.invalidConfiguration
        }
    }

    func retire() throws {
        // VZ has copied the initrd into guest memory. Drop the extra bytes
        // before accepting control requests, including a checkpoint.
        try checkExtent()
        guard ftruncate(Self.fd, offset) == 0, Darwin.close(Self.fd) == 0 else {
            throw WorkerError.unexpectedState
        }
    }
}

// A stopped guest cannot send a ready frame. Closing the data channel
// wakes the shim even when the guest dies before opening its console.
// A host-initiated stop for rollback is handled by its completion handler.
private final class GuestExit: NSObject, VZVirtualMachineDelegate {
    func guestDidStop(_ virtualMachine: VZVirtualMachine) {
        _ = shutdown(STDIN_FILENO, SHUT_RDWR)
    }

    func virtualMachine(_ virtualMachine: VZVirtualMachine, didStopWithError error: Error) {
        _ = shutdown(STDIN_FILENO, SHUT_RDWR)
    }
}

// Only the VZ queue touches a live machine. Its owner is retained until
// teardown, including failed admission or restore.
final class WorkerMachine: @unchecked Sendable {
    let vmQueue = DispatchQueue(label: "app.agentbox.vz")
    private let guestExit = GuestExit()
    let vzVirtualMachine: VZVirtualMachine
    init(_ config: VZVirtualMachineConfiguration) {
        self.vzVirtualMachine = VZVirtualMachine(configuration: config, queue: vmQueue)
        vmQueue.sync { vzVirtualMachine.delegate = guestExit }
    }
    func pause() async throws {
        try await withCheckedThrowingContinuation { (done: CheckedContinuation<Void, Error>) in
            vmQueue.async {
                self.vzVirtualMachine.pause { done.resume(with: $0) }
            }
        }
    }
    func resume() async throws {
        try await withCheckedThrowingContinuation { (done: CheckedContinuation<Void, Error>) in
            vmQueue.async {
                self.vzVirtualMachine.resume { done.resume(with: $0) }
            }
        }
    }
}

extension Worker {
    static func runMachine(dir: URL, cpus: Int, mib: UInt64) async throws {
        // This configuration contains no image paths or devices backed by
        // files. Initialize it while the shim verifies the image.
        let config = VZVirtualMachineConfiguration()
        config.platform = VZGenericPlatformConfiguration()
        config.cpuCount = cpus
        config.memorySize = mib << 20
        config.entropyDevices = [VZVirtioEntropyDeviceConfiguration()]
        let admission = try admitImage()
        let configuration = StageTimer()
        let ramdisk = admission == .seeded ? try BootRamdisk() : nil
        config.bootLoader = VZLinuxBootLoader(kernelURL: dir.appending(path: "kernel"))
        let guest = AgentBoxGuest(
            initrd: ramdisk?.url ?? dir.appending(path: "initrd.gz"),
            runtimeLayer: admission != .diskless)
        try guest.configure(config)
        if ramdisk != nil {
            guard let loader = config.bootLoader as? VZLinuxBootLoader else {
                throw WorkerError.invalidConfiguration
            }
            loader.commandLine += " agentbox.vz_seed=1"
        }
        try config.validate()
        try ramdisk?.checkExtent()
        let instance = WorkerMachine(config)
        configuration.finish("FrameworkConfigure")
        try await startAdmitted(instance)
        try ramdisk?.retire()
        try await supervise(instance)
    }
}
