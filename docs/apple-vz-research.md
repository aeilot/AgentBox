# How much work belongs on a sandbox handoff?

For a coding agent the useful unit is a **verified change of owner**. Start the clock when Group A asks to stop. Stop it when Group B has completed its first correct operation. Also measure the whole batch from empty inventory back to empty inventory. A cheap claim can hide an expensive replacement, and the first tenant pays for a new template.

This note covers the experimental [Apple Silicon backend](../apple/README.md). All performance claims in the [short runs](evidence/apple-vz/README.md) are local measurements. The papers below motivate decisions and experiments. Their hardware, isolation contracts and clocks differ.

## Ownership and admission

[SandWeaver's architecture](https://github.com/aeilot/SandWeaver/blob/c895b435492669e6eb876f1a1edac7338d75b4f4/docs/architecture.md#L7-L17) separates the lifetime of a project workspace from the time a worker spends running tools. Its [scheduler](https://github.com/aeilot/SandWeaver/blob/c895b435492669e6eb876f1a1edac7338d75b4f4/sandweaver/scheduler.py#L443-L460) completes reset before releasing a worker and retires it on reset failure. Its [worker experiment](https://github.com/aeilot/SandWeaver/blob/c895b435492669e6eb876f1a1edac7338d75b4f4/docs/worker-reuse.md#L3-L26) also measures the next tenant's work. Delayed deletion sometimes made the combined handoff slower. The Docker prototype targets trusted local tasks.

AgentBox keeps the persistent workspace in a Group. One slot owns one dedicated VM and at most one live lease. The Apple template belongs to that slot and can serve authorized Groups sequentially. No Group can nominate a state file. A reusable snapshot must precede all tenant input.

```mermaid
flowchart TD
    C[Check policy, capacity and worker identity] --> W[Start worker behind a closed boot gate]
    W --> I{Kernel, ramdisk and optional private layer verified?}
    I -->|yes| V[Open boot gate and prepare offline PID 1]
    I -->|no| Q
    V --> S[Pause, save and seal a private baseline]
    S --> P[Resume, challenge, reseed, verify and pause]
    P --> R[Host owns verified ready capacity]
    R --> A[Bind Group A and charge its lease]
    A --> D[Drain, quiesce, fence lease and pause]
    D -->|retirement due| X[Stop VM, reap worker and release capacity]
    D -->|authorized reset| F[Host holds resetting capacity]
    F --> T[Stop VZ and check stopped state]
    F --> H[Verify every block of the restore copy and any runtime layer]
    T --> J{Both successful?}
    H --> J
    J -->|yes| L[Load paused state, reattach port and resume]
    L --> G[Require a replacement port and the restored greeting]
    G --> P
    J -->|no| Q[Quarantine slot]
    G -->|unexpected or missing frame| Q
    P -->|failed verification| Q
    Q --> X
    R --> B[Bind eligible Group B at next generation]
```

The graph shows a successful handoff and its most important failure edges. Any unresolved ownership or liveness failure keeps capacity unavailable. The daemon still accounts for the slot during reset. A Group explicitly opts in to snapshot reuse, as do the host and credential. A generation cap bounds the number of resets. The [pool contract](warm-pool.md) describes the accounting and lifecycle. The macOS development backend does not enforce Linux host cgroup limits.

## What transfers from the literature

| Source and observation | AgentBox decision or experiment |
| --- | --- |
| [TrEnv, SOSP 2024, §4.2.1 and Fig. 9](https://madsys.cs.tsinghua.edu.cn/publication/trenv-transparently-share-serverless-execution-environments-across-different-functions-and-nodes/SOSP24-huang.pdf#page=8) keeps common mounts and replaces function-specific filesystems. [TrEnv-X, §4](https://arxiv.org/html/2509.09525v2) explores OS support for memory templates. | Preserve the distinction between a host-owned clean base and lease data. Our offline VZ profile exposes no host mount. A writable filesystem swap alone would leave guest memory, processes and device state. |
| [Firecracker, NSDI 2020, p. 11](https://www.usenix.org/system/files/nsdi20-paper-agache.pdf#page=11) separates kernel selection and decompression costs from VMM overhead. | Measure kernel and ramdisk changes separately. A diskless profile can omit block and network drivers and build its console and entropy source into the kernel. Keep compiler hardening, process isolation and entropy checks. |
| [REAP, ASPLOS 2021](https://ease-lab.github.io/ease_website/pubs/REAP_ASPLOS21.pdf) records an invocation's working set and prefetches pages. [FaaSnap, EuroSys 2022](https://www.sysnet.ucsd.edu/~voelker/pubs/faasnap-eurosys22.pdf) uses compact loading sets and handles regions differently. | Measure both image bytes and the resident state at freeze. Try moving the Python tree to a read-only image and count the cost of faults in the first command. Never learn a shared page set by exporting tenant memory. |
| [Catalyzer, ASPLOS 2020](https://ipads.sjtu.edu.cn/_media/publications/duasplos20.pdf) restores state on demand and proposes sandbox fork. [SHELF and spliceVMA, OSDI 2026](https://www.usenix.org/conference/osdi26/presentation/holmes) co-design snapshot layout and the OS restore mechanism. | Their fast paths require control over mapping or restoring memory. Apple exposes a [whole-machine file restore](https://developer.apple.com/documentation/virtualization/vzvirtualmachine/restoremachinestatefrom%28url%3Acompletionhandler%3A%29?language=objc) that ends paused. Use its supported file and completion boundary. APFS cloning reduces file-copy work, without giving us control over VZ's page loading. |
| [aShare](https://link.springer.com/chapter/10.1007/978-981-92-4805-6_13) separates agent communication from execution and schedules idle capacity. [Aries, §5.3](https://arxiv.org/html/2607.29069) replays traces under alternative keepalive policies and counts checkpoint costs. | Measure ready capacity, empty-pool setup, verified reuse and retirement separately. For future trace replay record idle worker-seconds and queueing. A one-slot microbenchmark cannot establish fleet utilization. |
| [TClone](https://arxiv.org/abs/2605.17320) branches a live workspace. [DeltaBox, §4](https://arxiv.org/html/2605.22781v1) tracks filesystem and process changes to roll a session back. | Same-owner rollback may intentionally preserve credentials and running state. Keep these private checkpoints outside the global inventory. A caller with ongoing services, live sockets or unsaved state must retain the lease or supply an explicit continuation mechanism. |
| [Sandman, grading reuse study and Table A34](https://arxiv.org/html/2610.39711v1) observes residue after ordinary reset and tests checked restoration with deletion on failure. | Exercise the next lease, mutate a disposable baseline, and require destruction on failure. Filesystem marker checks supplement the trusted baseline, complete content checks and fresh challenge. Passing the probes gives bounded evidence for the tested paths. |

## Boot and restore experiments

[Lupine, EuroSys 2020](https://people.cs.vt.edu/djwillia/papers/eurosys20-lupine.pdf) motivates a Linux configuration tailored to the devices and services the guest uses. [SEVeriFast, ASPLOS 2024, Fig. 5](https://people.cs.vt.edu/djwillia/papers/asplos24-severifast.pdf#page=6) separates measurement, data movement and decompression. VZ provides a different trust model from SEV. We applied the timing breakdown to ordinary file verification. AgentBox makes no hardware attestation claim.

The [kernel recipe](../apple/kernel/configure.sh) keeps the locked arm64 ABI, entropy source, CPU mitigations, memory hardening and guest cgroups. The default kernel build excludes the block subsystem. An optional second build includes virtio block and read-only SquashFS for the [runtime layer](../apple/README.md#optional-read-only-runtime-layer). Both use 4 KiB pages. A 16 KiB kernel, LZ4 ramdisk and SquashFS loop device inside the ramdisk did not improve the combined path in exploratory trials.

The layered build moves infrequently used files out of the memory snapshot. The primary archive retains the interpreter and common imports. The normal file paths still resolve to the same bytes. Resolved filenames can change for cold files. The layer contains only public package material and precompiled Python modules from the locked build. It cannot contain Group data. Keep the diskless profile when an extra device, cross-file symlinks or a filesystem parser would violate policy.

An exploratory VZ balloon test on the stock kernel returned 65,536 guest pages before save. With the same 512 MiB configuration the state file still measured 34 MiB. Immediately after deflation was requested, the guest still reported ballooned pages. Apple describes the [target size](https://developer.apple.com/documentation/virtualization/vzvirtiotraditionalmemoryballoondevice/targetvirtualmachinememorysize) as an asynchronous request. Both measured profiles omit the balloon and keep full guest capacity.

## What the implementation can prove

1. The diskless image identity is `sha256:` followed by SHA-256 of the colon-separated, lowercase hex kernel and ramdisk digests. A layered image hashes `apple-squashfs-v1:<diskless identity>:<layer hex digest>` and uses the same prefix. The operator must pin the layered digest. The daemon measures the trusted worker at startup. During each initial read it computes ordered per-block SHA-256 digests over those same bytes. The daemon sends them to its private shim. They never come from an adjacent manifest supplied by a tenant.
2. Each Apple boot rereads the kernel, ramdisk and helper. The verifier checks lengths, ordering, all block contents and the final file identity. It uses at most four readers per shim. A baseline follows the same rule starting at the first save. The shim retains its trusted record until retirement. A new restore copy cannot update that record. [Implementation](../src/bin/agentboxd/vm/seal.rs)
3. Before sealing, the shim requires an empty protocol decoder and an empty kernel receive queue. On Apple the quiet interval overlaps the pause and save on the independent supervisor socket. Unexpected bytes and EOF remain observable on the data socket throughout. A post-save check precedes sealing. QEMU still waits while its guest runs. [Restore sequence](../src/bin/agentboxd/vm.rs)
4. A VZ restore may finish before the guest has reopened its virtio port. Linux [unregisters the port before removing its old device node](https://github.com/gregkh/linux/blob/v6.18.70/drivers/char/virtio_console.c#L1479-L1525). A new node can also [appear before registration completes](https://github.com/gregkh/linux/blob/v6.18.70/drivers/char/virtio_console.c#L1377-L1428). After a single pre-challenge hangup with no pending frame, [PID 1](../guest/apple.py) retries only missing-node and not-yet-registered errors for at most one second. It keeps the old descriptor, verifies a new inode on the same filesystem for the same character device, closes the old descriptor and emits a distinct greeting. A repeated disconnect, stale nonce, bad seed response or failed clean check prevents a lease. The greeting only gates the challenge. It does not advance the generation.
5. Every incarnation receives new host entropy, reseeds the guest kernel, rotates guest identity and proves liveness on the active port. The baseline still contains kernel and interpreter state from one boot. Reseeding cannot re-randomize that boot's kernel layout. The [KASLR study](https://research.ibm.com/publications/kaslr-in-the-age-of-microvms) motivates keeping boot-time randomization enabled. Require a fresh VM for policies that need independent boot randomness or forbid shared provenance.
6. The optional layer is copied into the private slot with mode `0400`. The shim holds the original descriptor and requires a single link and the same file identity. Each reset verifies all its bytes alongside the disposable state file before VZ can load. VZ exposes a read-only block device. The guest checks the read-only flag and mount options. UID 65534 has no direct device access. A fault in either file triggers quarantine, destruction and a block on further snapshot admissions.

The host operator, daemon, shim, VZ and image directory remain trusted. The development profile has no defense against a hostile process running as the host service owner, including replacement between a path check and VZ opening that path. A nonce is a liveness check. It cannot attest the absence of a compromised hypervisor. These limitations exclude hostile multi-tenant production deployment on this backend.

### An empty read during a lease

The first large binary echo test failed before the daemon was stopped. A diagnostic guest saw reads of 4,096 bytes, 4,096 bytes and zero bytes on an attached port. Poll still reported readable data. The remaining bytes completed the same frame. Increasing the host socket buffer changed the result in this experiment. Depending on that buffer size would make correctness depend on how writes are split.

The Linux driver determines [read length from the queued buffer](https://github.com/gregkh/linux/blob/v6.18.70/drivers/char/virtio_console.c#L662-L698) and [reports guest or host disconnection through hangup](https://github.com/gregkh/linux/blob/v6.18.70/drivers/char/virtio_console.c#L969-L990). During a verified, active lease the Apple supervisor tolerates a single empty read on a connected port. It retains the partial frame and continues on the same descriptor. A second consecutive zero, hangup, error, invalid descriptor, zero during initial verification or zero after quiescing fails closed. Restoring a port is a separate pre-lease operation. The [unit cases](../tests/test_apple.py) and [multi-generation echo](../tests/template_pool.py) exercise these boundaries.

## Cold startup after the split

The [shared guest runs](evidence/apple-guarded/README.md) used one pinned kernel, a read-only SquashFS layer and a native Rust supervisor. Moving the prepare and verify handshake into [PID 1](../guest/apple-init/src/boot.rs) avoids importing Python before every lease. The measured command still starts the same CPython executable as BoxLite. A [direct VZ worker](../apple/Native/Native.swift) and the [Containerization adapter](../apple/Sources/AgentBoxApple/Containerization.swift) share the device setup and admission gate.

The [GuardedHVF adapter](../src/bin/agentboxd/vm/guarded.rs) delegates host confinement and launch to a separately pinned executable. It verifies the admission receipt, both socket peers and the paused QMP state before resuming. GuardedHVF reached 106.5 ms median spawn against 150.3 ms in its paired baseline. With that same guest direct VZ took 187.5 ms against 143.8 ms.

The [follow-up VZ study](evidence/apple-vz-startup/README.md) measured early boot with the arm64 virtual counter. Most of the 43.7 ms deficit occurred while Linux was still initializing its allocator and other subsystems. With the same diagnostic kernel, supplying fresh host entropy before SLUB initialization reduced median freelist randomization from 30.81 to 0.05 ms. The Linux shuffle stayed enabled. The CPU counter captured the work before the normal kernel clock was running.

The [opt-in profile](../apple/README.md#faster-cold-boot-on-direct-vz) adds a checked boot record, an earlier virtio status recheck and an LZ4 initramfs. Configuration and start still consume about 92 ms together on this host. After excluding one warmup per run, 24 untraced pairs reached 134.15 ms median SDK spawn against 142.69 ms using BoxLite. The old guest with the same new host binaries took 186.69 ms against 141.52 ms in 12 separate control pairs. All measured VMs started from scratch and were destroyed. Reuse and billing remain separate questions.

## Which policy wins?

Let `C` be the cost of one new VM through destruction, `F` the first reusable lease including save and reset, `R` an interior lease including reset, and `L` the last lease including destruction. For a sequential one-slot batch of at least two requests the measured sum is `F + sum(R_i) + L`. Under stationary costs the break-even test is `F + (n - 2) R + L < n C`. Report the actual sums first. Use the model only to estimate a threshold. A generation cap requires paying the setup cost again.

A scheduler can use [SandWeaver's dependency proposal](https://github.com/aeilot/SandWeaver/blob/c895b435492669e6eb876f1a1edac7338d75b4f4/docs/lease-and-dependencies.md#L24-L37) to estimate time to useful work. First filter by isolation, authorization, compatibility, capacity and workspace continuity. Then compare waiting for a suitable slot with starting a fresh VM. Include the costs of rebuilding dependencies and recovering persistent state. This is a research direction. AgentBox does not yet learn those costs from application traces.

The practical floor to measure on this host is the native VZ operation with the same CPU, memory, devices and baseline, plus necessary guest and lease work. A trace without digest checks can isolate VZ cost but cannot be used as the production result or as a theoretical lower bound. A faster backend could change that floor.
