# Direct VZ cold startup on Apple Silicon

**A fresh direct VZ VM reached SDK readiness in 134.15 ms versus 142.69 ms for BoxLite 0.17.4** on one Apple M4. The opt-in Linux guest led in 24 of 24 measured pairs. Its smallest lead was 0.113 ms. Treat these as short local measurements. This path uses Apple's Virtualization.framework directly, with no warm pool, snapshot, GuardedHVF or Containerization worker.

[Measured sources](https://github.com/aeilot/AgentBox/tree/d89d031ee7cf2685aae606692130a8274ce3ab4e) · [Build the profile](../../../apple/README.md#faster-cold-boot-on-direct-vz) · [Repeat the trials](../../../apple/README.md#reproduce-the-direct-vz-cold-comparison) · [Checksums](SHA256SUMS)

## From spawn through destruction

Two untraced 12-pair runs alternated the order on every pair. [Run A](cold-ab.json) began with AgentBox and [run B](cold-ba.json) with BoxLite. Each run has one excluded warmup pair. The table pools all 24 measured pairs. Times are medians in milliseconds. The saving column takes the median of the 24 within-pair differences, BoxLite minus AgentBox.

| SDK clock | Direct VZ | BoxLite | Paired saving | VZ wins |
| --- | ---: | ---: | ---: | ---: |
| Cold spawn | **134.15** | 142.69 | 7.55 | 24/24 |
| Execute | 20.89 | 24.81 | 4.05 | 24/24 |
| First result, spawn + execute | **155.37** | 167.71 | 11.65 | 24/24 |
| Reclaim | 5.38 | 62.77 | 57.56 | 24/24 |
| Full lifecycle | **160.40** | 229.72 | 67.61 | 24/24 |

The difference between the two spawn medians is 8.54 ms (6.0% of BoxLite). Full lifecycle time fell by 30.2%. Compute each combined clock inside each sample before taking its median. First result already includes spawn and execution.

**The old guest reproduces the gap.** The [historical run](../apple-guarded/native-vz/cold.json) recorded 187.5155 versus 143.8285 ms, a deficit of 43.687 ms. It has no guest stage clocks. We kept that exact image digest and used the same daemon and Swift worker for six pairs starting with [AgentBox](control-ab.json) and six starting with [BoxLite](control-ba.json). The old guest took 186.69 versus 141.52 ms and lost all 12 spawns. The new guest saved 52.54 ms relative to the old guest on the same host binaries. The two guest profiles ran in separate trials. Their BoxLite medians also moved by 1.16 ms.

**Back-to-back requests.** Two trials reversed which runtime ran first. Each runtime completed its entire four-lease batch from empty inventory through the final destruction. All eight requests per runtime received new VMs. The batch clock for [AgentBox first](four-ab.json) was 637.46 versus 917.09 ms and for [BoxLite first](four-ba.json) was 658.11 versus 930.73 ms. The reporter subtracts only the harness's extra BoxLite `info()` calls. Raw BoxLite wall times were 917.97 and 931.55 ms. These batches are excluded from the 24 individual pairs.

## Where the time went

Two independent six-pair traces used the [old image](trace-control.json) and [new image](trace-seeded.json). Each column shows **mean** milliseconds so the contributions add to the SDK spawn clock. These traces are separate from every untraced result above.

| Part of the AgentBox spawn call | Old guest | New guest | Saved |
| --- | ---: | ---: | ---: |
| Worker verification, private boot copy and process launch | 0.36 | 1.43 | −1.07 |
| Guest image verification and admission | 9.48 | 6.06 | 3.41 |
| VZ configuration | 5.43 | 5.62 | −0.19 |
| VZ start through its callback | 86.86 | 86.49 | 0.36 |
| Remaining readiness time | **80.20** | **30.46** | **49.74** |
| Prepare, challenge, verify, pause | 0.39 | 0.39 | <0.01 |
| Other SDK, daemon and scheduling time | 5.14 | 5.02 | 0.12 |
| **Mean SDK spawn** | **187.86** | **135.48** | **52.38** |

The [reporter](../../../tools/report_apple_bench.py) subtracts nested `FrameworkConfigure` and `FrameworkStart` durations from `Ready` once. The remainder includes guest boot, queueing and readiness delivery. Guest execution can overlap the VZ callback. The 86.49 ms start interval is the largest measured component left, about 64% of SDK spawn. It includes framework work opaque to this trace. It establishes no theoretical lower bound.

For the trace paired with the new guest, BoxLite reported mean VMM spawn of 2.50 ms, guest connection of 126.00 ms and container initialization of 15.17 ms. A further 3.76 ms fell outside these counters. The [BoxLite pipeline](https://github.com/boxlite-ai/boxlite/blob/a5002debdb2d0a0ac82a0cb8117b24aef0128225/boxlite/src/litebox/init/mod.rs#L262-L273) and [metric mapping](https://github.com/boxlite-ai/boxlite/blob/a5002debdb2d0a0ac82a0cb8117b24aef0128225/boxlite/src/litebox/init/mod.rs#L321-L330) put connection time in `guest_boot_duration_ms`. This includes waiting for guest communication. Only the outer SDK clocks are directly comparable across the two runtimes.

## Linux boot probes

The ordinary kernel log starts its clock too late to see the whole delay. A diagnostic kernel recorded the arm64 virtual counter at `primary_entry` and immediately before key calls. An instrumented Rust PID 1 sampled the same 24 MHz counter on entry. The [probe data](boot-probes.json) contain durations, kernel and base artifact digests, one excluded warmup per experiment, and every measured pair. The counters, optional seed path and diagnostic guest log reader were used only in the lab. They are absent from the normal build and SDK benchmarks.

### Early randomness

Five alternating pairs used one instrumented Linux 6.18.70 binary and the same base ramdisk and runtime layer. Both sides used a private clone. Only the seeded arm appended a new boot record. Each cell is a separate median in milliseconds.

| Counter interval | Control | Early seed |
| --- | ---: | ---: |
| Entry to `init_freelist_randomization` | 3.400 | 2.916 |
| Freelist shuffle through the next `cpuhp_setup_state_nocalls` boundary | **30.814** | **0.053** |
| Next boundary to `time_init` | 2.429 | 1.401 |
| `time_init` to `do_basic_setup` | **12.681** | **1.011** |
| `do_basic_setup` to PID 1 | 27.520 | 26.108 |
| **Entry to PID 1** | **76.664** | **31.221** |

Linux [initializes SLUB freelists](https://github.com/gregkh/linux/blob/v6.18.70/mm/slub.c#L8603-L8612) with a [shuffle that repeatedly requests random integers](https://github.com/gregkh/linux/blob/v6.18.70/mm/slab_common.c#L1086-L1103). Before the RNG is ready, the [integer API bypasses its batch cache](https://github.com/gregkh/linux/blob/v6.18.70/drivers/char/random.c#L512-L540) and the [empty-state path can extract entropy for each call](https://github.com/gregkh/linux/blob/v6.18.70/drivers/char/random.c#L345-L359). This explains why a working virtio entropy device that initializes later could not avoid the early cost. The broader `time_init` to `do_basic_setup` interval includes several subsystems. Its reduction cannot be assigned entirely to SLUB.

The [new hook](../../../apple/kernel/vz-boot-seed.h) supplies 64 fresh host bytes through the [Linux bootloader randomness API](https://github.com/gregkh/linux/blob/v6.18.70/drivers/char/random.c#L965-L973) immediately before `random_init_early`. The shuffle stays enabled. Architecture setup and KASLR happen earlier. The hook makes no claim to seed that earlier step.

### Device reset and image handling

Three separate paired diagnostic boots measured the sum of three virtio PCI resets per boot with `ktime_get_ns`. Median summed waits fell from 5.411 to 0.336 ms. This experiment used `initcall_debug` and synchronous initramfs unpacking to isolate the wait. The prototype permitted up to four short waits. The [source patch](../../../apple/kernel/vz-boot.patch) uses only one 20–60 µs sleep request during early boot, followed by the original millisecond backoff. It still waits for zero status and synchronizes pending callbacks as in the [upstream driver](https://github.com/gregkh/linux/blob/v6.18.70/drivers/virtio/virtio_pci_modern.c#L552-L568). The first wait is a scheduling request, with no deadline on device completion.

The compact initramfs uses legacy LZ4 framing. Its size fell from 19,422,560 to 7,371,018 bytes. Additional Python modules retain their contents on the private read-only SquashFS layer. Bounded read hints precede the existing four-lane verification. Every block is still checked. The combined image verification time includes all of these changes.

The kernel probes use different clocks, builds and device scheduling from the SDK traces. They identify mechanisms. **Do not add these savings to one another or to the measured SDK improvement.**

## Measurement and isolation boundaries

- **Machine and builds.** Apple M4, 10 CPU cores, 24 GiB, macOS 27.2.1 build 26B131, arm64. Rust 1.98.0 release, Swift 6.4.4, GCC 15.2.0 for Linux 6.18.70 and LZ4 CLI 1.11.0. BoxLite 0.17.4 used libkrun and a [local OCI layout](../../../tests/apple_oci.py). The two runtimes have different kernels, device configurations and root filesystems. They offer different security contracts.
- **Cold scope.** Both services were running. Groups existed. The [harness](../../../tests/apple_boxlite.py) recorded an excluded single-use pair per run to populate image caches. No VM survived the warmup. Each command got a new exclusive VM, one vCPU, 512 MiB, networking disabled and no host share. Each AgentBox slot reserved 768 MiB. Two principals alternated Groups. Every measured generation was zero. Final live slots, reserved MiB and BoxLite boxes were zero. Package installation, image construction, first import, service startup and final harness directory removal are outside these clocks.
- **Command.** Both sides ran the same CPython 3.12.16 executable as UID 65534. The command exclusively created a file in `/tmp`, wrote and reread 128 KiB, verified every byte and returned matching Python version, executable digest, UID and payload digest. Every recorded probe matched, including warmups.
- **Timing.** Spawn covers `Group.spawn` or BoxLite create and start. Execution runs through command completion. Reclaim covers stop and the destruction receipt or BoxLite stop and remove. The harness checks VMM information outside timed phases. Trace collection also happens after execution and before reclamation. Only the separate batch measurements use a continuous wall clock.
- **Isolation checks.** The new kernel configuration differs from the old one only in the version suffix and `RD_LZ4`, `LZ4_DECOMPRESS` and `DECOMPRESS_LZ4`. [Build checks](../../../tools/build_apple_kernel.py) cover KASLR, allocator randomization and hardening, strict kernel W^X, zero initialization on allocation, CPU mitigations and virtio RNG. [The loader and trust boundary](../../../apple/README.md#faster-cold-boot-on-direct-vz) require verified artifacts and fresh boot entropy. A separate per-lease host seed, device input and guest challenge remain mandatory.
- **Failure tests.** [Admission tests](../../../tests/vz_boot_seed.py) rejected missing activation, a malformed boot tag, a missing RNG device and incompatible workers. [Tamper tests](../../../tests/template_pool.py) mutated the kernel, ramdisk and layer separately after pinning and exercised damaged restore state. No faulty VM was published. A separate two-principal pipeline with three dedicated VMs verified six resets, no replacements and zero final inventory. These acceptance tests supplied no timed sample.
- **Limits.** Direct VZ remains a `--dev` profile. macOS lacks Linux cgroup enforcement and equivalent VMM accounting. CPU intervals are recorded as unknown. The results do not establish production readiness, security equivalence, tail latency, sustained throughput or portability to other hardware. No long test or remote host was used.

## Verify without booting a VM

From the repository root, run the following with CPython 3.12. The [audit](verify.py) checks consistency across the eight trials, matches the historical guest and workload, validates timing boundaries and recomputes metrics from raw samples. The checksums detect accidental changes. They do not attest the machine or independently prove how the runs were performed.

```sh
dir=docs/evidence/apple-vz-startup
(cd "$dir" && shasum -a 256 -c SHA256SUMS)
python3.12 -B "$dir/verify.py"
```

All timing files retain their excluded warmups. Diagnostic kernel probes are archived as interval data. Rebuilding the documented profile reproduces the SDK and stage experiments. Repeating the kernel probes requires separate instrumentation at the boundaries above. The source build retains GCC latent entropy, so new kernel hashes may differ. Pin each local build independently.
