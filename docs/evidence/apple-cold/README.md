# Apple Silicon cold starts and short batches

> **Historical measurements.** These runs predate the standalone GuardedHVF launcher and the native Rust guest supervisor. See the [current paired short tests](../apple-guarded/README.md) for the matching builds and isolation settings.

**On this M4, guarded HVF with the read-only layer started an exclusive VM in 116.1 ms at the median. BoxLite took 143.2 ms.** The full cold lifecycle took 144.2 vs 231.1 ms across 24 alternating pairs. AgentBox was faster in all 24 pairs on both measures.

For two or four leases, creating a separate VM each time finished sooner than creating a memory template. At eight leases, verified reuse finished sooner. Use it only where the trust policy explicitly permits sharing one VMM process over time. These measurements do not change the selected backend or enable a pool automatically.

The winning path uses [QEMU under a mandatory macOS process sandbox](../../apple-hvf.md). It is a separate development backend. The [VZ control](vz/cold.json) used the same layered guest and lost the single cold comparison. Sites that require Apple Containerization or Virtualization.framework should use the VZ rows.

## One new VM per request

Values are medians in milliseconds. AB denotes AgentBox and BL denotes BoxLite. Each row compares against the BoxLite samples taken alongside it. The lifecycle median uses each pair member's own sum of phases. Adding separately computed phase medians gives a different statistic.

| AgentBox profile | Spawn, AB / BL | Execute, AB / BL | Reclaim, AB / BL | Lifecycle, AB / BL | AB lifecycle wins |
| --- | ---: | ---: | ---: | ---: | ---: |
| Guarded HVF, [first](guarded/cold.json) and [repeat](guarded-repeat/cold.json) | 116.1 / 143.2 | 22.5 / 24.9 | 5.8 / 62.7 | **144.2 / 231.1** | 24/24 |
| Guarded HVF, [diskless](diskless/cold.json) | 129.3 / 144.8 | 22.2 / 25.6 | 6.0 / 61.4 | 157.7 / 232.5 | 11/12 |
| Apple Containerization, [VZ](vz/cold.json) | 209.9 / 144.6 | 22.3 / 25.5 | 5.5 / 59.7 | 237.6 / 232.8 | 4/12 |

The guarded layered profile reduced median spawn time by **18.9%** and median full lifecycle time by **37.6%**. Reclaim accounted for the largest absolute difference. Its two independent lifecycle medians were 145.5 and 143.8 ms. The diskless run includes a 260.3 ms AgentBox sample. All observations remain in the report.

## Full batches from zero inventory back to zero

Each entry is the mean of four wall-clock observations, two per order across two independent suites. Each suite used a new temporary daemon and BoxLite home for every trial. The savings compare sums of corresponding batch times. BoxLite creates, starts, stops and removes a separate Box at every step in both comparisons.

| Leases | AgentBox policy | AgentBox ms | BoxLite ms | Time saved | Faster batches |
| ---: | --- | ---: | ---: | ---: | ---: |
| 2 | New VM each time | **292.0** | 465.5 | 37.3% | 4/4 |
| 2 | Create and restore a template | 450.5 | 460.4 | 2.2% | 4/4 |
| 4 | New VM each time | **579.7** | 951.1 | 39.1% | 4/4 |
| 4 | Create and restore a template | 623.1 | 952.2 | 34.6% | 4/4 |
| 8 | New VM each time | 1159.2 | 1922.9 | 39.7% | 4/4 |
| 8 | Create and restore a template | **990.7** | 1868.4 | 47.0% | 4/4 |

The two-lease template advantage is small enough to treat as uncertain. During tuning, earlier builds lost this comparison. A first snapshot incurs a save, a seal and one restore for only one additional lease. The **new VM** policy avoids all three operations and provides a new VMM process for every lease. These trials do not locate the crossover between four and eight.

### Controls

Each cell compares AgentBox and its own paired BoxLite control in milliseconds, averaged over both backend orders. A slash separates the two times. A smaller time wins.

