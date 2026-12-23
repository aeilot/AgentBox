# AgentBox 1.0 release checks

Historical results for [v1.0.0](https://github.com/aeilot/AgentBox/tree/v1.0.0). See [1.1 checks](qualification.md) for the current scope.

**Scope** · Linux KVM, one dedicated host, fixed diskless guest, one VM per Agent, no NIC, host filesystem mounts or passthrough. Evaluation date is 2026-12-23 UTC. The [v1.0.0 release](https://github.com/aeilot/AgentBox/releases/tag/v1.0.0) links to the [main workflow](https://github.com/aeilot/AgentBox/actions/workflows/ci.yml?query=branch%3Amain+event%3Apush) for the tagged commit. Each host archive includes the full commit, daemon SHA-256 and guest digest in `release.json`.

**Deployment decision** · Start with private execution. Single-use warming is available to explicitly authorized clients. Same-VM snapshot recycling remains experimental. Long-duration qualification was paused. This internal review does not clear mutually untrusted production tenants or establish a latency or availability guarantee.

## What ran

| Environment | Completed checks |
| --- | --- |
| [x86-64 Ubuntu 24.04 installation check](https://github.com/aeilot/AgentBox/actions/runs/51251267837/job/158310989519), Linux 7.0.0-1018-aws, QEMU 8.2.2, KVM | Installed the release candidate under systemd. The separate client UID retained a live stream across reload. The installed wheel printed `42`. Global drain, emergency pause, private execution, resume, Prometheus validation and storage exhaustion recovery passed |
| AArch64 Linux 6.18.70-0-virt, QEMU 10.1.5, nested KVM on Apple Silicon | Non-root execution, cgroup v2, seccomp, Landlock scopes, both SDKs, command-line client, both pool policies, control-plane loss, cleanup failures and independent ledger reconciliation. The functional harness and service tests exited successfully |
| AArch64 Linux KVM with a separate ext4 state volume | Two abrupt virtual host stops, one per policy. In both runs, the new boot paused the pool, preserved the Group object, rejected replay, recorded one missing CPU interval and used a new VM after operator recovery |
| AArch64 Linux KVM, [0.2 daemon](https://github.com/aeilot/AgentBox/tree/2ccd422a8f14ddc38e811fd726d3473847a3ffdc) and v1 daemon | [Actual upgrade and rollback](../tests/upgrade.py) preserved usage, bytes and spent request IDs. The old executable refused schema 3. A separately restored schema 2 copy retained the original data. Newer writes stayed on the v1 ledger |
| macOS Apple Silicon, QEMU HVF development mode | Python and Rust examples, CLI byte streams and exit status, object quota and backup checks. The [README sample](../tests/clients.py) printed `45` across two private VMs. Development mode validates functionality only |

The AArch64 KVM harness used a disposable Linux host with four vCPUs and 4 GiB RAM. The reboot checks used separate two-vCPU, 2 GiB hosts with a 768 MiB state volume. The packaged AArch64 daemon passed 42 functional checks including upgrade, both SDKs, the README example and service recovery. Its SHA-256 is `2155eca01e72e17d30622785bff76b4972f48717032145a39defda9371010716`. The same binary ran both reboot checks. These tests exercised the Linux daemon through a delegated cgroup. The complete systemd installation was tested on x86-64. [Guest digests](../guest/digests.json) are checked separately for each architecture.

## Workload and failure handling

- On [c7ac70a](https://github.com/aeilot/AgentBox/commit/c7ac70a78d03bf715eeee2da9dc2edb57bb511f6), the x86-64 short runs passed [independent log checks](../tools/check_endurance.py). Single-use inventory served 45 leases in 15 rounds over 47.11 seconds. Snapshot reuse served 51 leases in 17 rounds over 48.14 seconds, with 39 confirmed resets and 36 transfers. Both logs reconciled without unknown CPU intervals. These figures describe a candidate run before build path remapping. See the release notes for the final package run.
- The [pipeline suite](../tests/pipeline.py) checks two principals and three exclusive MicroVMs per round. The single-use run used six distinct leased VMs and three prebooted replacements. The snapshot run used three original VMs, six verified resets and zero replacements. One round-to-round transfer occurred per original VM. The [migration verifier](../tools/verify_migration.py) checks the patch and all five upstream handlers.
- [Mixed contention](../tests/contention.py) submitted ten leases from six principals for three physical slots. The AArch64 single-wave runs completed seven resets under the snapshot policy and zero under single use. All measured CPU intervals reconciled in each run.
- [Interrupted transitions](../tests/interruptions.py) and [pool policy tests](../tests/policies.py) check revocation, unconfirmed reset, restart, queued requests, maintenance and continued operation of independent leases. Automatic draining keeps new global leases blocked after a reset failure.
- [Storage and recovery](../tests/recovery.py) verify refusal of live backups, existing targets and changed digests. The [CLI suite](../tests/cli.py) checks a full host object budget, daemon restart, non-growing changes, Group deletion and reuse of a completed removal ID.
- The [internal isolation review](isolation-audit.md) records earlier failures, dependency checks and remaining risks. The v1 Rust lockfile was also checked against [RustSec 29d9e4e](https://github.com/RustSec/advisory-db/tree/29d9e4e844651b31bd6068413007e75158cdb6e4). The check covered 97 dependencies, with no advisory matches or warnings at that revision.

## What did not pass or finish

The [first v1 packaging run](https://github.com/aeilot/AgentBox/actions/runs/51249176755/job/158304065811) passed VM tests and storage-pressure recovery, then failed the installed-service step. The installer refused the runner’s `/opt` directory. The [second run](https://github.com/aeilot/AgentBox/actions/runs/51250732886/job/158309222939) showed that `/usr/local/bin` was writable by all users on that runner. The [revised unit](https://github.com/aeilot/AgentBox/commit/c7ac70a78d03bf715eeee2da9dc2edb57bb511f6) loads the daemon and helper directly from `/usr/local/lib/agentbox/current` and limits PATH to system directories. It retains the ownership and permission checks. Both failed jobs are excluded from release acceptance.

Earlier pre-release builds encountered a connection refusal during shim startup and intermittent timeouts during a VM’s first snapshot restore. The host now publishes a listening socket, confirms bidirectional guest readiness before sealing and probes the restored channel before issuing a fresh challenge. No definitive root cause for the intermittent timeout was established. Short successful runs cannot determine its long-term recurrence rate.

Two early AArch64 tests on [8a59c90](https://github.com/aeilot/AgentBox/tree/8a59c90) were deliberately stopped before their planned 20 hours. The last snapshot checkpoint covered 2,473 rounds. The last single-use checkpoint covered 1,582 rounds. Neither had a terminal verification receipt. The corresponding manual x86-64 workflows were cancelled. **No multi-hour run is counted as a v1 pass.** The [endurance plans](endurance.md) remain available for a separately authorized qualification campaign.

Individual virtual host stops exercise recovery from loss of an operating system. They cannot certify persistence through physical media failure. The tests do not cover every device buffer, physical page, timing channel, host compromise or deployment-specific dependency. Read [SECURITY.md](../SECURITY.md) before accepting a workload.
