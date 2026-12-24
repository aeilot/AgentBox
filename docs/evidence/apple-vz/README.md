# When the Apple template pays for itself

> **Historical measurements.** These runs predate the standalone GuardedHVF launcher and the native Rust guest supervisor. See the [current paired short tests](../apple-guarded/README.md) for the matching builds and isolation settings.

**On this M4, AgentBox used 11.44% less total time than BoxLite for 24 sequential leases. An independent repeat saved 10.45%.** Both started and finished with zero VM inventory. The first lease paid for template creation and the last for destruction. BoxLite won the individual cold comparison and the four- and eight-lease batches.

This result applies to Groups allowed to share the provenance of a clean template. Each lease has an exclusive VM. The Apple backend remains experimental. See the [isolation assumptions and design](../../apple-vz-research.md) before choosing a policy.

## From empty inventory back to empty inventory

Each row is a separate paired run of 24 leases. Times are milliseconds. Totals sum every measured spawn, command and reclaim, including the slowest observations. The savings column uses the BoxLite total as denominator. Wins count individual paired cycles with a shorter AgentBox time.

| AgentBox profile and BoxLite operation | AgentBox total | BoxLite total | Less time | AgentBox median | BoxLite median | Wins |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| [Layered vs create](cycle-create.json) | 5,072.597 | 5,727.890 | 11.44% | 201.558 | 235.698 | 23/24 |
| [Layered vs create, repeat](cycle-create-repeat.json) | 5,085.354 | 5,678.723 | 10.45% | 200.029 | 234.801 | 22/24 |
| [Layered vs disk rollback](cycle-snapshot.json) | 5,042.215 | 5,971.560 | 15.56% | 199.302 | 240.867 | 23/24 |
| [Layered vs restored seed and clone](cycle-clone-restore.json) | 5,034.835 | 6,386.755 | 21.17% | 199.528 | 258.565 | 23/24 |
| [Diskless vs create](cycle-diskless.json) | 5,561.432 | 5,719.303 | 2.76% | 215.988 | 236.875 | 23/24 |

The first AgentBox cycle in the primary run took **606.493 ms**. It booted a VM, saved a tenant-free baseline, completed the command and verified the first reset. The next 22 cycles reused the slot. The last took **38.598 ms** through confirmed destruction. The ledger recorded generations 0 through 23, 23 verified resets and no quarantines. Group and pool reservations both finished at zero.

### What the next Group waits for

For every two adjacent leases on one runtime, the runner also measured one continuous interval from the start of A's stop to completion of B's first correct command. No inventory query or competing backend runs between them. This overlaps the totals above.

| Run | AgentBox median (ms) | BoxLite median (ms) | Faster AgentBox handoffs |
| --- | ---: | ---: | ---: |
| Layered vs create | 200.012 | 242.018 | 12/12 |
| Repeat | 199.829 | 235.157 | 11/12 |
| Disk rollback | 198.464 | 242.145 | 12/12 |
| Restored seed and clone | 198.936 | 263.509 | 12/12 |
| Diskless vs create | 215.406 | 239.081 | 11/12 |

### Shorter bursts

