# Security policy

[简体中文](https://github.com/aeilot/AgentBox/blob/main/SECURITY.zh-CN.md)

The supported 1.1 deployment is a **dedicated Linux host for a controlled organization**. Keep real credentials, sensitive workloads and mutually untrusted tenants outside the test environment. The project has an [internal isolation review](https://github.com/aeilot/AgentBox/blob/main/docs/isolation-audit.md) and [release checks](https://github.com/aeilot/AgentBox/blob/main/docs/qualification.md). Independent review and long-duration qualification remain open.

## Apple Silicon source builds

The [GuardedHVF deployment profile](docs/apple-hvf.md) requires a dedicated non-root account, operator-approved SHA-256 pins and real host confinement probes. Managed mode permits exclusive offline VMs and destroys each after one lease, including prewarmed inventory. Its [native Seatbelt implementation](https://github.com/aeilot/GuardedHVF/blob/main/SECURITY.md) uses a private ABI. Requalify after OS and package updates. The [VZ and Containerization workers](apple/README.md) and snapshot rollback on macOS require development mode.

Mac hosts report `enforced=false`. They lack the Linux cgroup meter and independent cgroup watchdog. Unknown CPU intervals must remain unknown. Linux-only clients continue to require KVM and enforcement. The following policy describes the Linux 1.1 deployment.

## Choose the isolation and reuse policy

| Policy | Trust assumption and behavior |
| --- | --- |
| Private, the default | A new exclusive VM is destroyed after the lease |
| Shared | Up to eight cooperating Agents in the same Group with the same credential may use one private VM. They share a UID, filesystem and hard deadline. All members must trust each other |
| Retained | A parked session keeps its original private VM, Group charge and credential scope until release, eviction or expiry. No parked VM enters global inventory |
| Container or gVisor | A pinned runtime inside a private VM adds a boundary. Approve the image and runtime together. The outer KVM host requirements still apply |
| Single-use warming | A prebooted VM can serve any authorized Group once. Use `reuse="fresh"` to require this policy on the pool |
| Snapshot reuse, experimental | One trust domain only. The same VMM may serve consecutive Groups. Trust depends on full restoration of memory, kernel and device state |

All modes require a trusted operator, service account, host kernel, KVM, QEMU, guest boot image and system dependencies. The guest has no NIC, writable host mount or passthrough device. A lease grants access to a command channel, never to a QMP socket or the ledger. Treat guest output as untrusted data.

- A shared VM offers no member-to-member confidentiality. Use separate private leases for independent roles. Every shared member can affect files that other members use. A separate command stream or member ID does not establish a security boundary.
- Approve every [machine profile](https://github.com/aeilot/AgentBox/blob/v1.1.0/docs/1.1.md#approve-additional-machine-profiles), including the runtime, image origin and tool dependencies. Treat optional OCI applications, browser content and wheel dependencies as workload inputs. Keep their build directories separate from service state. Restrict browser debug endpoints to the application.
- All profiles start offline unless the operator configures a [named network](https://github.com/aeilot/AgentBox/blob/v1.1.0/docs/1.1.md#connect-an-approved-service). Only new private VMs can use it. Trust each mapped Unix endpoint to handle arbitrary guest bytes. Dedicate endpoints to this purpose. Never configure a control socket, open proxy or backend with ambient administrative authority. Prefer authenticated `open_port` over SDK-side TCP publishing on a shared computer.
- The optional [execution gateway](https://github.com/aeilot/AgentBox/blob/v1.1.0/docs/1.1.md#run-a-scoped-remote-command) is a separate trust boundary. Keep it on a restricted network. Use a dedicated client principal per pinned peer, unprivileged keys, a limited Group set and separate ingress controls. A remote command runs arbitrary code in that peer's new private VM. Never give gateway users the daemon token.
- Keep the Unix socket local. The application UID must differ from the service UID. Limit membership in `agentbox-clients` and protect each bearer file with mode 0600. Possession of the service account gives administrative access.
- Production-mode execution requires native KVM, non-root workers, cgroup v2, Landlock and seccomp. Only use `--dev` with trusted workloads on a development system. See the [QEMU security model](https://www.qemu.org/docs/master/system/security.html) and [Landlock limitations](https://docs.kernel.org/userspace-api/landlock.html) when qualifying a target host.
- Use independently trusted release files. Verify checksums, system service permissions and guest digests. A checksum cannot establish the publisher's identity. Protect the installation tree and all paths used by the operator.
- The optional pool requires an explicit operator configuration and grant. Snapshot reuse additionally requires `--allow-snapshot-reuse` on service start and grant issuance and `reuse="global"` in the SDK. Unverified resets drain the pool and require operator action.
- A host credential revocation blocks new requests and, on enforced Linux hosts, terminates live leases issued with that credential. `pool-pause` fences all global leases. Private work remains separate. Reconcile incomplete results before resuming service.
- SQLite records, workspace archives, volume blocks and offline backups are unencrypted. Group access can include previously published files. Protect storage, set a retention policy, and keep raw ledgers and snapshot files private. Deleting an object does not guarantee its erasure from media, WAL files or backups.

The service shares one host UID across its workers. Isolation does not cover hardware side channels, compromised administrators, kernel or VMM compromise, physical access or guaranteed availability under arbitrary load. Passing marker, identity and recovery checks provides evidence for the tested configuration. It cannot establish erasure of every observable device or VMM state.

## Report a concern

Use the repository's private vulnerability reporting option if available, or contact the maintainer through a private channel. Include the version, architecture, pool policy, image digest and affected lifecycle phase. Remove secrets, tenant data and identifiers. Keep sensitive details, tokens, VM snapshots, ledgers and raw logs out of public issues.

For routine reliability problems, use the [issue tracker](https://github.com/aeilot/AgentBox/issues) with a sanitized description. Follow the [operator guide](https://github.com/aeilot/AgentBox/blob/main/docs/guide.md) to drain or pause inventory before investigation.
