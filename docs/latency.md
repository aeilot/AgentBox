# Single-slot lifecycle measurements

## TL;DR

In this 20-sample KVM run per policy, a ready single-use VM took 3.66 ms to claim at the median and about a second to replenish.

The [Apple Silicon comparison](evidence/apple-guarded/README.md) starts every cold pair without a VM. On one M4, [GuardedHVF](apple-hvf.md) measured **106.5 ms to spawn** and **133.9 ms through destruction** at the median versus 150.3 and 234.0 ms for BoxLite across 12 paired observations. Direct VZ took 187.5 and 214.7 ms versus 143.8 and 232.4 ms in its own 12-pair run. These Mac measurements have different clocks, workloads and enforcement from the KVM pool experiment below.

The original [VZ study](evidence/apple-vz/README.md) measured 11.44% less total time than BoxLite over 24 sequential leases and 10.45% less in a repeat. VZ still trailed in the latest cold comparison. The Mac paths have different host isolation boundaries and lack the Linux enforcement used in the KVM test below.

## What a client waits for

Two Groups alternated on one physical slot. The client requested one exclusive Agent, ran Python, then stopped the Agent and waited for a terminal receipt.

```text
private     [ spawn including boot ][ command ][ revoke + destroy ]
single-use  [ wait for Ready ][ claim ][ command ][ revoke + destroy ]  → refill
snapshot    [ first Ready ][ claim ][ command ][ revoke + verified restore ]  → Ready
```

The warm runs required a *confirmed* ready slot before the timed spawn. The same-VM snapshot run used a single trust domain. [Raw observations and measured binary](evidence/1.1-aarch64-latency.json) · [Reproduction script](../tests/latency.py)

| Policy | Wait for Ready (ms) | Spawn (ms) | Command (ms) | Stop through receipt (ms) |
| --- | ---: | ---: | ---: | ---: |
| Private | Included in spawn | 945.01 / 1,022.26 | 142.50 / 163.54 | 182.78 / 260.68 |
| Single-use | 998.89 / 1,072.98 | 3.66 / 5.94 | 157.44 / 172.62 | 134.06 / 260.37 |
| Snapshot, experimental | 1,736.64 once | 3.79 / 4.54 | 155.94 / 175.66 | 688.97 / 766.47 |

Cells with two values show nearest-rank p50 / p95, the 10th and 19th ordered observations of 20. The snapshot host restored the original slot at each return. Its initial wait was a single observation. Do not add percentiles across columns.

A warm hit shortens the caller's wait when capacity is already ready. With a single slot, consecutive single-use requests also pay the wait for replacement. Automatic refill can overlap the explicit prewarm request. The readiness probe polls every 20 ms plus a status call.

## Resource cost and completion

| Policy | Completed / attempted | Physical instances destroyed | Sampled Group peak (MiB) | Settled leaf CPU seconds per success |
| --- | ---: | ---: | ---: | ---: |
| Private | 20 / 20 | 20 | 201.30 | 1.0310 |
| Single-use | 20 / 20 | 21 including final refill | 201.50 | 1.1454 |
| Snapshot | 20 / 20 | 1 after 20 verified resets | 306.66 | 0.7941 |

CPU includes the pool and Group portions of each slot through shutdown, divided by successes. It excludes the control cgroup and the outer hypervisor. Each Group peak is sampled while charged. The table takes the higher of the two Groups. The configured reservation remained 768 MiB for each policy.

The Python probe checked two clean paths, wrote 128 KiB at each and read the guest machine identity. Each policy returned 20 distinct identities. Audit replay checked slot IDs, generations, terminal counters, zero unknown CPU intervals and zero residual reservations. These checks cannot demonstrate complete physical memory erasure.

## Reproduce on a dedicated test host

Build the stock image and a release daemon using the [contributor instructions](../CONTRIBUTING.md). Run under a delegated cgroup as a non-root account with KVM access.

```sh
python3 -I deploy/delegated.py run python3 -u tests/latency.py \
  --daemon "$PWD/target/release/agentboxd" --rounds 20 --include-snapshot
```

Omit `--include-snapshot` to measure just private and single-use execution. The fixture uses a new state directory and daemon for each policy. The output includes one environment record and one JSON record per policy.

The 2026-12-23 run used AArch64 Linux 6.18.70-0-virt, QEMU 10.1.5 and nested KVM with four outer vCPUs and 4 GiB RAM. The guest used one vCPU and 512 MiB. No competing client requested admission.

This is a short sequential comparison with fixed ordering. It gives no estimate of p99, queue fairness under load, sustained throughput, physical-host performance or relative BoxLite speed. [Long-duration qualification](endurance.md) remains paused.
