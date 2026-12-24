# Apple Silicon microVM benchmarks

**AgentBox with GuardedHVF took 133.9 ms from cold spawn through destruction. BoxLite took 234.0 ms.** Those are medians of 12 matched pairs on one Apple M4. GuardedHVF finished sooner in every pair and reduced median elapsed time by 42.8%. Direct VZ also finished sooner in every pair in a separate comparison, though its startup was slower.

[AgentBox be9d93b](https://github.com/aeilot/AgentBox/tree/be9d93bb462449bc01bc92ebff02cfca54f7d4ee) · [GuardedHVF 3ff5779](https://github.com/aeilot/GuardedHVF/tree/3ff5779ae87df07ca8b27b1aa3870799e2067aa6) · [Build identities](builds.json) · [Checksums](SHA256SUMS) · [Run the suites](../../../apple/README.md#cold-starts-and-contiguous-short-batches)

## One exclusive VM per command

Each row links to a complete cold run. Values are medians in milliseconds, rounded to one decimal. Compute each pair's total before taking the median. The three phase medians need not add to the median total. Each backend has its own paired BoxLite measurements.

| Runtime | Spawn | Execute | Reclaim | Full lifecycle | Faster spawns | Faster lifecycles |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| [AgentBox + GuardedHVF](guarded/cold.json) | **106.5** | 21.1 | 5.7 | **133.9** | 12/12 | 12/12 |
| [BoxLite paired with GuardedHVF](guarded/cold.json) | 150.3 | 25.1 | 62.9 | 234.0 | 0/12 | 0/12 |
| [AgentBox + direct VZ](native-vz/cold.json) | 187.5 | 22.0 | 5.4 | **214.7** | 0/12 | 12/12 |
| [BoxLite paired with direct VZ](native-vz/cold.json) | **143.8** | 25.8 | 62.3 | 232.4 | 12/12 | 0/12 |

GuardedHVF reduced median spawn time by 29.2%. Direct VZ spent another 43.7 ms on startup compared with its control. Its shorter execution and teardown cut the full median by 7.6%. Neither comparison isolates the cost of the hypervisor alone.

## Sequential batches

Each cell shows **AgentBox / BoxLite** in milliseconds for a complete batch, averaged over two opposite orders. A lower value wins. Each backend ran the whole batch before the competitor started. The first boot and last teardown count. BoxLite created and removed a new Box on each lease in every row. Open a row for both raw orders.

| AgentBox policy | 2 leases | 4 leases | 8 leases |
| --- | ---: | ---: | ---: |
| [GuardedHVF, new VM each time](guarded/) | **265.8** / 456.3 | **523.5** / 942.9 | **1,054.9** / 1,888.7 |
| [GuardedHVF, snapshot cycle](guarded/) | **437.0** / 466.3 | **604.5** / 923.1 | **936.2** / 1,908.5 |
| [Direct VZ, new VM each time](native-vz/) | **430.9** / 471.6 | **862.1** / 943.2 | **1,731.1** / 1,864.9 |
| [Direct VZ, snapshot cycle](native-vz/) | 609.2 / **475.5** | 1,028.8 / **933.2** | **1,819.2** / 1,866.1 |

Each result had the same winner in both orders. With GuardedHVF, separate VMs finished sooner than rollback for two and four leases. Eight leases amortized template creation. Direct VZ's snapshot cycle remained slower than separate VZ machines at every tested length. Treat the 2.5% VZ snapshot margin over BoxLite at eight leases as inconclusive. This sample does not establish a universal break-even point.

**Isolation choices matter.** The GuardedHVF new-VM rows use [managed mode](../../apple-hvf.md), an exclusive VM destroyed after each lease. The direct VZ worker uses `--dev`. Both snapshot rows are opt-in development experiments in a single trust domain. Snapshot rollback keeps the same VMM process. Choose new VMs for independent workloads.

## Measurement contract

- **Host and builds.** Apple M4, 10 CPU cores, 24 GiB, arm64 macOS 27.2.1 build 26B131. GuardedHVF 0.1.0, QEMU 11.1.3 with HVF, direct Virtualization.framework, and BoxLite 0.17.4 with libkrun. Both AgentBox suites used the same release daemon, Rust PID 1, kernel, boot archive and read-only runtime layer. The direct Swift worker does not load Containerization. Earlier [Containerization runs](../apple-containerization/README.md), [VZ controls](../apple-vz/README.md) and [pre-extraction runs](../apple-cold/README.md) used different builds.
- **Workload.** One exclusive hardware VM at a time, 1 vCPU, 512 MiB guest RAM, no guest network and UID/GID 65534. AgentBox reserves 768 MiB per slot. The [identical Python probe](../../../tests/apple_boxlite.py) creates a file exclusively under `/tmp`, writes and rereads 128 KiB and checks every byte. Stale files fail the run. All 136 measured pairs and 26 excluded warmups produced one matching CPython 3.12.16 binary hash, UID and payload hash. The [BoxLite OCI layout](../../../tests/apple_oci.py) uses matching packages. Kernels, root filesystems, device stacks and control paths differ.
- **Cold scope.** Each trial starts with an excluded, recorded single-use pair to populate artifact caches. No live VM, ready inventory or memory template survives the warmup. The services are already running and the Groups exist. Package installation, image construction/import, service startup and final test-home deletion are excluded. Each cold run alternates which runtime goes first for its 12 pairs.
- **Phases.** AgentBox times `Group.spawn`, `Agent.run`, then `stop` through `wait_reclaimed`. BoxLite times `create` and `start`, `exec_sync`, then `stop` and `remove`. Cold totals sum those three intervals. The batch clock includes the SDK gaps between work items. The report subtracts only BoxLite's additional `info()` inspection from its batch clock. Both the raw clock and each inspection time are preserved. Final inventory checks and ledger replay happen after timing.
- **Ownership.** Two principals alternate Groups. Each `none` run verifies distinct slots. A `cycle` run starts empty, captures a clean baseline once, verifies each of the next N−1 resets and destroys the last generation. No background refill or preexisting template helps the first request. Across both suites 44 resets were verified. All 26 trials started and finished with zero live slots, zero reserved MiB and zero BoxLite boxes.
- **Limits.** macOS CPU billing intervals are recorded as unknown. These serial short tests quantify latency on one host. They do not establish tail latency, throughput, long-run reliability, a theoretical limit or security equivalence between implementations. A new build can have a different binary hash or installation identity. Always qualify and pin local inputs independently.

## Audit without running VMs

From the repository root, check all raw files and the build manifest. The [reporter](../../../tools/report_apple_bench.py) uses only the Python standard library. It verifies the order matrix, guest identity, paired output, lifecycle phases, template history, pins and final inventories.

```sh
dir=docs/evidence/apple-guarded
(cd "$dir" && shasum -a 256 -c SHA256SUMS)
python3.12 tools/report_apple_bench.py --suite "$dir"/guarded/*.json
python3.12 tools/report_apple_bench.py --suite "$dir"/native-vz/*.json
```

Files ending in `_ab` run AgentBox first. Files ending in `_ba` run BoxLite first. For example, see the eight-lease GuardedHVF cycle in [AB](guarded/cycle_8_ab.json) and [BA](guarded/cycle_8_ba.json), or the two-lease VZ cycle in [AB](native-vz/cycle_2_ab.json) and [BA](native-vz/cycle_2_ba.json).