| Profile | Policy | 2 leases | 4 leases | 8 leases |
| --- | --- | ---: | ---: | ---: |
| [Guarded HVF, diskless](diskless/) | New VM | 317.4 / 472.0 | 637.5 / 942.4 | 1255.4 / 1872.4 |
| Guarded HVF, diskless | Template | 505.3 / 464.4 | 716.6 / 927.3 | 1138.5 / 1896.2 |
| [VZ, read-only layer](vz/) | New VM | 471.3 / 488.6 | 950.2 / 946.4 | 1912.6 / 1882.3 |
| VZ, read-only layer | Template | 632.3 / 472.1 | 1019.5 / 924.5 | 1822.7 / 1858.9 |

The diskless option retains a benefit for all three fresh-VM batches. Its two-lease template run lost both orders. VZ spent 10.3% more time for four template leases and saved 2.0% at eight. Treat the small differences around parity as inconclusive. The [earlier VZ study](../apple-vz/README.md) covers a longer batch, native restore time and alternate BoxLite disk policies.

## Timing boundaries and isolation

* Tested on one 10-core Apple M4, 24 GiB, arm64 macOS 27.2.1. The runs used BoxLite 0.17.4 with libkrun, QEMU 11.1.3 with HVF or Apple Containerization 0.61.0 with VZ. All 52 records share one local optimized daemon build and runner. The Git hash identifies the parent checkout. The exact binaries, guest artifacts, workload, BoxLite OCI manifest and guarded policy are identified by digest in the raw data.
* One exclusive hardware VM at a time, one vCPU, 512 MiB guest RAM, UID and GID 65534, no guest network. AgentBox reserves 768 MiB per slot. Both sides ran the identical CPython 3.12.16 binary and command. The probe exclusively creates a file under `/tmp`, writes and rereads 128 KiB, checks its contents and reports the interpreter and payload hashes. A leftover file fails the next command.
* **Cold** starts with no VM, ready slot or memory template. Each trial first runs a separate, unmeasured single-use pair to populate local artifact caches. Its timings are recorded under `warmups`. These tests exclude installing packages, pulling images, first OCI import, daemon and SDK startup, provisioning Groups and deleting the temporary cache. They measure VM cold starts on a running host. BoxLite uses its own kernel and root filesystem.
* **Batch** holds one backend for all leases, then runs the other. The reverse-order trial uses a new home. `ab` means AgentBox first and `ba` means BoxLite first. The clock starts before the first spawn and ends at the final removal or reclaim receipt. It includes SDK gaps, template creation, verification, all intermediate resets and final teardown. The report subtracts the time of the BoxLite-only `info()` audit from BoxLite's raw clock. Both values are recorded. Post-run inventory and ledger replay are outside the clock.
* `none` requires a distinct slot per lease. `cycle` alternates two Groups in one slot, verifies generations zero through N−1 and charges N−1 resets. The last lease reaches the cap and destroys the VM. No background refill or previously captured cross-slot template participates. The runner checks zero starting and final inventories, zero final reserved memory, matching outputs and no quarantines.
* The suites ran serially. They are short development runs with normal host activity. They do not establish tail latency, throughput, production isolation, a hardware limit or a long-duration reliability claim. The Mac ledger records unknown CPU intervals. Boot inputs and host software are trusted. Same-process rollback is restricted to an authorized trust domain.

## Reproduce and audit

Follow the [build and benchmark instructions](../../../apple/README.md#cold-starts-and-contiguous-short-batches). The [suite runner](../../../tests/apple_short.py) launches each [paired comparison](../../../tests/apple_boxlite.py) separately. To audit the saved records, use Python 3.12 from the repository root. Reading the records requires no VM or BoxLite installation.

```sh
dir=docs/evidence/apple-cold
python3.12 tools/report_apple_bench.py --suite "$dir"/guarded/*.json "$dir"/guarded-repeat/*.json
python3.12 tools/report_apple_bench.py --suite "$dir"/diskless/*.json
python3.12 tools/report_apple_bench.py --suite "$dir"/vz/*.json
```

The [validator](../../../tools/report_apple_bench.py) checks the trial matrix, paired order, probe, identities, charged phases, reset history and inventories. It pools the cold samples before computing medians. Example raw observations for the eight-lease cycle are available in [first AB](guarded/cycle_8_ab.json), [first BA](guarded/cycle_8_ba.json), [repeat AB](guarded-repeat/cycle_8_ab.json) and [repeat BA](guarded-repeat/cycle_8_ba.json).
