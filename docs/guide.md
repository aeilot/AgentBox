# AgentBox 1.1 guide

[Install a host](../deploy/INSTALL.md) · [Architecture](architecture.md) · [Detailed 1.1 examples](1.1.md) · [Language bindings](bindings.md) · [Security boundary](../SECURITY.md) · [Release checks](qualification.md) · [中文 SDK 参考](sdk.md)

A single Linux daemon owns the machine’s inventory. A **principal** is the local identity named in an operator-issued credential. Each **Group** belongs to one principal and has a stable ID, budgets, configuration and durable data. Each **Agent** gets a time-limited execution handle. By default the handle grants exclusive use of one private, offline VM.

## Choose the lifetime of your work

| Goal | Select | End of use |
| --- | --- | --- |
| Run a short command | `group.lease("worker")` | Revoke access and destroy the private VM |
| Work together in one VM | [`isolation="shared"`](1.1.md#when-agents-share-one-environment) | Members share a UID, filesystem and cutoff. The last exit closes the VM |
| Reopen files on a different VM | [`group.workspace("editor")`](1.1.md#keep-a-group-project-across-leases) | Save a version explicitly. Open it later by Group ID |
| Branch a cache | [`group.create_volume("cache")`](1.1.md#keep-named-volumes-and-fork-a-cache) | Commit changes to a named volume or fork it |
| Keep live state between turns | [`group.open_session(thread)`](1.1.md#retain-a-live-private-session) | Parking keeps the original VM charged until eviction or expiry |
| Resume an interactive task | [`agent.start(...)`](1.1.md#reconnect-to-a-command-or-service) | Attach by execution ID and cursor within the original lease |
| Shorten the wait for a new VM | [`reuse="fresh", warm="required"`](#host-operations) | Claim a never-leased VM. The host destroys it after use and replenishes inventory |

The [mixed Group example](../examples/mixed_group.py) runs three Agents on two VMs. The [AI Pipeline](#run-the-boxlite-ai-pipeline) requires one VM per role. Both use the same Group accounting.


## Use the CLI

The wheel provides `agentbox` and `python -m agentbox`. Both use `AGENTBOX_SOCKET` and `AGENTBOX_TOKEN_FILE`. Set `AGENTBOX_IMAGE_DIGEST` or pass `run --image` to pin a trusted guest. The CLI rejects development runtimes unless `run --allow-dev` is explicit.

The following session uses `jq` to extract the Group ID. A second terminal with the same principal can open the project using that ID.

```sh
set -eu
agentbox --version
agentbox info
project="$(agentbox create analysis --cpu 1 --memory 768MiB | jq -er .id)"
printf 'red\nblue\n' | agentbox put "$project" colors
agentbox artifacts "$project"
agentbox get "$project" colors | agentbox run --group "$project" --input - -- sort
agentbox stats "$project"
agentbox remove "$project" colors
agentbox delete "$project"
```

| Command | Result |
| --- | --- |
| `info`, `groups` | Service capabilities for the current credential, or that principal’s Groups |
| `create NAME` | A Group ID, name and configuration version. The default is one CPU and one slot’s memory |
| `stats ID`, `resize ID --cpu 2 --memory 1536MiB` | Usage and configuration, or an updated configuration. Shrinking below current reservations fails |
| `run [--group ID] -- PROGRAM [ARG ...]` | One bounded command, followed by lease cleanup. Omit `--group` for a disposable project |
| `artifacts ID`, `put ID KEY [--input FILE]`, `get ID KEY`, `remove ID KEY` | List object metadata, save bytes, read bytes or delete a key. `put` reads stdin by default |
| `workspace-info`, `workspace-export`, `workspace-clear` | Inspect, export or conditionally remove a saved project |
| `workspace-pack`, `workspace-verify`, `workspace-backup`, `workspace-import`, `workspace-clone` | [Rehearse and transfer](1.1.md#back-up-clone-and-roll-back-files) a portable project |
| `volume-list`, `volume-create`, `volume-fork`, `volume-delete`, `volume-backup`, `volume-import` | Manage named trees and sealed forks |
| `configure-resources`, `reclaim-idle` | Set scheduling parameters or select parked VMs for retirement |
| `delete ID [--force]` | Delete the Group, objects, workspace and volumes. `--force` first revokes active leases |

Control operations return JSON. `get` writes raw bytes. `run` forwards the completed command's stdout, stderr and exit status. Pass `--input -` to read stdin, or a file path for up to 16 MiB of input. By default stdin is empty. Arguments are passed directly. Use an explicit shell if required. For interactive streams use an SDK. Use `agentbox run --help` for `--cwd`, `--env`, `--copy-in`, `--copy-out`, `--workspace` and [approved machine profiles](1.1.md#approve-additional-machine-profiles).

Invalid arguments exit with 2. A runtime or client failure writes a JSON error to stderr and exits with 125. Guest exit codes can overlap these codes. The SDK distinguishes command results from transport errors. Interrupting the CLI cannot guarantee synchronous cleanup if the host is unavailable. Check `groups` and `stats` before repeating a command with external effects.

## Use the SDKs

The [base Python wheel](../sdk/python/README.md) needs only the standard library. Framework and browser integrations have [separate requirements](1.1.md). Import `Client` and `Group` from `agentbox`. The [Rust client](../examples/hello.rs) uses Tokio. To depend on the release from another Rust project, use the client-only feature set.

```toml
[dependencies]
agentbox = { git = "https://github.com/aeilot/AgentBox.git", tag = "v1.1.0", default-features = false }
tokio = { version = "1", features = ["macros", "rt"] }
```

`Group.create` persists the Group before returning. `Group.open` requires the immutable ID. Names are unique within the principal’s live Groups. A disconnected client does not delete a Group. The [Python example](../examples/hello.py) demonstrates reopening and [the Rust example](../examples/hello.rs) covers binary I/O and object removal.

| Operation | Python | Rust |
| --- | --- | --- |
| Create and reopen | `Group.create(...)`, `Group.open(id)` | `client.create(...)`, `client.open(id)` |
| Acquire | `group.lease(...)` as an async context manager, `spawn`, `spawn_many` | `group.spawn(...)`, `group.spawn_many(...)` |
| Run | `agent.run(argv)` or `agent.exec(argv)` | `agent.exec(...)`, then `split()` or `collect()` on the execution |
| Release | `agent.stop()`, then `group.wait_reclaimed(batch_id)` | `agent.stop(key)`, then `group.wait_reclaimed(batch_id, timeout_s)` |
| Store results | `put`, `get`, `artifacts` and `remove` on a Group | The same operations on a Group, with request keys for mutations |
| Manage | `stats`, `agents`, `resize` and `delete` | The same operations on a Group |

`lease` wraps one Agent. Its exit requests a stop and waits for a final receipt, including when the body raises. If you need the receipt itself, use explicit `spawn`, `stop` and `wait_reclaimed`. After a manual stop, revocation is confirmed but the VM may still be resetting. A batch receipt reports `reset_verified` and `destroyed`. In an exclusive batch their sum equals the number of Agents. A shared member may leave with both counts zero. Only one batch receives the final destruction count. A replacement never counts as a verified reset.

`spawn_many` commits all requested roles together. The [AI Pipeline example](../examples/ai_pipeline.py) uses a single batch for coder, reviewer and tester. Its application router transfers messages using local command streams.

### Run the BoxLite AI Pipeline

Use the [single-use pool](#host-operations) with three slots and a credential granted `--global`. Activate the Python environment with the release wheel installed, then enter the v1.1.0 source directory. Keep `AGENTBOX_SOCKET` and `AGENTBOX_TOKEN_FILE` set for this principal. The example reads the operator-installed image digest and reserves three CPUs and 2,304 MiB for the Group.

```sh
set -eu
export AGENTBOX_IMAGE_DIGEST="$(cat /usr/local/lib/agentbox/current/image/digest)"
export AGENTBOX_GROUP_MEMORY=2304MiB
export AGENTBOX_POOL_STRATEGY=replace
export AGENTBOX_TRIAL_SIDE=A
export AGENTBOX_RUN_ID="$(python3 -c 'import uuid; print(uuid.uuid4().hex)')"
python3 examples/ai_pipeline.py
```

Expect `Pipeline succeeded, 0 resets verified, 3 VMs destroyed`. The application deletes its Group after checking the batch receipt. To exercise a second Group, repeat the block with a second authorized principal and `AGENTBOX_TRIAL_SIDE=B`. Generate a new run ID for each independent run. Side A asks the host to prewarm three slots. Side B waits for the pool to refill. In single-use mode all six leases use distinct VMs. The [integration test](../tests/pipeline.py) also checks the experimental snapshot policy.

### Limits on a default host

| Resource | Limit |
| --- | --- |
| Primary VM | One vCPU, 512 MiB guest RAM, 768 MiB host reservation. Each Agent runs one foreground command at a time |
| Group and role names, object keys | 1–96 ASCII letters, digits, dots, hyphens or underscores |
| Objects | 128 KiB each, 512 objects and 8 MiB total per Group, 1 GiB payload budget for the host |
| Batches | 1–16 unique names. At most eight concurrent members of a shared VM. Physical allocations must fit both host and Group budgets |
| Time | 1–3,600 s lease and command timeout, 1–300 s admission timeout |
| Command | 256 arguments, 64 KiB serialized argv and context, 16 KiB chunks, 64 MiB combined output |
| File trees | 8 MiB per file, 16 MiB encoded tree, 2,048 entries, at most 16 named volumes per Group |
| Group count | 256 live Groups per principal |

Read the `usage` field of the result from `await group.stats()`. `artifact_count` and `storage_bytes` describe objects. Top-level `workspace` and `volumes` report committed and staged data separately. The `parked` count is a subset of `leased`. Objects are stored as bytes in SQLite. They are never mounted into the guest. Logical removal does not certify physical erasure.

### Retries and reconciliation

Use a caller-generated `request_id` in Python or a request key in Rust for important mutations. Keys are 1–128 printable ASCII characters without spaces. Scope is per principal for creation, per Agent for stop and execution, and per Group for other mutations. Batch IDs are spawn request IDs. On a lost reply, reconcile against the same scope and parameters. Reusing a key after a successful removal returns the original result even if a newer object now has the same name.

For `resize`, preserve the expected Group version on retries. The CLI requires `--version` with `resize --request-id`. A stored spawn result can refer to an already expired Agent. Command streams cannot be replayed. Never use a new key to retry an execution whose outcome is unknown.

| Error code | Operator or application response |
| --- | --- |
| `IsolationUnavailable`, `PermissionDenied` | Check the image and grant. Keep the requested isolation intact |
| `Unsupported`, `SessionGone` | Check advertised capabilities. A missing retained VM requires an explicit decision to start over |
| `Conflict`, `StaleLease`, `NotFound` | Check scope, current version, ID and active Agents |
| `Busy`, `CapacityExceeded`, `PoolTimeout` | Inspect live work, reservations, Group limits and inventory |
| `StorageCapacityExceeded` | Remove unneeded objects or review the host budget. After a budget cut, same-size or smaller replacements remain possible |
| `StoragePressure` | Resolve low free space or inodes. Reads and requests for stop, removal and deletion are still allowed when storage permits |
| `MemoryPressure` | Check host memory availability, the watermark and outstanding preparations. Existing checkouts continue. Reconcile the original admission and use a new request only after a confirmed rejection |
| `CleanupPending`, `OutcomeUnknown` | Check active Agents, receipts and the operator ledger. Preserve unconfirmed charges |

## Host operations

Run operator commands as the dedicated service UID. A sample shorthand for an installed system follows.

```sh
agentbox_operator() {
  sudo -u agentbox /usr/local/lib/agentbox/current/agentboxd "$@" --state-dir /var/lib/agentbox
}
agentbox_operator inspect
agentbox_operator pool-status
agentbox_operator audit --after 0
```

On a new installation `/etc/agentbox/host.env` is empty. Edit it as an administrator while the service is stopped. Start with the single-use pool on a dedicated host.

```sh
AGENTBOX_POOL_FLAG="--warm-target 3 --artifact-budget-mib 1024 --min-free-mib 1024"
```

The installed unit also reads `AGENTBOX_MAX_SLOTS` (default 3), `AGENTBOX_HOST_MEMORY_MIB` (default 2304) and `AGENTBOX_HOST_OPTIONS`. Use these root-controlled settings when enabling a larger image, for example on a sufficiently provisioned host with an approved catalogue.

```sh
AGENTBOX_MAX_SLOTS=6
AGENTBOX_HOST_MEMORY_MIB=8192
AGENTBOX_HOST_OPTIONS="--host-vcpus 8 --min-available-memory-mib 1024 --profiles-file /etc/agentbox/profiles.json"
```

Omit the profiles file option on a stock host. [Group resource policies and memory pressure](1.1.md#manage-group-cpu-and-memory) describe the independent credential grant and the behavior of parked sessions.

Restart the service after a drained configuration change. Issue a separate credential with `provision --principal team-a --global --out /var/lib/agentbox/team-a.key`. Deliver it through the [private file procedure](../deploy/INSTALL.md). Confirm `info` returns `pool_strategy="replace"`. With that credential, `agentbox run --reuse fresh --warm required -- id` waits for a VM that has never been leased.

The host reserves each VM once. Before confirmed revocation, the Group remains charged for the reservation. The host owns the idle, refill and reset intervals. CPU is settled at the boundaries using the same cgroup counters. If the last reading is lost, `cpu_us` is null, `measured_cpu_us` is a subtotal when available and `complete` is false.

### Experimental snapshot policy

Enable this only inside a single trusted domain. Add `--allow-snapshot-reuse` to both the service flags and `provision --global`. The SDK must also select `reuse="global"`. Configure a finite `--max-snapshot-resets`. `fresh` always rejects this host policy.

After access is revoked, the shim drains I/O, checks a copy of the sealed pre-tenant snapshot, restores it, detaches the device and verifies a fresh guest identity. An unverified reset quarantines that instance and blocks all new global leases. Existing unrelated leases can finish. The block survives a daemon restart. A marker check or new identity does not establish complete erasure of all device or VMM state.

### Drain, pause and resume

| Command | Effect |
| --- | --- |
| `agentbox_operator pool-drain` | Stop global admissions and refill. Let existing leases finish |
| `agentbox_operator pool-pause` | Revoke global leases, including when the daemon is unavailable. Private instances are outside the pool |
| `agentbox_operator pool-status` | Inspect outstanding inventory, incident sequence, storage and transition age |
| `agentbox_operator pool-resume` | Reopen admission only after all global reservations are gone and the operator has resolved the cause |

An automatic drain calls for investigation. Save the incident sequence, inspect the latest quarantine and verify teardown of the affected VM. Resolve image, host or storage issues before resuming. Repeated resets are unsafe when verification is failing. A stop of the entire systemd unit may terminate live work. A daemon-only reload preserves established command streams through independent shims.

### Monitoring and history

`agentbox_operator pool-status --prometheus` emits operator-only text metrics. Collect them into a private file and atomically replace the previous sample. The [example rules](../deploy/agentbox.rules.yml) assume one target per host in the `agentbox` job. They cover reset blocks, quarantines, CPU gaps, free capacity, data budgets, memory pressure, stalled transitions, writer availability and stale collection. Separate application health checks remain necessary.

The `agentbox_pool_*` series cover only global inventory. The `host_reservations` object and `agentbox_host_reserved_slots`, `agentbox_host_reserved_vcpus` and `agentbox_host_reserved_bytes` cover all physical slots. This includes private VMs, parked sessions and pending destruction. Shared members count separately from VMs. Compare charged volume blocks with the volume budget. For projects, add published bytes and staged reservations. The uploaded bytes are already included in staging.

`agentbox_operator inspect` runs consistency checks. To replay the complete history, run the installed verifier against an offline copy as the account that owns the backup.

```sh
python3 -I /usr/local/lib/agentbox/current/tools/check_ledger.py /path/to/ledger.sqlite --require-empty
```

Exit 0 means the verified history was complete. Exit 1 indicates invalid evidence, an unreadable ledger or remaining reservations when emptiness was required. Exit 2 flags incomplete CPU metering. Keep audit data private. See [backup and rollback](../deploy/INSTALL.md#upgrades-and-recovery) and the [detailed Chinese runbook](operations/host.md).

## Compatibility

The v1 contract covers documented SDK methods, the CLI and wire protocol version 1. Check `info.version` for wire compatibility and `info.runtime_version` for the daemon release. Clients should ignore additive JSON fields. Pin the host binary and guest image together. The internal guest protocol, SQLite schema, shim messages and on-disk VM layout are private implementation details. Upgrade a fully drained host. Keep the prior backup and executable available until application state has been verified.
