# What happens during a direct VZ cold start?

On this Apple M4, **managed GuardedHVF reached a usable VM first in all 24 measured pairs**. The median within-pair difference was **29.08 ms**. In separate traces, nearly all of the 86.87 ms around the Swift start operation elapsed between the synchronous return and the callback. Three long intervals in a separate service trace occurred before the first matching VZ XPC event. Changing the guest helped little in that part of startup.

[Reproduce the tests](../../../apple/README.md#compare-direct-vz-with-guardedhvf) · [Source and image pins](builds.json) · [Earlier BoxLite comparison](../apple-vz-startup/README.md) · [GuardedHVF deployment policy](../../apple-hvf.md)

## Measured cold paths

[Run A](cold-ab.json) and [run B](cold-ba.json) each contain one excluded pair followed by 12 sequential pairs. Each run alternated the first backend. Run B reversed the starting order. Trace collection was off. Times are milliseconds. The two backend columns are independent medians. The difference column takes the median **after subtracting within each pair**. Each lifecycle is the sum of the three timed phases of one VM.

| SDK interval | Direct VZ | GuardedHVF | VZ minus GuardedHVF | VZ faster |
| --- | ---: | ---: | ---: | ---: |
| Spawn | 130.77 | 101.79 | +29.08 | 0/24 |
| Execute | 20.95 | 21.40 | −0.18 | 13/24 |
| Spawn through command result | 151.81 | 123.39 | +28.64 | 0/24 |
| Reclaim | 5.29 | 5.66 | −0.34 | 23/24 |
| Full lifecycle | 157.11 | 129.06 | +28.12 | 0/24 |

The spawn gap ranged from 26.49 to 32.59 ms. Its median was 28.96 ms when VZ ran first and 29.25 ms when GuardedHVF ran first. The first excluded VZ spawn took 189.48 ms in A and 132.31 ms in B. This study measures fresh VMs on a running service with local image caches. It excludes service installation, daemon startup, the host's first image access and Group creation.

- **Host and code.** One arm64 Mac, 10 cores, 24 GiB, macOS 27.2.1 build 26B131. Both sides used the same release daemon and [SDK harness](../../../tests/apple_cold.py) with separate private service state. Each side alternated two principals and Groups. The [workload](../../../tests/apple_measure.py) used the same CPython 3.12.16 executable as UID 65534. It exclusively created a file, wrote and reread 128 KiB, verified every byte and returned the same executable and payload hashes in every sample and warmup.
- **One VM per command.** Exclusive microVM, one vCPU, 512 MiB guest RAM, 768 MiB reservation, network disabled, no directory share. No boot before the request, pool, restore or standby slot. `Group.spawn` includes guest verification. Execution includes reading the result. Reclaim includes stop and the destruction receipt. Inventory and audit reads are outside timed phases. Every slot was unique at generation zero. Every run finished with zero live slots, reservations and resets.
- **Deployment differences.** Direct VZ uses the native Swift worker in `--dev` mode and the dedicated LZ4 guest with fresh boot entropy. GuardedHVF uses `--hvf-managed` with the pinned launcher, QEMU 11.1.3, `seatbelt-v1` probes and the prior gzip guest. The kernel, ramdisk and runtime layer differ across backends. This compares two runnable configurations. It cannot isolate hypervisor cost or establish equivalent security. Neither Mac path has Linux cgroups. Missing CPU accounting intervals remain explicitly unknown.
- **Identical guest control.** Four separate [traced pairs](common-guest.json) used the exact same earlier GuardedHVF kernel, ramdisk and layer on both backends. Median spawn was 191.53 ms for VZ and 107.17 ms for GuardedHVF. Mean VZ framework start was 87.25 ms, with 82.50 ms left in the outer ready interval after configuration and start. This guest predates the [early Linux boot changes](../apple-vz-startup/README.md#early-randomness). Its readiness time is a poor estimate for the new VZ guest.

## The 86.5 ms interval

A [separate six-pair trace](trace.json) reproduced the earlier 86.5 ms. The [Swift worker](../../../apple/Sources/AgentBoxApple/Worker.swift) times the VM queue, synchronous call and continuation separately. These are nested inside `FrameworkStart`. The [reporter](../../../tools/report_apple_bench.py) subtracts them once. The callback marks a successful [VZ start](https://developer.apple.com/documentation/virtualization/vzvirtualmachine/start%28completionhandler%3A%29). AgentBox still waits for the guest, validates the lease and pauses the VM.

| VZ spawn component | Mean ms |
| --- | ---: |
| Worker verification and launch | 1.426 |
| Image verification | 5.629 |
| Read-only disk attachment | 4.971 |
| Other configuration | 0.693 |
| **FrameworkStart** | **86.869** |
| Remaining ready interval | 32.110 |
| Guest proof and pause | 0.421 |
| SDK, service and other residual | 4.647 |
| **Total** | **136.767** |

| Inside FrameworkStart | Mean ms |
| --- | ---: |
| Dispatch to VM queue | 0.0188 |
| Synchronous submission | 0.5475 |
| Synchronous return to callback, by subtraction | **86.2842** |
| Callback to Swift continuation | 0.0185 |

The wait accounts for 99.33% of this interval. Even removing queue and continuation latency entirely would recover under 0.04 ms at these means. The other 49.90 ms of spawn includes host work as well as guest boot. The trace includes a 206.29 ms GuardedHVF spawn with 112.99 ms in launch. All diagnostic observations, including this one, stay separate from the untraced comparison.

## Where the service spends time

The [service probe](../../../tests/vz_service.py) compiles a disposable signed worker. It timestamps the call and callback with `mach_continuous_time`. For each launch it requires one new VZ service for this user. After teardown it filters the unified log by service and observed process IDs, intersects with each call window and [rejects ambiguous or incomplete sequences](../../../tools/report_vz_service.py). It records relative milliseconds only. The tool needs log access and recognizable event formats on the local OS build. It leaves production logging unchanged.

These [five separate launches](markers.json) averaged **83.39 ms** from call to callback. They ran without a tenant command. One additional launch is retained as a warmup. Elapsed time starts immediately before the VZ call. The right column measures the interval since the previous row.

| Event in the VZ service, ending at the worker callback | Mean elapsed ms | Mean interval ms |
| --- | ---: | ---: |
| LaunchServices check-in | 7.76 | 7.76 |
| Check-in completed | 10.14 | 2.38 |
| TCC send | 11.10 | 0.95 |
| TCC synchronous reply | 18.85 | **7.75** |
| SkyLight server port | 19.15 | 0.31 |
| SkyLight new connection | 37.08 | **17.92** |
| Sandbox compilation marker | 40.02 | 2.95 |
| First matching VZ XPC event | 75.03 | **35.01** |
| Second matching VZ XPC event | 77.28 | 2.25 |
| Worker callback | 83.39 | 6.10 |

**These events bound intervals.** They do not give exclusive function times or prove that any particular instruction blocks startup. The first XPC event here means the first matching service name in this process within the call window. Other IPC may occur earlier. The 83.39 ms service clock and the 86.87 ms worker trace come from different runs. Their difference cannot be attributed to Swift overhead.

### CPU work and waiting

A separate [four-start diagnostic](cpu.json) used the preceding seeded kernel. A disposable local sampler read per-process resource counters with Darwin `proc_pid_rusage` from an unstable, private header. Only the experiment used this interface. No runtime or checked-in probe relies on it. Sampling requested 650 µs between readings. Nearest counter samples were within 0.40 ms of the log markers. The service process start timestamp averaged 0.32 ms after the call.

| Window | Wall ms | Service CPU ms | Million instructions |
| --- | ---: | ---: | ---: |
| TCC send to reply | 7.83 | 0.12 | 1.0 |
| SkyLight server port to connection | 17.21 | 0.82 | 5.8 |
| Sandbox compilation marker to first matching XPC event | **35.55** | **35.22** | **595.2** |
| First matching XPC event to callback | 8.62 | 6.05 | 44.4 |

The first two windows show little CPU consumption in this process. They may include scheduling and work elsewhere. The third looks CPU intensive. A separate local `sample` capture included five stack observations under `sandbox_compile_file`. That corroborates compiler activity without quantifying how much of the entire window belongs to it. Only relative data are archived. Raw stacks, log messages and process identities stay out of the repository.

The three largest windows in the five-start trace together span 60.68 ms. Only 8.35 ms remained after the first matching XPC event. Closing the observed 29.08 ms paired gap entirely inside `FrameworkStart` would require removing roughly one third of it. This is a sizing exercise across runs. It establishes no hard lower bound. The runtime retains normal macOS service launch and sandbox enforcement.

## Does Linux run during those 86 ms?

A [guest clock experiment](clocks.json) measured the relationship directly on an [instrumented Linux 6.18.70 build](../apple-vz-startup/boot-probes.json). The arm64 `primary_entry` marker read the virtual counter. A diagnostic PID 1 read the same counter and answered 12 timestamp exchanges on the private virtio port. With the ticks converted at 24 MHz, each exchange bounds the host offset between host send minus guest stamp and host receive minus guest stamp. We intersected these intervals and used the midpoint. This assumes a stable clock rate during a short uninterrupted boot.

Across five measured boots the marker preceded the callback by **0.292 ms** at the median, ranging from 0.271 to 0.377 ms. The largest offset half-width was 0.027 ms. That is a bound on alignment for this instrumented build only. It places almost all observed Linux initialization after the callback.

The remaining shapes used the prior seeded kernel with a diagnostic PID 1. Each had one warmup followed by five measurements. No shape accepted tenant work. The last one stopped after the callback. All columns below are independent medians.

| Shape | Configure ms | Call to callback ms | Callback to PID 1 ms |
| --- | ---: | ---: | ---: |
| 7.38 MB ramdisk, layer, console | 5.33 | 87.51 | 30.34 |
| 0.35 MB stub, layer, console | 5.42 | 87.50 | 20.22 |
| Stub and console | 0.58 | 87.31 | 19.66 |
| Stub without layer or console | 0.59 | 85.98 | Unavailable |

Removing the layer mostly changed configuration. The tiny ramdisk mostly changed Linux time. Neither is a substitute for a working guest.

### Final milliseconds before the callback

[Four starts per shape](tail.json) used a separate 150 µs requested sampling interval. The LZ4 and gzip level 0 variants expanded to the same 17,093,540-byte diagnostic newc archive. The disk and worker matched. The figures below are means. Footprint refers to the VZ service near callback, independent of the 768 MiB slot reservation.

| Diagnostic shape | Call to callback ms | Second XPC event to callback ms | Footprint MiB | Callback to PID 1 ms |
| --- | ---: | ---: | ---: | ---: |
| LZ4, 7,377,216 bytes | 85.57 | 6.28 | 38.70 | 29.98 |
| gzip level 0, 17,094,868 bytes | 86.76 | 7.12 | 47.95 | 27.14 |
| Stub with layer | 84.56 | 5.61 | 31.93 | 20.69 |
| Stub without layer or console | 86.89 | 5.39 | 31.80 | Unavailable |

The larger input added 0.84 ms between the second XPC event and the callback, with less work left before PID 1. The footprint increase is consistent with guest image setup by the [Linux boot loader](https://developer.apple.com/documentation/virtualization/vzlinuxbootloader). The `growth` field marks the first reading at least 2 MiB above the reading nearest the second XPC event. It cannot locate the exact beginning of a copy or attribute all faults to the ramdisk.

## What changed in AgentBox

The [seeded VZ configuration](../../../apple/kernel/configure.sh) drops unused platform and legacy device support and dynamic debug. The [complete configuration delta](builds.json) lists 22 removed options. The trade-off is fewer debug controls and narrower hardware support in this opt-in guest. The [builder](../../../tools/build_apple_kernel.py) now explicitly checks the VM generation driver alongside existing hardening and entropy checks. The Image shrank from 12,462,592 to 12,014,080 bytes, a 3.6% reduction. Rebuild and pin a new digest before deploying this profile on a test host.

The [first](kernel-ab.json) and [reverse](kernel-ba.json) kernel comparisons held the worker, LZ4 ramdisk and runtime layer constant. The control uses the [prior seeded image](../apple-vz-startup/cold-ab.json). Across 12 untraced pairs, median spawn was 137.22 ms for the smaller kernel and 136.33 ms for the control. Within-pair median change was −0.27 ms, with 7 wins out of 12. Full lifecycle change was −0.32 ms, with 8 wins. In [six separate traced pairs](kernel-trace.json), mean residual ready time fell from 33.19 to 31.86 ms while the start interval rose from 86.85 to 88.70 ms. **There is no reliable end-to-end speedup from this change.** The decision to keep it rests on reducing guest size and unused code.

[Exploratory trials](pilots.json) informed three other decisions. These small, instrumented or prototype runs have no weight in the headline numbers.

- Keeping a worker alive and restarting or recreating a stripped-down VM still took 78–88 ms per subsequent framework start. Each sequence had four start/stop cycles and fresh boot records. No VM crossed a tenant boundary. A user-initiated activity changed median lifecycle by under 0.1 ms over eight iterations. Synchronous dispatch and default platform selection showed no compelling benefit.
- Faster LZ4 packing of the same payload increased the ramdisk from 7.37 to 17.15 MB. Against the same trimmed kernel, median residual ready time fell from 29.31 to 27.56 ms, but verification grew from 5.61 to 9.60 ms. The smaller verified input stays in use.
- Optimizing the kernel for size added over 1 ms to median command execution in each of two six-iteration pilots. The selected guest retains the performance build and the IP stack.

### Failure handling

A fault injection removed the entire boot record from the private file. Previously VZ could report success while Linux failed before readiness. The reservation remained charged until the readiness timeout. The [native worker](../../../apple/Native/Native.swift) now checks the unlinked descriptor's owner, permissions, device, inode and exact length before constructing the VM and again before truncation. Linux still validates the record contents. A local prewarm probe observed quarantine and zero reservation by 22.14 and 22.28 seconds previously and by 0.12 and 0.24 seconds after the fix. Those are single polling observations, without a timing guarantee. Neither attempt published a VM. The fixed path never entered `FrameworkStart`.

[Negative admission checks](../../../tests/vz_boot_seed.py) covered missing activation, missing record, malformed tag, absent RNG and an incompatible worker. [Pool and tamper tests](../../../tests/template_pool.py) exercised the separate development pool, unprivileged execution, read-only layer, disabled networking and damaged inputs. A separate [AI Pipeline test](../../../tests/pipeline.py) used six distinct single-use VMs under replacement and three dedicated VMs with six verified resets under snapshot reuse. Both ledgers ended empty. These checks supplied no benchmark samples. No long-duration, remote or Linux-host test was run.

## Verify the archive

Run in the AgentBox root with CPython 3.12. The [verifier](verify.py) checks sample compatibility, the common probe, order, inventories, prior guest and launcher identities, clock relationships and controls. It recomputes the tables. Checksums detect accidental changes and cannot independently attest execution.

```sh
dir=docs/evidence/apple-vz-framework
(cd "$dir" && shasum -a 256 -c SHA256SUMS)
python3.12 -B "$dir/verify.py"
```

The [reproduction guide](../../../apple/README.md#compare-direct-vz-with-guardedhvf) covers paired SDK, nested worker and service marker runs. Additional CPU counters, device variants, entry clocks and pilots are archived diagnostic observations. Repeating them requires separate local instrumentation. Rebuilds may have different digests, including from GCC latent entropy. The source pins in `builds.json` identify the measured SDK and marker harnesses. The results describe one Mac and give no sustained-load, tail-latency or production-isolation guarantee.
