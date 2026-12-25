# Where can direct VZ still save time?

On this Apple M4, **managed GuardedHVF stayed ahead of direct VZ in every comparison**: all 24 cold pairs and all 24 batch pairs. One of six VZ trials led to a change. It moves unused Python sources out of the boot ramdisk and saves about **1.2 ms** of a 131 ms spawn. No VZ configuration tried here shortened the wait for the framework callback, which is roughly 85 ms.

[Build identities](builds.json) · [Earlier framework study](../apple-vz-framework/README.md) · [Rerun](#rerun)

## Cold start against GuardedHVF

[Run A](cold-ab.json) and [run B](cold-ba.json) hold one excluded pair and 12 measured pairs each. Run B reversed the starting order. Times are milliseconds. The difference is the median after subtracting within each pair.

| SDK interval | Direct VZ | GuardedHVF | VZ minus GuardedHVF | VZ faster |
| --- | ---: | ---: | ---: | ---: |
| Spawn | 131.58 | 101.62 | +29.38 | 0/24 |
| Execute | 21.96 | 22.25 | −0.37 | 13/24 |
| Spawn through command result | 153.77 | 123.51 | +29.63 | 0/24 |
| Reclaim | 5.20 | 5.60 | −0.40 | 22/24 |
| Full lifecycle | 158.76 | 129.09 | +29.13 | 0/24 |

The [same comparison with the original guest](original/) gave +29.75 ms for spawn and +29.39 ms through the first result. The kept change is too small to show between these two separate sessions.

## Complete short batches

One clock covers a batch from an empty host until the last VM is confirmed destroyed. It includes preparation, waiting, refill and teardown. No other backend runs inside a batch. Each width has four batches per backend, two in each order. Walls are medians of four.

| Strategy | Leases | Direct VZ ms | GuardedHVF ms | VZ faster | VMs per batch | Unused |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| New VM each time | 2 | 318.10 | 258.48 | 0/4 | 2 | 0 |
| | 4 | 633.35 | 522.59 | 0/4 | 4 | 0 |
| | 8 | 1275.53 | 1042.70 | 0/4 | 8 | 0 |
| Single-use pool | 2 | 598.76 | 541.54 | 0/4 | 3 | 1 |
| | 4 | 912.67 | 797.28 | 0/4 | 5 | 1 |
| | 8 | 1548.98 | 1309.78 | 0/4 | 9 | 1 |

From A's stop request to B's first correct result, the median of 44 handoffs was 158.80 ms for VZ and 130.42 ms for GuardedHVF with new VMs. The pool gave 157.75 and 129.01 ms.

**The pool had no hit in these batches.** The host starts a replacement after it destroys the previous VM, and each lease lasts about 25 ms. The next request therefore waits for nearly a whole boot. The pool batches also pay for one unused replacement and for closing the pool. That last part took about 258 ms on both sides because the supervisor polls the drain request every 250 ms. A pool helps when demand pauses between leases. These batches never pause.

### Same-trust snapshot cycle, VZ only

Managed GuardedHVF never restores a VM in the same process, so this table has no baseline. One VM serves the batch, with a verified reset between leases and a final teardown.

| Leases | Direct VZ ms | VMs | Verified resets |
| ---: | ---: | ---: | ---: |
| 2 | 549.40 | 1 | 1 |
| 4 | 941.74 | 1 | 3 |
| 8 | 1747.59 | 1 | 7 |

The median handoff was 198.57 ms. For this short command a snapshot cycle was slower than a new VM each time.

## One change at a time

Each trial changed one artifact and held the others fixed. A second set exchanged the roles of the two artifacts, because [two workers with the same code](trials/worker-same-code-ab.json) already differed by +0.91 ms with 9/24 wins. Values are candidate minus original over all pairs.

| Trial | Hypothesis | Spawn | Faster | First result | Decision |
| --- | --- | ---: | ---: | ---: | --- |
| Worker: `label` on macOS 27 | A named VM changes service setup | −0.16 | 25/48 | −0.51 | Dropped, no effect |
| Worker: minimum macOS 27 | Newer linkage selects a faster path | −0.61 | 31/48 | −0.78 | Dropped. One swapped process showed no gain, and it ends macOS 26 support |
| Daemon: [verify the kernel while the worker loads](patches/daemon-overlap.patch) | Overlap removes a serial wait | −1.11 | 32/48 | −0.73 | Dropped. One of four processes reversed, and it complicates admission |
| Guest: [sealed bytecode without a source check](patches/guest-bytecode.patch) | Imports skip a hash | +0.11 | 12/24 | −0.56 | No effect alone |
| Guest: [sources move to the read-only layer](patches/guest-sources.patch) | A smaller ramdisk unpacks sooner | −0.58 | 17/24 | +0.14 | Needs the bytecode change |
| **Guest: both** | | **−1.15** | **37/48** | −0.71 | **Kept.** All four processes improved |

In the direct order, the kept change won 18/24 pairs with a negative median in both processes. This meets the plan's rule for spawn. The first result won only 15/24 and does not.

Commands run as UID 65534 and cannot write or replace the standard library. The image seal covers the bytecode, sources and layer. The change applies only to `--vz-boot-seed` images. Rebuilding the unseeded Apple image gives the same digest with and without it. To roll back, stop admissions, drain the inventory, then select the previous guest digest from [builds.json](builds.json).

These were rejected in smaller rotated screens of 15 rounds. Raw samples were not kept, so treat the numbers as notes:

- Moving shared libraries to the layer saved 2.5 ms of spawn uncompressed and 6.6 ms compressed. The first command then lost 3.9 and 13.1 ms.
- Verifying with two or three readers, or with 1 MiB blocks, gave nothing beyond the overlap above.
- Linking the worker to 10 libraries in place of 23 left its process start at about 14 ms. System frameworks load the others anyway.

## Inside one launch

[Five launches](service.json) time the VZ call on one clock. Dispatch took 0.02 ms, the synchronous submission 0.26 ms, the wait for the callback **84.74 ms** and the Swift continuation 0.02 ms. Their sum matches the outer 85.04 ms. The service events in the same file overlay this interval and must not be added to it. The longest were the SkyLight connection at 17.7 ms and the window up to the first VZ XPC event at 34.6 ms.

[Twelve instrumented launches](timeline.json) used the original guest. The [daemon](patches/timeline-daemon.patch) and [worker](patches/timeline-worker.patch) marks are not part of the runtime.

| Milestone after the SDK request | Median ms |
| --- | ---: |
| Shim starts | 2.67 |
| Private ramdisk ready | 3.15 |
| Worker waits for admission | 8.97 |
| Image verified, worker admitted | 9.83 |
| VM configured | 14.94 |
| VZ callback | 98.42 |
| Guest ready and paused | 128.23 |
| `spawn` returns | 130.18 |
| First correct result | 152.07 |

The four verification lanes read 8.39, 5.22, 7.82 and 7.37 MB. They took 3.91, 2.93, 3.69 and 3.67 ms. A perfect split would save about 0.4 ms, so the lanes stay as they are.

## A promising pool change, tested separately

A [prototype](patches/daemon-refill-at-claim.patch) wakes the refill when a lease begins. In [one run](trials/pool-refill-at-claim.json) against [one run of the original](trials/pool-refill-original.json), eight leases took about 1440 ms in place of 1604 ms on VZ, and 1198 in place of 1381 ms on GuardedHVF. The two daemons ran in sequence, without alternation. The change affects admission on every platform, so it was left out of this study. A [later paired trial](../apple-pool-refill/README.md) led to its adoption.

## Limits

- One arm64 Mac with 10 cores and 24 GiB, macOS 27.2.1 build 26B131. The host was in normal use, with a load average near 5. Samples are short. They support no claim about long runs, tail latency or production readiness.
- Direct VZ runs in `--dev` mode. GuardedHVF uses `--hvf-managed`. Kernel, ramdisk and layer differ, so this compares two deployments and not two hypervisors.
- macOS has no cgroups here. Unknown CPU intervals remain unknown.
- No official run failed. The tools refused identical artifacts, mixed daemons and existing output files before any clock started.
- Not tested: Linux hosts, long runs, other Macs, the Containerization worker. No Swift source changed.

## Rerun

Build the seeded guest and the worker as described in the [Apple guide](../../../apple/README.md#compare-one-change-at-a-time). `python3.12 -B docs/evidence/apple-vz-next/verify.py` recomputes every table from the stored records without a VM. Check the files first with `shasum -a 256 -c SHA256SUMS` in this directory.
