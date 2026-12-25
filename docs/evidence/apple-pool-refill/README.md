# Refill a single-use pool when a lease starts

**Kept.** The host now prepares a replacement as soon as a single-use VM is leased, when it has spare capacity. Before, it waited for the periodic pass or for the end of the lease. Complete batches of short leases finished sooner in all 24 paired comparisons on one Apple M4.

Each batch goes from an empty host to an empty host, with a pool of one and two host slots. Medians of eight batches per daemon, in milliseconds. The paired column is new minus old.

| Leases in a row | New | Old | Paired | New faster |
| ---: | ---: | ---: | ---: | ---: |
| 2 | 579.7 | 600.6 | −20.5 | 8/8 |
| 4 | 849.4 | 919.3 | −67.8 | 8/8 |
| 8 | 1394.6 | 1557.5 | −160.7 | 8/8 |

- The handoff from one stop request to the next correct result fell from 159.6 to 135.3 ms.
- **Cost:** the command took 24.8 ms in place of 22.0 ms, because the replacement boots beside it.
- `reuse="none"` does not use this path. The new daemon was faster in 13 of 24 pairs, with no consistent difference.
- With these 25 ms commands the pool still had no warm hit. A whole batch remained slower than with `reuse="none"` (1279.3 ms for eight leases). That time includes stocking the pool, one unused replacement and up to 250 ms for the final drain.

GuardedHVF benefits too. These figures come from separate runs of each daemon, two per daemon, so they are less exact than the pairs above.

| Eight leases | New | Old |
| --- | ---: | ---: |
| GuardedHVF | 1190.8 | 1327.2 |
| VZ | 1422.0 | 1557.7 |

## What changed

After a batch from a single-use pool commits, [admission](../../../src/bin/agentboxd/admission.rs) wakes the supervisor. The supervisor then runs its usual pass, and remains the only source of automatic refills.

- Capacity, memory and disk checks, startup backoff, the preparation limit and the priority of queued requests are unchanged.
- The replacement has its own reservation. A host without a free slot still waits for confirmed teardown.
- Snapshot pools keep their previous timing. Their VM normally returns after its reset.
- A replacement can now occupy the host for longer during a lease. The configured limits do not change.

The [refill test](../../../tests/refill.py) checks both a host with spare capacity and a full one. On the old daemon the replacement came up to 249 ms after the claim. On the new one it came within 3 ms.

To roll back, drain the pool and install the previous daemon. There is no ledger or protocol change.

## Method

Both daemons were built with the same toolchain and profile, and shared the worker, guest and policy settings. Each of the four paired runs per strategy started its own services. Two runs reversed the order, and two exchanged the roles of the daemons. The report rejects a control that differs in anything except the daemon.

Pool, contention, pipeline, fault, job and recovery suites passed on real VZ VMs with the new daemon. The refill test also passed on GuardedHVF.

**Not tested:** Linux, long runs, other Macs, pools larger than one in the timed batches, and commands long enough for a warm hit. The change applies to Linux hosts as well. These short samples support no claim about tail latency or production readiness.

```sh
python3.12 -B docs/evidence/apple-pool-refill/verify.py
(cd docs/evidence/apple-pool-refill && shasum -a 256 -c SHA256SUMS)
```
