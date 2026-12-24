# AgentBox Apple worker vs BoxLite 0.17.4

> **Historical measurements.** These runs predate the standalone GuardedHVF launcher and the native Rust guest supervisor. See the [current paired short tests](../apple-guarded/README.md) for the matching builds and isolation settings.

The cold lifecycle favored BoxLite. The single-slot template cycle was close, with AgentBox faster in 5 of 12 pairs. Single-use prewarming shortened foreground latency but replenishment took longer than a BoxLite cold cycle.

One Apple Silicon Mac running macOS 27.2.1, one exclusive VM at a time per runtime, one vCPU, 512 MiB guest memory, network disabled, UID 65534. AgentBox used a development daemon with a 768 MiB slot reservation. BoxLite reported libkrun. Both used cached local images built from the same Alpine packages with checked-hash bytecode. Each command ran Python 3.12.16, exclusively created a 128 KiB file in /tmp, read it back and checked its hash. The runner compared the Python binary hash, UID, version and payload hash across each pair. Kernel, filesystem and control path differ.

Each row reports medians in milliseconds across 12 sequential alternating pairs after one excluded pair. Cycle is the median of each sample's summed intervals. It excludes setup, inventory checks, and any replacement wait. Each linked file includes the warm-up, environment, hashes and raw observations.

| Paired run | Runtime | Spawn or claim | Execute | Reclaim | Cycle |
| --- | --- | ---: | ---: | ---: | ---: |
| [Cold](none.json) | AgentBox | 381.83 | 23.11 | 5.44 | 410.07 |
| Cold | BoxLite | 144.83 | 26.45 | 58.98 | 230.40 |
| [Single-use warm](fresh.json) | AgentBox | 1.75 | 26.97 | 5.52 | 34.43 |
| Single-use comparison | BoxLite cold | 158.26 | 27.97 | 59.33 | 244.54 |
| [Template warm](global.json) | AgentBox | 1.65 | 27.11 | 218.35 | 248.11 |
| Template comparison | BoxLite cold | 160.45 | 28.93 | 58.58 | 246.10 |

- AgentBox measures spawn, run, then stop through the reclaim receipt. A single-use receipt confirms retirement. The initial warm preparation took 361.93 ms. After retirement it took another 447.59 ms median to observe replacement readiness including polling. The 34.43 ms figure cannot predict sustained single-slot throughput.
- The template run spent 707.10 ms preparing its first VM. Every measured reclaim includes restoring and verifying readiness. Two Groups alternated on one slot with consecutive generations. No reset was substituted with destruction.
- BoxLite measures create plus start, exec_sync, then stop plus removal. The runner separately verifies the VM configuration and removal. BoxLite starts a new VM each round. To compare already available VMs, exclude BoxLite startup and count AgentBox claim plus execution. In the template run this gives 29.45 ms for AgentBox and 28.93 ms for BoxLite. This is a phase comparison, not a BoxLite warm-pool implementation.
- The APIs report lifecycle completion. Host physical memory release was not measured. No endurance, concurrency or tail-latency claims follow from this sample. The base commit in the JSON identifies the parent checkout. Binary hashes identify the local builds.

## Recalculate the original timings

These three files predate the inventory, generation and isolation fields in the current report format. Use the following command from the repository root to check the paired probe outputs and recalculate medians. The report labels its scope `timings_only`. The original records cannot independently verify the isolation or settlement claims. The strict suite validator rejects this format.

```sh
python3.12 tools/report_apple_bench.py --archive-timings docs/evidence/apple-containerization/*.json
```

[Run a current comparison](../../../apple/README.md#same-host-short-benchmark)
