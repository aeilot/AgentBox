# Changelog

## 1.1.0 · 2026-12-23

A Group can run three Agents on two VMs, preserve a project across new VMs or keep a private session alive between turns. Exclusive offline execution remains the default. See the [1.1 guide](docs/1.1.md) and [release evidence](docs/qualification.md).

### Application changes

- Supply per-command `cwd` and `env`. Transfer bounded directory trees, save a versioned project and fork named volumes with Group-local copy-on-write blocks. Export or import verified project files.
- Opt into shared execution for cooperating Agents. Keep live private sessions with bounded retention. Reattach to jobs with output cursors, a terminal and signals.
- Migrate selected BoxLite Python operations with scoped async and blocking adapters. Use explicit Pydantic AI and DeerFlow providers for project and session lifetimes.
- Use approved service routes, a private browser or an offline desktop. A separate, scoped mTLS gateway accepts short remote commands.
- Add [Go, Node.js and C clients](docs/bindings.md) alongside Python, Rust and the CLI. Release downloads now include a Node.js tarball.

### Host changes

- Configure approved VM shapes and pinned OCI workloads. Optional runc and gVisor images run inside private MicroVMs.
- Enforce multi-shape capacity, configurable CPU weights, CPU burst and memory protection. Reclaim idle sessions explicitly or under a configured memory watermark.
- Report host reservations, shared membership, parked leases, workspace staging and volume blocks. Preserve unknown CPU intervals and account for the pool separately.
- Verify historical ledger upgrades, recheck a full disposable filesystem before exercising offline pause and verify each requested release download.

### Upgrade requirements

[Drain and back up the host](deploy/INSTALL.md#upgrades-and-recovery) before the first start. SQLite schemas 2 and 3 migrate to 7. Rebuild every Guest for internal protocol 7 and change pins together with the host. The public protocol stays at 1. New operations use advertised capabilities. Older daemons require restoration of their matching offline backups.

Same-VM snapshot reuse remains experimental and restricted to one trust domain. Independent review and long-duration qualification remain open.

## 1.0.0 · 2026-12-23

First packaged release for controlled, single-host Linux deployments. The public protocol remains at version 1. The ledger moves from schema 2 to 3.

### For application developers

- Run a command in an exclusive VM with `agentbox run`. Create persistent projects, inspect reservations, resize quotas and manage binary objects from the CLI.
- Use `async with group.lease(...)` to request cleanup on scope exit. Python and Rust support listing object sizes and removing individual keys with replay-safe request IDs.
- Choose private execution, never-leased inventory or the operator's global policy. Batch leasing preserves three exclusive VMs for the [BoxLite AI Pipeline port](docs/ai-pipeline.md).
- Discover the daemon release and object limits through `info`. Inspect Group object counts and payload size through `stats`.

### For host operators

- Install verified versioned Linux archives on x86-64 and AArch64. Build the guest locally from locked Alpine packages. The release also includes a dependency-free Python wheel.
- Apply a 1 GiB default host budget to live Group object payloads. Configure `--artifact-budget-mib` independently from disk and inode watermarks. Deletion and non-growing replacements remain possible after a budget cut when storage permits.
- Verify object totals on startup, with `inspect` and by offline ledger replay. Monitor the budget with Prometheus and eight example alert rules.
- Back up a stopped, empty runtime. Restore the verified ledger into a separate directory with the pool paused and credentials excluded.

### Isolation and recovery work since 0.1

- Separate single-use inventory from same-VM snapshots. Fence queued work across maintenance, require explicit snapshot grants and support offline pause.
- Publish listening shims atomically. Seal a clean boot image, drain old I/O and probe each restored guest before issuing the next verification challenge. Quarantine failures and block new global leases on an unconfirmed reset.
- Preserve the quota owner until revocation. Track missing CPU intervals separately from measured subtotals. Reconcile interrupted control-plane transitions and pause on a host reboot with outstanding global reservations.

### Upgrade and limits

[Drain and back up](deploy/INSTALL.md#upgrades-and-recovery) before upgrading. Keep the old guest, software and database together for rollback. The older daemon cannot read the migrated ledger. Recover newer writes separately.

Same-VM snapshot reuse remains experimental. Earlier tests observed intermittent first-restore timeouts. No definitive root cause has been established. The v1 release uses short functional acceptance. The [qualification record](docs/qualification.md) distinguishes completed tests from interrupted longer runs.
