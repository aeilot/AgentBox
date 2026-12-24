import Foundation
@preconcurrency import Virtualization

// Only the VZ queue touches a live machine. Its owner is retained until
// teardown, including failed admission or restore.
final class WorkerMachine: @unchecked Sendable {
    let vmQueue = DispatchQueue(label: "app.agentbox.vz")
    let vzVirtualMachine: VZVirtualMachine
    init(_ config: VZVirtualMachineConfiguration) {
        self.vzVirtualMachine = VZVirtualMachine(configuration: config, queue: vmQueue)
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
        let runtimeLayer = try admitImage()
        let configuration = StageTimer()
        config.bootLoader = VZLinuxBootLoader(kernelURL: dir.appending(path: "kernel"))
        let guest = AgentBoxGuest(initrd: dir.appending(path: "initrd.gz"), runtimeLayer: runtimeLayer)
        try guest.configure(config)
        try config.validate()
        let instance = WorkerMachine(config)
        configuration.finish("FrameworkConfigure")
        try await runAdmitted(instance)
    }
}
