# Apple Silicon workers and verified pools

AgentBox can use three paths on Apple Silicon. The [shared guest comparison](../docs/evidence/apple-guarded/README.md) measures the first two with one pinned guest. The [direct VZ cold-start study](../docs/evidence/apple-vz-startup/README.md) measures a dedicated Linux guest with fresh boot entropy.

| Backend | Selected by the operator | Scope |
| --- | --- | --- |
| [GuardedHVF](../docs/apple-hvf.md) | `--accel hvf-guarded --hvf-managed` | Separate launcher, QEMU with HVF, signed-code checks, single-use exclusive VMs |
| Direct Virtualization.framework | `--accel apple --dev --apple-worker …/native-vz` | Small Swift worker, no SwiftPM dependency |
| Apple Containerization 0.61.0 | `--accel apple --dev --apple-worker …/test-apple` | VZ instance configured with Apple's Swift package |

Each Swift worker owns one offline arm64 VM. Both use the same [device configuration and control protocol](Sources/AgentBoxApple/Worker.swift). The [Containerization adapter](Sources/AgentBoxApple/Containerization.swift) adds a SwiftNIO event loop. No path uses a host directory share, guest NIC, Apple CLI service or OCI daemon. Use a dedicated test host. macOS lacks the Linux cgroup and VMM watchdog guarantees.

## Build and exercise

Run the commands from the AgentBox root. The Swift workers require Apple Silicon, macOS 26+, Swift 6.2+ and the macOS SDK. The host tools require Rust 1.90+ and CPython 3.12. Use the first block to build the direct VZ worker. The local ad hoc signature carries the virtualization entitlement.

```sh
base=.build/boxlite-bench
cargo build --locked --release --target-dir "$base/target" --bin agentboxd
worker="$base/native-vz"
xcrun swiftc -swift-version 6 -Osize -parse-as-library -target arm64-apple-macosx26.0 \
  -Xlinker -dead_strip apple/Sources/AgentBoxApple/Worker.swift apple/Native/Native.swift -o "$worker"
strip -u -r "$worker"
codesign --force --sign - --entitlements apple/virtualization.entitlements "$worker"
codesign --verify --strict "$worker"
```

To test Containerization, use the alternative worker below. The first build downloads Swift dependencies and digest-locked Alpine packages. The test harness defaults to this worker when `--worker` is omitted.

```sh
swift build --package-path apple -c release -j 5 --disable-automatic-resolution -Xswiftc -Osize
cp apple/.build/release/AgentBoxApple "$base/test-apple"
strip -u -r "$base/test-apple"
codesign --force --sign - --entitlements apple/virtualization.entitlements "$base/test-apple"
codesign --verify --strict "$base/test-apple"
python3.12 tools/build_guest.py --apple --cache-stdlib --output .build/apple-guest
python3.12 -B tests/template_pool.py apple fresh
python3.12 -B tests/template_pool.py apple global
python3.12 -B tests/template_pool.py apple tamper
```

Rebuild the daemon, worker and guest together. The shim verifies the worker first. While the executable loads, the shim checks the entire image. The worker waits on a private control socket for the admission byte before opening the boot files or creating a VM. PID 1 must report the expected mount profile and port protocol. The stock Apple image uses gzip stored blocks and checked-hash bytecode with `--cache-stdlib`. The regular Linux guest retains its existing build defaults.

### Optional diskless kernel

The [build recipe](kernel/configure.sh) starts from the pinned Alpine virt config and builds upstream Linux 6.18.70. It removes loadable modules, block storage and external networking drivers. Console and randomness drivers are built in. It retains 4 KiB pages, enables KASLR, hardens the slab allocator and raises mmap randomization to 28 bits. This kernel is specific to the offline Apple profile. Other guests keep the stock kernel.

Install `qemu-system-aarch64` with HVF support. The host downloads [pinned compiler packages and Linux source](kernel/build.lock.json) on the first run. The build uses a temporary 4 GiB Linux VM with no network or directory shares. Add `--offline` after the cache has been populated. The builder checks the resulting kernel configuration before publishing the Image and its local digest.

