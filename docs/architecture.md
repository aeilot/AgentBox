# AgentBox runtime architecture

## TL;DR

The application owns a Group, requests execution through Agents and selects the boundary each task needs. The host grants time-limited access to physical capacity. Ending that access leaves the Group and its committed data intact.

[中文设计文档](runtime.md) · [API examples](1.1.md) · [Operation and recovery](guide.md#host-operations) · [Deployment limits](../SECURITY.md)

![Planner and coder share a VM while the tester uses its own. A third VM sits in host inventory.](architecture.svg)

The [mixed example](../examples/mixed_group.py) makes the distinction observable. The planner writes a file and the coder reads it. The tester can see only the bytes the application forwards. The Group reports three active Agents and two leased VMs. Once the last Agent exits, the project still holds a verified total of 60 and its compute reservation is zero. The [AI Pipeline](ai-pipeline.md) needs three exclusive roles, so that batch must acquire all three VMs before any role starts.

The Linux 1.1 deployment uses QEMU/KVM with cgroup v2. On Apple Silicon the same Group and lease model can drive [GuardedHVF](apple-hvf.md#what-gets-approved) or a [VZ worker](../apple/README.md). The former uses a separate launcher with a versioned admission protocol. The latter uses a signed Swift process. The host keeps its reservation while each worker starts or retires, regardless of the accelerator. The [Mac evidence](evidence/apple-guarded/README.md) reports latency separately from Linux resource enforcement.

## Ownership and lifetimes

| Object | Who owns it | What ends it |
| --- | --- | --- |
| Group | A principal has a stable ID for the project, its configuration, budget and published data | Explicit deletion after the applicable cleanup checks |
| Agent | One Group owns each execution handle | Stop, expiry, revocation or loss of the underlying lease. An old name does not recover an old handle |
| Sandbox | The host owns a physical execution boundary and its current generation | Confirmed destruction. Only an eligible verified reset can make a previously leased VM available again |
| Lease | One Group holds time-limited authority over one generation of a Sandbox | Confirmed revocation. Members of a shared lease can leave separately |
| Session | A Group, issuing credential and thread identify a retained private environment | Discard, eviction, expiry or loss. Reacquisition rotates the handle and keeps the original cutoff |
| Daemon | One writer coordinates a host state directory | Restart triggers reconciliation. Active data streams have their own process lifetime |

A Group is the user-facing unit of resource management. An application can reopen it by ID with an authorized client. It never owns a QEMU process, cgroup, pool slot or scheduler. The [ledger schema](../src/bin/agentboxd/schema.sql) records the physical lease in `agents`, logical members in `shared_members` and parked state in `retained`.

## Isolation, retention and reuse

In 1.1 every physical Sandbox runs in a QEMU/KVM VM on Linux. Isolation, simultaneous sharing and reuse after a lease are separate decisions. The daemon [matches approved profiles](../src/bin/agentboxd/catalog.rs), [validates combinations](../src/bin/agentboxd/validate.rs) and checks the credential before granting a lease. An unavailable explicit requirement fails.

| Request | Execution boundary | Scheduling consequence |
| --- | --- | --- |
| Default exclusive MicroVM | One Agent per guest kernel | New private VM. An eligible profile can explicitly request the global pool |
| `isolation="shared"` | Up to eight cooperating Agents under the same Group and credential share one UID, filesystem, process space and cutoff | One private VM reservation until the last member leaves. Each command uses a separate stream |
| `container` or `gvisor` | An approved image launches runc or runsc **inside** the private VM | Additional private boundary. Requires the matching offline profile |
| `auto` | Resolve a compatible approved profile while preserving the caller's constraints | Never grants sharing or networking implicitly |
| Retain a session | The same user can continue working with live processes and temporary files between calls | The VM remains private and charged to that Group while parked |
| Network, browser or desktop | A dedicated private environment with the configured capability | Excluded from cross-Group inventory. Named service routes require separate authorization |

Private execution and a never-leased, prebooted VM both end in destruction. Only the experimental snapshot policy permits another Group to use the same physical VM. It requires one trust domain, an operator opt-in, a matching credential grant and caller consent.

## Control plane and execution processes

```text
local application ── Unix socket ── agentboxd ── SQLite decisions and audit
                                        │
                             authorized stream handoff
                                        │
control cgroup    independent guard ────┼── deadline and revocation
                                        │
fixed VM cgroup              per-VM shim ── private QMP ── QEMU/KVM
                                        └── virtio-serial ── guest supervisor
                                                                 └── workload
```

The [control plane](../src/bin/agentboxd/api.rs) authenticates, admits batches, records decisions and passes authorized connections to the [shim](../src/bin/agentboxd/shim.rs). The shim owns the live channels, enforces deadlines and reports completion. The separate [guard](../src/bin/agentboxd/guard.rs) can terminate the VM cgroup if the shim disappears or authority expires. Restarting only the daemon allows established streams to continue. Stopping the entire systemd service is a different operation and ends execution.

An optional [remote gateway](1.1.md#run-a-scoped-remote-command) accepts a small set of application operations over mutually authenticated TLS. The daemon socket remains local. A Guest's approved byte channels, an operator's image downloads and application access to the gateway are authorized separately.

## Admission and accounting

[Admission](../src/bin/agentboxd/admission.rs) considers the first queued request per Group. There are at most eight queued batches per Group. When one batch lacks sufficient matches, other eligible Groups can still use their matching inventory. The primary shape can be replenished automatically. Prewarm other shapes explicitly.

Each slot consumes one physical reservation from preparation through confirmed destruction. Let `C(i)` be its pair of vCPUs and reserved host MiB. The primary pair is `(1, 768)` for a 512 MiB Guest. The host enforces these constraints independently.

```text
reserved = sum C(i) for all slots still held
         = host inventory charge + sum of Group charges

slots held                 <= host slot limit
reserved.vcpus             <= host vCPU limit
reserved.memory            <= host memory limit
Group vCPUs + hold + batch <= Group CPU budget
Group memory + batch       <= Group memory budget
```

The hold keeps a released vCPU share unavailable to the same Group for one 100 ms period. It prevents immediate reuse of a period's budget. Physical cgroups remain fixed across handoffs. CPU weight, burst and memory protection are applied to the leaf and checked before a handoff. Memory pressure can stop refills, retire idle inventory and evict parked sessions. See [resource controls](1.1.md#manage-group-cpu-and-memory) for limitations.

### A three-slot handoff

![A and B use three VMs in turn with either replacement or verified reset.](pool-handoff.svg)

This example uses the same-trust snapshot path. Every cell measures reserved **vCPUs / MiB**. Live memory usage is reported separately.

| Transition | Host inventory | Group A | Group B | Total |
| --- | ---: | ---: | ---: | ---: |
| Three ready VMs | 3 / 2304 | 0 | 0 | 3 / 2304 |
| A binds the full batch | 0 | 3 / 2304 | 0 | 3 / 2304 |
| Two revocations confirmed, one pending | 2 / 1536 | 1 / 768 | 0 | 3 / 2304 |
| A fully revoked, reset in progress | 3 / 2304 | 0 | 0 | 3 / 2304 |
| All three verified and bound to B | 0 | 0 | 3 / 2304 | 3 / 2304 |
| All three destroyed and confirmed | 0 | 0 | 0 | 0 |

The Group pays from binding through confirmed revocation. The host accounts for preparation and reset. Revocation returns the charge to the host before another Group is eligible. A reset must restore the sealed pre-tenant baseline, rotate the generation and confirm readiness. Uncertain reset triggers quarantine and a global drain. If revocation is unconfirmed, the old charge remains. Counters that cannot be reconciled leave an explicit unknown CPU interval.

With single-use prewarming, the host prepares a replacement under a new reservation as soon as a VM is leased, if it has spare capacity. A full host first destroys the previous VM and releases its capacity. Either way the used VM is destroyed. A warm claim can be fast while replenishment takes longer. See [measurements](latency.md) for separate timings.

## Data and recovery

A fresh VM starts with an empty temporary workspace. A client can [save a project](1.1.md#keep-a-group-project-across-leases), [fork a named volume](1.1.md#keep-named-volumes-and-fork-a-cache) or put an object into a Group. The project has a single active writer and a version checked at publication. Volumes share unchanged 128 KiB blocks only within one Group. No published tenant files are baked into a ready baseline. A [portable archive](1.1.md#back-up-clone-and-roll-back-files) transfers files without the original authorization, VM memory or live processes.

During [reconciliation](../src/bin/agentboxd/runtime.rs), the daemon checks the host boot identity, lease generation, shim endpoint, cgroup, deadlines and authorization. It cannot prove ownership from a PID alone.

| Event | Application or operator response |
| --- | --- |
| Admission committed but reply lost | Retry the original request ID and identical arguments. An incomplete batch is withdrawn |
| Command delivered but result unknown | Reconcile side effects before issuing another command. A consumed request cannot execute twice |
| Attachable job disconnected | Reconnect with execution ID and cursor. Check the reported gap and current input ownership |
| Ownership or teardown uncertain | Leave the reservation in place. Inspect the ledger and wait for confirmed cleanup |
| Host reboot with warm inventory | Reconcile the old inventory and verify the paused host before resuming global admission |

[Release checks](qualification.md) identify tested paths and outstanding limits. The [operations guide](operations/host.md) covers maintenance, offline pause, audit export and recovery.
