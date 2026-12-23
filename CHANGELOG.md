# Changelog

## 1.1.0 · Unreleased

- Keep a project across VMs with a fenced writer, verified versioned saves, an independent
  host workspace budget and backup validation. The ledger migrates to schema 4.

- Move bounded binary trees through the SDK and CLI without giving the daemon host paths.

- Pass a working directory and per-command environment through Python, Rust or the CLI.
  Empty options preserve v1 request identity. An unsupported host rejects new semantics.
- Rebuild both guest architectures for internal protocol 5. Drain old leases, back up
  the ledger and change the daemon and guest pin together. See [the 1.1 guide](docs/1.1.md).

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
