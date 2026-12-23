# AgentBox 1.1 release checks

## TL;DR

AgentBox 1.1 targets controlled workloads on dedicated Linux KVM hosts. Start with private offline execution. The tests below cover selected deployments and migrations. Independent review and long-duration qualification remain open.

[Release files and final build checks](https://github.com/aeilot/AgentBox/releases/tag/v1.1.0) · [Installation](../deploy/INSTALL.md) · [Behavior and limits](1.1.md) · [Historical 1.0 results](qualification-1.0.md)

## Identify the build

Each Linux archive includes `release.json` with the exact commit, architecture, Rust compiler, daemon SHA-256 and primary Guest digest. Match these values to the release before running a service. The [release validator](../tools/verify_release.py) compares the host payloads, binary architecture, checksums, license inventory, wheel and Node.js package to a clean checkout. The [release procedure](../CONTRIBUTING.md#assemble-a-release) repeats the checks after download.

Build the Guest locally. The [stock pins](../guest/digests.json) and [optional image pins](../guest/profiles.digests.json) cover separate images. Use Guest protocol 7 with the 1.1 daemon. An operator-built OCI application has its own identity. Keep an inventory of its inputs and expected policy.

The optional `--evidence` check binds four short KVM measurements to the distribution. For each CPU architecture it verifies separate single-use and snapshot runs. The x86-64 `ci45` and AArch64 `arm45` plans require the same duration, sample floor, restart frequency, rotation policy and cleanup checks. Each plan rejects the other architecture. The verifier compares each measured executable, Guest and runtime version against the archive before generating a checksum manifest.

## What ran during development

The following runs are checkpoints on the way to 1.1. See the release for results against the exact distributed executables.

| Environment | Check | Evidence |
| --- | --- | --- |
| x86-64 Linux, Ubuntu hosted runner, real KVM | Packaged musl daemon, installed systemd unit, reload during an active command, packaged clients, the VM suite and emergency pause | [Host and service CI](https://github.com/aeilot/AgentBox/actions/runs/51409419080) · [workflow](../.github/workflows/ci.yml) |
| x86-64 Linux KVM | Browser and desktop images, runc, gVisor, DeerFlow lease manager, offline dependency installation and adapted BoxLite scripts | [Interactive job](https://github.com/aeilot/AgentBox/actions/runs/51413648422/job/158863995486) |
| AArch64 Linux 6.18.70-0-virt, QEMU 10.1.5, nested KVM | Delegated cgroup v2, non-root worker, independent daemon restart, resource policies, both older ledger migrations, private sessions, shared members and volume accounting | [Resource readback](../tests/resources.py) · [upgrade](../tests/upgrade.py) · [sessions](../tests/sessions.py) · [shared members](../tests/shared.py) · [volumes](../tests/volumes.py) |
| AArch64 KVM, one slot, two alternating Groups | 20 private leases, 20 single-use leases and 20 same-trust snapshot returns. All completed. Final reconciliation reported zero unknown CPU intervals | [Measurements](latency.md) and [raw observations](evidence/1.1-aarch64-latency.json) |
| Apple silicon, QEMU HVF development mode | Interactive browser control and the reference BoxLite 0.17.4 workspace application | [Browser behavior](1.1.md#run-chromium-or-a-virtual-desktop) · [application comparison](1.1.md#reproduce-the-framework-comparison) |

The Linux suites use short-lived credentials, service state and test data. The [main VM suite](../tests/run.py) starts 25 suites, each with its own service. Other checks use separate fixtures, including previous binaries, optional images and installed package environments. The [manual endurance workflow](endurance.md) is excluded from release acceptance.

### Replay the short measurements

The [four JSONL records](evidence/1.1-3d6b8d4/) come from candidate [3d6b8d4](https://github.com/aeilot/AgentBox/commit/3d6b8d4d92bddcdc12065f9039d8fb11bc767e22). They retain the measurements without terminal prefixes. The [x86-64 run](https://github.com/aeilot/AgentBox/actions/runs/51415900121/job/158871726361) used the native Linux build. The AArch64 run used the executable installed from the cross-compiled archive. A separate x86-64 cross-build of the same commit had a different executable digest. The release check rejected that substitution.

| Architecture | Policy | Leases | Verified resets | Same-VM transfers across Groups | Unknown CPU intervals |
| --- | --- | ---: | ---: | ---: | ---: |
| [x86-64](evidence/1.1-3d6b8d4/x86_64-replace.jsonl) | Single-use | 42 | 0 | 0 | 0 |
| [x86-64](evidence/1.1-3d6b8d4/x86_64-snapshot.jsonl) | Snapshot | 54 | 42 | 39 | 0 |
| [AArch64](evidence/1.1-3d6b8d4/aarch64-replace.jsonl) | Single-use | 120 | 0 | 0 | 0 |
| [AArch64](evidence/1.1-3d6b8d4/aarch64-snapshot.jsonl) | Snapshot | 144 | 108 | 108 | 0 |

Each run lasted at least 45 seconds. A returned VM counts as a same-VM transfer only after a new Group receives it. The two machines used different kernels and QEMU versions. Use the counts for reconciliation only. Replay these records offline with `python3 -m unittest discover -s tests -p test_endurance_report.py`. For new executables, collect fresh measurements using the [release procedure](../CONTRIBUTING.md#assemble-a-release).

## Check the workload boundary

| Requirement | Observed behavior |
| --- | --- |
| Three exclusive roles | The [AI Pipeline](ai-pipeline.md) keeps coder, reviewer and tester in separate VMs. Two Groups use six distinct leased VMs with three prebooted replacements under the single-use policy. Under the experimental snapshot policy the original three VMs complete six verified resets with no replacements |
| Three Agents with a shared pair | [The mixed example](../examples/mixed_group.py) reports three Agents on two VMs and a total of 60. All compute reservations return to zero. The [client test](../tests/clients.py) also executes the README example |
| Reopen a project | The [Pydantic AI application](../examples/workspace_migration.py) produced exits `1 → 19 → 0` and identical repaired file bytes on the two backends. The selected framework contract run passed 34 tests, skipped 5 and deselected 9 |
| Retain live state | [DeerFlow](../tests/retention_provider.py) exercises two holders, two users, a restart, separate file scopes, timeout and late cleanup. Parked VMs remain charged. An expired lease cannot recover a live process |
| Port Python callers | [21 selected upstream cases](../tests/compatibility.py) use six pinned scripts, changed imports, explicit image mappings and bounded paths. The complete suite includes extra cancellation and cleanup checks and verifies 23 VM destructions |
| Move data and connect clients | [File archives](../tests/archives.py), [local bindings](../tests/bindings.py) and the [scoped gateway](../tests/remote.py) exercise distinct application contracts. Full VM image import and a general BoxLite REST API are outside this scope |

## Check failures and rollback

- [Upgrade](../tests/upgrade.py) creates a Group with data and a spent lease on the old daemon, verifies it on schema 7, checks refusal by the older daemon and restores a private copy of the original backup. The 1.0 path also runs the earlier wheel. Reconcile writes made after a backup separately.
- [Interrupted handoffs](../tests/interruptions.py) cover uncertain transitions, quarantine and admission control. [Pool policy checks](../tests/policies.py) verify credential revocation, offline pause, maintenance and continued operation of private leases. An unknown CPU interval stays visible.
- An [x86-64 candidate](https://github.com/aeilot/AgentBox/actions/runs/51411722048/job/158857334601) passed its VM suite but failed while reserving inodes on a disposable tmpfs. That job is excluded. The [fixture](../tests/storage.py) now measures the remaining balance before declaring the filesystem full and bounds allocations to the verified 256-inode mount. [Regression tests](../tests/test_storage_fixture.py) model a late release and refuse unstable balances. Three AArch64 runs then demonstrated offline drain, pause and recovery with both blocks and inodes exhausted.
- Earlier builds encountered intermittent startup and initial snapshot-restore timeouts. The [historical review](isolation-audit.md) records the affected configurations. Successful short runs do not establish a long-term failure rate or a definitive cause for every timeout.

## What still needs deployment-specific evidence

Use the [security policy](../SECURITY.md) and the actual workload contract before admitting applications. A shared VM requires mutual trust between members. A snapshot inventory requires one trust domain. No check proves erasure of every device buffer, physical page or timing signal. The short measurements do not establish a throughput guarantee, a load SLO or a speed comparison to BoxLite. Multi-hour operation, independent review and production acceptance on the target machines remain separate decisions.