```sh
python3.12 tools/build_apple_kernel.py --jobs 3
python3.12 tools/build_guest.py --offline --apple --cache-stdlib \
  --apple-kernel .build/apple-kernel/Image \
  --apple-kernel-sha256 "$(cat .build/apple-kernel/Image.sha256)" \
  --output .build/apple-diskless
for mode in fresh global tamper; do
  python3.12 -B tests/template_pool.py apple "$mode" --image-dir .build/apple-diskless
done
```

The example trusts a build the operator just performed locally. For deployment, pin the expected kernel and final guest digests through a trusted channel. A hash shipped beside an unknown binary carries no provenance. No kernel, compiler packages or VM state are distributed here. The upstream [Linux sources](https://cdn.kernel.org/pub/linux/kernel/v6.x/) and Alpine packages retain their own licenses.

The source and compiler inputs are pinned. Binary hashes can differ between builds with the same resolved configuration. The kernel retains [GCC latent entropy](https://github.com/gregkh/linux/blob/v6.18.70/scripts/gcc-plugins/latent_entropy_plugin.c#L94-L115), which uses random constants during compilation. Record the local `config`, `Image.sha256` and final guest digest for every build.

### Optional read-only runtime layer

Choose this profile when a dedicated read-only block device is allowed. The diskless profile above remains available for policies that forbid block devices. Use separate output directories. The first layer build fetches [additional pinned SquashFS tools](kernel/layer.lock.json) and packs the files in a temporary offline HVF VM.

```sh
python3.12 tools/build_apple_kernel.py --runtime-layer --jobs 3 \
  --output .build/apple-layer-kernel
python3.12 tools/build_guest.py --apple --cache-stdlib --runtime-layer \
  --apple-kernel .build/apple-layer-kernel/Image \
  --apple-kernel-sha256 "$(cat .build/apple-layer-kernel/Image.sha256)" \
  --output .build/apple-layered
for mode in fresh global tamper; do
  python3.12 -B tests/template_pool.py apple "$mode" --image-dir .build/apple-layered --runtime-layer
done
```

The [partitioner](../tools/apple_layer.py) keeps the interpreter and common imports in the boot archive. It replaces cold regular files under `/usr` with links to their original bytes on SquashFS. Software that inspects symlinks or resolved paths can observe the change. Both profiles carry the same installed Python files. All mutable guest state stays in the VM.

Use `--apple-runtime-layer` on the daemon with the layered image directory and its explicitly pinned `--image-digest`. Each slot gets a private, read-only copy of `runtime.sqfs` outside the worker's writable subtree. Allow up to 64 MiB of additional file space per slot. The worker attaches the disk read-only, PID 1 verifies the device and mounts it with `ro,nodev,nosuid`. The shim keeps an open descriptor, checks that the path still identifies the same private file and verifies every block again before each restore. A mismatched image, writable file or replaced inode prevents reuse.

### Native guest supervisor

The shared guest comparison uses the optional Rust [PID 1](../guest/apple-init/src/boot.rs) and the pinned kernel with built-in drivers. The same image works with both Swift workers and GuardedHVF. This removes the Python interpreter and its imports from the ready handshake. Workloads can still run the same Python interpreter. The supervisor mounts the private filesystems, prepares job cgroups, checks the data port and configures unprivileged child execution before accepting work.

Install LLVM lld and make `ld.lld` available on PATH. Run the following after building `.build/apple-layer-kernel/Image` as above. The native supervisor uses a separate locked Cargo build, the musl static PIE startup objects and a [build-time ELF check](../tools/apple_init.py) for arm64 PIE, stack permissions, RELRO and external dependencies.

```sh
rustup target add aarch64-unknown-linux-musl
python3.12 tools/build_guest.py --apple --apple-native-init --cache-stdlib --runtime-layer \
  --apple-kernel .build/apple-layer-kernel/Image \
  --apple-kernel-sha256 "$(cat .build/apple-layer-kernel/Image.sha256)" \
  --output .build/apple-native
```

For a diskless native build, omit `--runtime-layer`, use the diskless kernel and its digest, and choose a different output directory. Use `--offline` only after the package and Cargo caches have been populated.

### Faster cold boot on direct VZ

The [paired cold-start study](../docs/evidence/apple-vz-startup/README.md) uses this opt-in profile. Build the direct worker and release daemon above. Install the HVF build tools, `aarch64-unknown-linux-musl` target and LLVM linker described above, plus the `lz4` command. The builder uses macOS `/usr/bin/patch`. Use a separate output directory for each profile. Add `--offline` to each build when all inputs are cached.

```sh
kernel=.build/apple-vz-kernel
guest=.build/apple-vz-seeded
worker=.build/boxlite-bench/native-vz
python3.12 -B tools/build_apple_kernel.py --runtime-layer --vz-boot-seed \
  --jobs 6 --output "$kernel"
python3.12 -B tools/build_guest.py --apple --apple-native-init --cache-stdlib \
  --runtime-layer --vz-boot-seed --apple-kernel "$kernel/Image" \
  --apple-kernel-sha256 "$(cat "$kernel/Image.sha256")" --output "$guest"
for mode in fresh global tamper; do
  python3.12 -B tests/template_pool.py apple "$mode" --worker "$worker" \
    --image-dir "$guest" --runtime-layer --apple-boot-seed || exit 1
done
python3.12 -B tests/vz_boot_seed.py --image-dir "$guest"
```

The last test locally compiles and signs disposable workers that omit activation, remove the entire boot record, corrupt its tag or omit the entropy device. It requests prewarming without any tenant commands and requires quarantine and full reclamation. Optionally add `--incompatible-worker .build/boxlite-bench/test-apple` to test the Containerization adapter after building it.

Use the native worker with `--accel apple --dev --apple-worker "$PWD/$worker" --apple-runtime-layer --apple-boot-seed --image-dir "$PWD/$guest" --image-digest "$(cat "$guest/digest")"` on the daemon. Check `apple_boot_seed` in `doctor`. Pass `--runtime-layer --apple-boot-seed` and the matching `--image-dir` and `--worker` to the test scripts. The build flag is `--vz-boot-seed`. Use the previous section's unseeded image for Containerization or GuardedHVF. A mismatched image or worker fails admission. The SDK cannot opt into a weaker policy.

The host pins the [Linux 6.18.70 sources](kernel/build.lock.json), applies a [two-file patch](kernel/vz-boot.patch) and checks both patched digests inside the offline builder. The build changes the guest kernel only. The original Linux files retain their upstream notices in [init/main.c](https://github.com/gregkh/linux/blob/v6.18.70/init/main.c) and [virtio_pci_modern.c](https://github.com/gregkh/linux/blob/v6.18.70/drivers/virtio/virtio_pci_modern.c). No guest binaries are distributed here.

- **Authenticated input.** The shim rechecks the worker, kernel, private LZ4 ramdisk and read-only runtime layer. An APFS clone or a new file supplies the ramdisk. The shim unlinks the single-link copy, verifies the exact descriptor inherited by the worker and admits boot only after all checks pass. Allow additional temporary file space for one full ramdisk per boot. The worker verifies ownership, permissions and link count. Before VM creation and again before retirement it checks the descriptor’s device, inode and exact size including the 80-byte record.
- **Fresh boot entropy.** The trusted [worker](Native/Native.swift) appends a version tag and 64 new random bytes from [SecRandomCopyBytes](https://developer.apple.com/documentation/security/secrandomcopybytes%28_%3A_%3A_%3A%29) to that private descriptor. Only a public mode flag appears on the kernel command line. The [guest hook](kernel/vz-boot-seed.h) checks the record, feeds the existing bootloader randomness API, clears the record before unpacking, and requires a ready RNG. The worker truncates and closes its copy after VZ starts. This is an unlinked file, with no promise of forensic erasure on the host filesystem.
- **Independent lease checks.** [PID 1](../guest/apple-init/src/boot.rs) requires the virtio entropy source, consumes fresh device output and still mixes an independent host seed for every lease, including restores. The original challenge, verification, pause and generation checks remain in force. The mode tag is framing. Trust comes from the locally approved artifacts, host and loader. This profile does not protect against a hostile host.

The seeded profile targets modern virtio PCI and removes unused platform drivers and dynamic debug. The build checks VM generation support and existing hardening options. The [configuration delta](../docs/evidence/apple-vz-framework/builds.json) applies only to this kernel. The compact profile moves additional cold Python files and all standard library sources to the same read-only SquashFS device. Its sealed bytecode loads without rereading the source. The worker still attaches no guest network or directory share. For another deployment, qualify and pin the new guest digest independently. Switching back requires the previous image and removing `--apple-boot-seed`.

### Service policy

For manual use pass `--dev --arch aarch64 --accel apple --apple-worker "$PWD/$base/test-apple" --image-dir "$PWD/.build/apple-guest" --image-digest "$(cat .build/apple-guest/digest)"` to `agentboxd serve` with a private state directory and socket. Set a host budget and pick one pool policy.

| SDK request | Daemon options | Credential options | After release |
| --- | --- | --- | --- |
| `reuse="none"` | No pool needed | Default | Destroy |
| `reuse="fresh", warm="required"` | `--warm-target 1` | `--global` | Destroy and replenish |
| `reuse="global", warm="required"` | `--warm-target 1 --allow-snapshot-reuse --template-pool --max-snapshot-resets 8` | `--global --allow-snapshot-reuse` | Verify reset or retire |

Restrict same-slot reset to Groups in one trust domain. Use separate daemon configurations for single-use and snapshot pools. The smoke test also exercises explicit SDK prewarming with a zero background target.

## Template and ownership

The design draws on [TrEnv-X's VMM lifecycle](https://github.com/kvcache-ai/TrEnv-X/blob/8bb02dc99df909f065322b576812401657680311/packages/orchestrator/sandbox/vmm.go#L177-L191). A host owns the inventory. A Group pays for its bound slot. Returning a slot ends the lease, and the slot still occupies host capacity while the shim resets it. The next Group cannot bind until verification and the ledger transition complete. The daemon wakes the reaper on retirement. Its periodic reconciliation loop remains a fallback.

1. After guest preparation and before any lease, pause and save the baseline. Record its SHA-256 digest and ordered block digests from the same read. The Apple state file uses the existing private baseline path even though its format is native VZ.
2. Drain the guest, fence the lease and pause. Stop the VZ machine while making and hashing a disposable copy. APFS can clone the file. Wait for confirmed stop and verify the entire copy in up to four parallel lanes before restore.
3. Restore into the same slot with its original VZ machine identifier. Reattach the console and resume. PID 1 holds the prior port open until it sees a new character-device inode for the same device. Wait for the distinct restored greeting before sending a fresh nonce. Reject a second disconnect, partial frame or stale response. Mix in new host entropy and verify a clean guest with a new identity.
4. Pause, check the channel, advance the generation and confirm the proof again before publishing readiness. A failed reset quarantines the slot for destruction. A generation cap forces retirement. On final shutdown the worker awaits VZ stop before exiting.

Apple templates are per slot. Independent slots do not share a VZ machine identifier. QEMU supports a daemon-local template across replacement VMs for the exact primary policy. Only the first verified, pre-lease baseline seeds it. Budget up to 128 MiB of additional daemon RAM outside slot charges, plus temporary snapshot files. The cache ends with the daemon. Test QEMU on this Mac with a stock `.build/aarch64` guest, QEMU and qemu-img installed, and `python3.12 -B tests/template_pool.py hvf global`.

The tests alternate two principals, check workspace and temporary file isolation, check distinct guest identities, verify generation rollover and require zero remaining slots after shutdown. The global tests damage a disposable baseline or the slot's runtime layer and require quarantine, destruction and blocked snapshot admissions. The tamper test checks a same-length image mutation after daemon startup. These tests provide no assurance against a compromised hypervisor or a hostile host. Keep snapshot sharing opt-in.

## End-to-end tests

Use the native worker, the layered Rust guest and the release daemon from above. Each test runs its own temporary daemon. The lifecycle and fault suites interrupt only their own services. The pipeline uses the Group SDK and three exclusive VMs per caller. Switch `--worker` to `"$base/test-apple"` to test Containerization.

```sh
base=.build/boxlite-bench
for mode in fresh global tamper; do
  python3.12 -B tests/template_pool.py apple "$mode" --worker "$base/native-vz" \
    --image-dir .build/apple-native --runtime-layer || exit 1
done
for suite in context jobs shared lifecycle pipeline faults; do
  python3.12 -B "tests/$suite.py" --dev --accel apple --worker "$base/native-vz" \
    --daemon "$base/target/release/agentboxd" \
    --image-dir .build/apple-native --runtime-layer || exit 1
done
```

For GuardedHVF, follow [the installation and preflight](../docs/apple-hvf.md#build-and-qualify-locally). Export `GUARDED_HVF`, replace `apple` with `hvf-guarded` in the accelerator argument only, and remove `--worker` and its value from these tests. They exercise development features, including snapshot rollback. Run `tests/apple_managed.py` separately for the exclusive single-use deployment policy.

The lifecycle test streams binary data through a daemon outage. The single-slot tests echo 128 KiB plus a lease-specific byte before and after reset. The fault suite covers a damaged baseline, an interrupted three-VM bind and VMM loss. Linux-only watchdog and cgroup checks are outside this Mac run.

## Compare direct VZ with GuardedHVF

The [next implementation plan (Chinese)](../docs/apple-next.md) separates worker changes, framework diagnostics and end-to-end batch measurements. It lists the acceptance checks for each experiment.

The [framework study](../docs/evidence/apple-vz-framework/README.md) compares cold VMs with one SDK command and separate temporary daemons. Build the [native supervisor](#native-guest-supervisor), [seeded VZ guest](#faster-cold-boot-on-direct-vz), release daemon and Swift worker above. Follow the [GuardedHVF preflight](../docs/apple-hvf.md#build-and-qualify-locally) on the same Mac. Keep the reviewed QEMU on `PATH`. The tests use Python 3.12 with assertions, with no BoxLite wheel or OCI layout required.

Run the commands sequentially. Use a fresh output directory each time. The harness requires an even 2–12 measured pairs and keeps the excluded warmup. Each VM starts after the SDK request, without a pool or snapshot. The two profiles use different guest artifacts with identical work. The optional common-guest command uses the unseeded layered image on both sides.

```sh
base=.build/boxlite-bench
daemon="$PWD/$base/target/release/agentboxd"
worker="$PWD/$base/native-vz"
export GUARDED_HVF="$(realpath ../GuardedHVF/target/release/guarded-hvf)"
out="$(mktemp -d "$base/vz-start.XXXXXXXX")"
agentbox_compare_cold() {
  python3.12 -B tests/apple_cold.py --daemon "$daemon" --worker "$worker" \
    --vz-image .build/apple-vz-seeded --apple-boot-seed \
    --hvf-image .build/apple-native "$@"
}
agentbox_compare_cold --rounds 12 --output "$out/cold-ab.json"
agentbox_compare_cold --rounds 12 --baseline-first --output "$out/cold-ba.json"
python3.12 -B tools/report_apple_cold.py "$out/cold-ab.json" "$out/cold-ba.json"

agentbox_compare_cold --rounds 6 --trace --output "$out/trace.json"
python3.12 -B tests/apple_cold.py --daemon "$daemon" --worker "$worker" \
  --vz-image .build/apple-native --hvf-image .build/apple-native \
  --rounds 4 --trace --output "$out/common-guest.json"
```

For a kernel-only comparison, use `--control-image` in place of `--hvf-image`. The control needs the same worker, seed policy, ramdisk and layer with a different kernel. To recreate the study's control, build the seeded kernel from [the preceding recipe](https://github.com/aeilot/AgentBox/tree/2039b082c479cc0cf992a0b8280df351d1962b6a/apple/kernel) in a separate checkout. Build a second guest with that kernel and its own verified digest using the same guest builder. Point `--control-image` at the resulting guest directory. Use six pairs each way and report a separate trace.

`--trace` enables nested worker timers. The report counts `FrameworkDisk` inside configuration, and queue dispatch, synchronous submission and Swift continuation inside `FrameworkStart`. The remainder of start measures the wait for the VZ callback. The outer ready interval still includes the guest handshake. The report rejects mixed profiles, duplicate runs and incompatible traces.

### Compare one change at a time

The [latest trials](../docs/evidence/apple-vz-next/README.md) hold everything fixed except one artifact. Replace `--hvf-image` with one of these options. The report refuses a control that changes nothing or changes anything else.

| Option | Only difference | Records |
| --- | --- | --- |
| `--control-worker PATH` | Swift worker | Source, flags or toolchain, exactly one of them |
| `--control-daemon PATH` | `agentboxd` | Both binary digests |
| `--control-guest DIR` | Ramdisk, optionally the layer | Same kernel |
| `--control-image DIR` | Kernel | Same user space |

To compare with Apple's Containerization framework, use `--containerization-worker "$base/test-apple"`, optionally with `--containerization-image DIR` for its own guest. That side never uses a boot seed. See the [recorded comparison](../docs/evidence/apple-containerization-cold/README.md).

Build workers with [the recording builder](../tools/build_vz_worker.py), which writes `worker.json` next to the binary: `python3.12 -B tools/build_vz_worker.py --output .build/worker-a`. Run each trial in both orders, then exchange the two artifacts and repeat. Two builds of the same code differed by about 1 ms on this Mac.

### Time complete batches of VZ and GuardedHVF

The variables come from the comparison above. Each strategy uses its own process and output file. Add `--reverse` for a second process with the opposite order.

```sh
agentbox_batch() {
  python3.12 -B tests/apple_batch.py "$@" --daemon "$daemon" --worker "$worker" \
    --vz-image .build/apple-vz-seeded --apple-boot-seed
}
agentbox_batch none --hvf-image .build/apple-native --output "$out/none-1.json"
agentbox_batch none --hvf-image .build/apple-native --reverse --output "$out/none-2.json"
agentbox_batch pool --hvf-image .build/apple-native --output "$out/pool-1.json"
agentbox_batch snapshot --output "$out/snapshot-1.json"
python3.12 -B tools/report_apple_batch.py "$out/none-1.json" "$out/none-2.json"
```

`none` creates a VM for each lease. `pool` opens an empty single-use pool inside the clock and closes it at the end. `snapshot` keeps one VZ VM for a single trust domain and has no GuardedHVF side. A batch ends when the last VM is destroyed, including unused replacements.

To compare two daemons on VZ, replace `--hvf-image DIR` with `--control-daemon PATH`. The [pool refill trial](../docs/evidence/apple-pool-refill/README.md) shows a complete comparison. Check the refill itself with `tests/refill.py`.

### Inspect VZ service startup

Run this optional probe on an idle Mac with the seeded image, the daemon and a fresh output path. It needs no GuardedHVF installation. Close other VM launchers for the duration of the short test.

```sh
python3.12 -B tests/vz_service.py --rounds 5 \
  --daemon .build/boxlite-bench/target/release/agentboxd \
  --image-dir .build/apple-vz-seeded --output .build/vz-service-01.json
```

The probe signs a disposable worker and boots and destroys one isolated VM per observation. It sends no tenant command. It identifies new services for this user with `ps` and queries `log show` only for the matching service and process IDs after teardown. Only the relative event timeline and build metadata go to the JSON report. Missing log access, different macOS event formats, ambiguous processes or incomplete event sequences can prevent a result. Keep system privacy settings intact. Marker intervals may cover multiple operations. Use untraced runs for the latency comparison.

## Same-host short benchmark

Build the comparison OCI layout from the same cached Alpine packages. Install the pinned BoxLite Python wheel in a dedicated environment. Use a fresh label per run.

```sh
python3.12 -m venv .build/apple-bench-env
py=.build/apple-bench-env/bin/python
"$py" -m pip install boxlite==0.17.4
python3.12 tests/apple_oci.py
```

`none` boots and destroys every VM. `global` starts with a verified slot and includes reset in each receipt. `cycle` starts empty, saves once, resets after each intermediate lease and destroys the final VM. `--handoff` times adjacent leases without inserting the competing runtime or inventory checks between them. The additional `fresh` mode records separate replacement wait times.

| BoxLite source | Timed work |
| --- | --- |
| `create` | Create, start, execute, stop and remove each Box |
| `snapshot` | Capture a clean online disk snapshot before first use. Stop, roll back and reattach before the next start. Remove the final Box. |
| `clone-restore` | Start and stop a clean seed, capture its disk and clone it. Restore that seed before subsequent clones. Stop and remove each clone and remove the seed at the end. |
| `clone` | Repeatedly clone the same stopped seed. This diagnostic failed on this Mac with BoxLite 0.17.4. See the [incomplete runs](../docs/evidence/apple-vz/diagnostics/failed-clones.json). |

For a diagnostic run use `--mode global --trace-vz` with its own label. It enables `AGENTBOX_TRACE_VZ=1` for the test host, recording stage names and microseconds in the slot's private log. The JSON trace includes first preparation and the excluded warmup. `StopAck` measures the remaining wait after the overlapped copy and digest. `Load` includes `FrameworkRestore` and `PortAttach`. The worker timings are nested. Adding them to the outer times would double count. Keep tracing disabled for the paired performance comparison.

### Reproduce the direct VZ cold comparison

Use the virtual environment and OCI layout above. Set `image` and `worker` to the artifacts from [Faster cold boot on direct VZ](#faster-cold-boot-on-direct-vz). Change the labels for subsequent trials. Each process creates one excluded warmup pair, then starts each measured VM from scratch. Run one command at a time.

```sh
py=.build/apple-bench-env/bin/python
image=.build/apple-vz-seeded
worker=.build/boxlite-bench/native-vz
run_vz_cold() {
  "$py" -B tests/apple_boxlite.py --accel apple --worker "$worker" \
    --mode none --runtime-layer --image-dir "$image" --apple-boot-seed "$@"
}
run_vz_cold --label local_cold_ab --rounds 12
run_vz_cold --label local_cold_ba --rounds 12 --boxlite-first
run_vz_cold --label local_trace --rounds 6 --trace-vz
run_vz_cold --label local_four_ab --rounds 4 --contiguous
run_vz_cold --label local_four_ba --rounds 4 --contiguous --boxlite-first
python3.12 -B tools/report_apple_bench.py .build/boxlite-bench/local_cold_*.json \
  .build/boxlite-bench/local_trace.json .build/boxlite-bench/local_four_*.json
```

For unseeded controls use `--image-dir .build/apple-native` and omit `--apple-boot-seed`. Use six pairs per order without tracing, then a separate six-pair run with `--trace-vz`. The archived controls use the exact previous guest digest. A local rebuild may differ. The [evidence directory](../docs/evidence/apple-vz-startup/README.md) includes the pooling rule and a standalone offline audit.

In individual cold trials `--trace-vz` captures VZ stage durations and the paired BoxLite metrics after execution and before reclamation. The reporter removes nested configuration and start durations from the readiness interval. Treat traced runs as diagnostics and keep them separate from the headline comparison.

### Cold starts and contiguous short batches

Run the two suites separately on the same idle Mac with the same `.build/apple-native` image. Use the [GuardedHVF checkout](../docs/apple-hvf.md#build-and-qualify-locally) for the first suite. Each suite alternates twelve cold pairs, then tests two, four and eight leases in both orders, with and without rollback. Each batch pays for its own first boot and last destruction. Change the prefix before repeating a suite.

```sh
export GUARDED_HVF="$(realpath ../GuardedHVF/target/release/guarded-hvf)"
py=.build/apple-bench-env/bin/python
"$py" -B tests/apple_short.py --prefix local_hvf --accel hvf-guarded \
  --image-dir .build/apple-native --runtime-layer
"$py" -B tests/apple_short.py --prefix local_vz --accel apple \
  --worker .build/boxlite-bench/native-vz --image-dir .build/apple-native --runtime-layer
python3.12 tools/report_apple_bench.py --suite .build/boxlite-bench/local_hvf_*.json
python3.12 tools/report_apple_bench.py --suite .build/boxlite-bench/local_vz_*.json
```

The GuardedHVF harness selects managed mode for one-shot and replacement comparisons. Snapshot modes use `--dev`. Every test derives temporary pins from its own local inputs. Never use the harness as a production trust source.

For a single four-lease cycle, use `tests/apple_boxlite.py --contiguous --rounds 4 --mode cycle` with the image, accelerator and a new `--label`. Repeat with `--boxlite-first` and a different label. Use `--mode none` to require a new VM for every lease. The harness removes its private BoxLite cache after checking inventory and closing the SDK.

See the [direct VZ cold results](../docs/evidence/apple-vz-startup/README.md), [shared guest results](../docs/evidence/apple-guarded/README.md), [pre-extraction comparisons](../docs/evidence/apple-cold/README.md), [VZ measurements](../docs/evidence/apple-vz/README.md), [early Containerization results](../docs/evidence/apple-containerization/README.md) and [research and design decisions](../docs/apple-vz-research.md).
