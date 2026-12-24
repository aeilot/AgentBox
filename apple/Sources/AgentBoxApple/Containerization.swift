import Containerization
import ContainerizationExtras
import Foundation
import NIOPosix
@preconcurrency import Virtualization

typealias WorkerMachine = VZVirtualMachineInstance

extension AgentBoxGuest: VZInstanceExtension {
    func configureVZ(
        _ config: inout VZVirtualMachineConfiguration,
        allocator: any AddressAllocator<Character>,
        storageDeviceCount: Int,
        mountsByID: [String: [Mount]]
    ) throws {
        guard mountsByID.values.allSatisfy({ $0.isEmpty }) else {
            throw WorkerError.invalidConfiguration
        }
        try configure(config)
    }
}

extension Worker {
    static func runMachine(dir: URL, cpus: Int, mib: UInt64) async throws {
        // One serialized VM per worker, with no vsock or vminitd service.
        // Avoid allocating an idle event loop for every CPU on the host.
        let group = MultiThreadedEventLoopGroup(numberOfThreads: 1)
        do {
            try await runWithGroup(dir: dir, cpus: cpus, mib: mib, group: group)
        } catch {
            try? await group.shutdownGracefully()
            throw error
        }
        try await group.shutdownGracefully()
    }

    static func runWithGroup(
        dir: URL, cpus: Int, mib: UInt64, group: MultiThreadedEventLoopGroup
    ) async throws {
        let admission = try admitImage()
        guard admission != .seeded else { throw WorkerError.invalidConfiguration }
        let runtimeLayer = admission == .layered
        let configuration = StageTimer()
        let instance = try VZVirtualMachineInstance(group: group) { config in
            config.cpus = cpus
            config.memoryInBytes = mib << 20
            config.kernel = Kernel(path: dir.appending(path: "kernel"), platform: .linuxArm)
            config.initialFilesystem = .any(type: "ext4", source: "rootfs", destination: "/")
            config.extensions = [
                AgentBoxGuest(initrd: dir.appending(path: "initrd.gz"), runtimeLayer: runtimeLayer)
            ]
        }
        configuration.finish("FrameworkConfigure")
        try await startAdmitted(instance)
        try await supervise(instance)
    }
}