The [one-slot model](../../apple-vz-research.md#which-policy-wins) predicted a crossover at eight leases using the first run and seven using the repeat. We then ran three independent batches with new runtime homes and new templates. None reuse the prefix of a longer run.

| Leases | AgentBox total (ms) | BoxLite create total (ms) | Change in AgentBox time |
| ---: | ---: | ---: | ---: |
| [4](batch-4.json) | 1,032.416 | 956.049 | 7.99% more |
| [8](batch-8.json) | 1,999.903 | 1,893.018 | 5.65% more |
| [12](batch-12.json) | 2,678.746 | 2,892.178 | 7.38% less |

The fourth reclaim in the eight-lease batch took 294.559 ms. It stayed in the total. A median-based estimate cannot predict a particular burst. Use the actual lease count, retirement policy and observed variation when budgeting a slot.

## Cold and already prepared

These separate runs each contain 12 pairs. Each column reports its own median in milliseconds. The cycle column uses per-sample sums. The prepared run excluded a recorded 414.577 ms initial preparation and left one verified slot reserving 768 MiB. Both cold runs finished empty.

| Run | Spawn or claim | Execute | Reclaim | Cycle |
| --- | ---: | ---: | ---: | ---: |
| [AgentBox cold](cold.json) | 210.386 | 22.643 | 5.515 | 238.811 |
| BoxLite create | 142.554 | 24.721 | 63.920 | 231.587 |
| [AgentBox prepared](global.json) | 1.526 | 25.492 | 174.142 | 201.922 |
| BoxLite create | 146.527 | 26.486 | 61.517 | 233.202 |

AgentBox won 1 of 12 cold pairs and all 12 prepared pairs. The [earlier stock configuration](../apple-containerization/README.md) measured 410.07 ms cold and 248.11 ms prepared. Several components and system load changed between runs. The historical difference cannot identify the contribution of any single optimization.

## Where the time goes

The [diagnostic trace](trace.json) includes a first preparation, an excluded warmup and six measured resets. In the initial preparation the worker configured the machine in 5.973 ms. The framework start call took 87.824 ms, saving took 164.252 ms and sealing took 17.223 ms. Framework start completion precedes guest readiness.

| Reset operation | Median (ms), six measured resets |
| --- | ---: |
| Clone the state file on APFS | 0.146 |
| Verify the entire restore copy and runtime layer | 8.102 |
| Stop the previous machine, overlapping copy and verification | 4.219 |
| Remaining wait for stop acknowledgment | 0.014 |
| Load including console reattachment | 159.377 |
| Native VZ restore within load | 159.165 |
| Host port reattachment within load | 0.039 |
| Wait for the restored guest greeting | 1.455 |
| Entire reclaim receipt | 172.115 |

VZ restore took **92.14% of summed reclaim time**. After subtracting each native restore from its corresponding receipt the median remaining time was 13.480 ms. Nested and overlapping rows cannot be added. The measurement describes this 512 MiB machine and its public VZ restore path. It provides no hardware lower bound. The verified copy, port replacement, entropy refresh and lease checks remain enabled in every timed run.

## What BoxLite paid for

The baseline used BoxLite 0.17.4 and libkrun. Every completed batch checked that the runtime listed zero Boxes before and after measurement. The runner also checked each removal by ID. Downloaded images and filesystem caches can survive removal.

* **Create** used a new Box and a new VM for each lease. The measured path includes creation, start, execution, stop and removal.
* **Disk rollback** captured an online disk snapshot before the first tenant command, costing 94.320 ms within the first spawn. After each intermediate stop the runner restored the clean disk. Reattaching a new execution handle and restarting the Box count toward the next spawn. The median of 23 disk restores was 5.264 ms. The [BoxLite implementation](https://github.com/boxlite-ai/boxlite/blob/a5002debdb2d0a0ac82a0cb8117b24aef0128225/src/boxlite/src/litebox/snapshot_mgr.rs#L422-L465) replaces the writable disk with a copy-on-write child and recreates the guest root disk on restart. Comparing its disk operation alone with a full memory restore would omit the next boot.
* **Restored seed and clone** charged 205.263 ms for seed creation, startup and stop, 11.791 ms for its initial snapshot, and 7.692 ms for final seed removal. Each subsequent clone paid for seed rollback. The median rollback took 5.367 ms. After removing the Boxes, 24 additional QCOW2 files remained in the private runtime's base directory, totaling 6 MiB in file lengths. This is a point-in-time observation. The other completed paths had zero such files. The runner did not measure disk block reclamation.

### Two runs that did not finish

The [plain stopped-seed clone attempts](diagnostics/failed-clones.json) each printed a warmup and six complete pairs, then failed in the next two-lease turn at BoxLite start. The captured log lines report a virtio block configuration error and status `-22`. Neither attempt contributes to the timing tables.

We checked this path separately using a new temporary home, one stopped seed, one clone at a time and `qemu-img info --backing-chain --output=json` on the stopped disks. The [recorded chain](diagnostics/clone-chain.json) grew by one QCOW2 layer per clone. The first seven clones started. The eighth had nine QCOW2 layers over a raw base and failed to start. The [stopped-clone path](https://github.com/boxlite-ai/boxlite/blob/a5002debdb2d0a0ac82a0cb8117b24aef0128225/src/boxlite/src/litebox/clone_export.rs#L145-L183) [forks the source disk](https://github.com/boxlite-ai/boxlite/blob/a5002debdb2d0a0ac82a0cb8117b24aef0128225/src/boxlite/src/disk/base_disk.rs#L452-L483) each time. We could establish the growth and the failure point. The [libkrun error mapping](https://github.com/boxlite-ai/libkrun/blob/a66775ca9f93a2662031c366a6c5d7b9da0e3bc3/src/libkrun/src/lib.rs#L2702-L2709) does not identify a specific cause or prove a hard depth limit.

## Environment and controls

* One Apple M4 with 10 CPU cores and 24 GiB of RAM, arm64 macOS 27.2.1. One vCPU, 512 MiB guest RAM, UID and GID 65534, no guest network and one active tenant per VM. The host reserved 768 MiB per AgentBox slot. The VMM, kernel, guest filesystem and control path differ.
* The [paired runner](../../../tests/apple_boxlite.py) starts a temporary development daemon and two independent Groups. It alternates the first runtime per turn. Each runtime executes two adjacent leases per handoff turn, one lease per cold or prepared turn. All runs use one excluded warmup pair, including BoxLite's initial local OCI import. For empty-start runs the warmup uses a private throwaway VM. No prepared VM or memory snapshot survives that warmup.
* Each command uses the same Python 3.12.16 binary from the same Alpine packages. It exclusively creates a 128 KiB file under `/tmp`, reads it and verifies the payload digest. Both sides must return identical version, executable digest, UID and payload digest. The [BoxLite OCI build](../../../tests/apple_oci.py) uses the same standard library bytecode policy.
* Timed intervals use the SDK's monotonic clock boundaries. Setup of the daemon, runtime, credentials and Groups, metadata queries, ledger replay and deletion of the temporary homes lie outside them. AgentBox waits for the reclaim receipt. BoxLite waits for stop and any required rollback or removal. The reported totals sum the measured intervals, excluding time while the other runtime executes.
* Every final JSON records binary, image, command and runner hashes. The Git commit identifies the parent checkout. The local build includes these experimental changes. The layered kernel configuration SHA-256 starts with `f40fc9e2a368ba9e` and the diskless configuration with `9556aba1f063d43b`. Repacking each of the three guest profiles with the same local kernel produced identical files. A new kernel build can change its digest.

The layered profile adds a read-only virtio block device and symlinks for cold libraries. Use the diskless results for a policy that forbids this device. Template reuse is restricted to authorized Groups in one trust domain. The tests use the development daemon. macOS CPU usage intervals remain unknown. Ledger checks cover ownership and reservations. No physical memory return, long-run reliability, tail latency or hostile multi-tenant isolation claim follows from these short tests.

## Reproduction and checks

Follow the [Apple build and run instructions](../../../apple/README.md). To reproduce the shorter bursts, use `--mode cycle --handoff --rounds 4`, then 8 and 12 with fresh labels. The trace uses `--mode global --trace-vz --rounds 6`. Check the recorded data without needing a VM or the BoxLite package.

```sh
python3.12 tools/report_apple_bench.py docs/evidence/apple-vz/*.json
```

The [development runs](development/) retain prior measurements from before the binary-stream fix, including both diskless comparisons. The first diskless run included four unusually slow BoxLite cycles. The summaries above use the final guest and worker throughout. The diagnostic subdirectory holds incomplete observations outside the report glob.

The [AI Pipeline](../../../tests/pipeline.py) passed for two callers with three exclusive VMs per caller. Replacement used six distinct VMs. Snapshot reuse kept three original VMs and verified six resets. Both ledgers replayed through shutdown with zero slots and zero MiB reserved. The [lifecycle test](../../../tests/lifecycle.py) checked stream continuity during a daemon outage, delayed 2 MiB input, stale lease rejection and identity rotation. The [fault suite](../../../tests/faults.py) checked quarantine on corruption, interrupted admission, lease expiry, worker loss and partial-batch rollback. The [single-slot test](../../../tests/template_pool.py) exercised generation rollover, binary echo and rejection of same-length image changes. The [design notes](../../apple-vz-research.md#an-empty-read-during-a-lease) explain the binary-stream failure found and fixed before these final runs.
