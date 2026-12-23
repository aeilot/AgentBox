# AgentBox

[![Runtime checks](https://github.com/aeilot/AgentBox/actions/workflows/ci.yml/badge.svg?branch=main&event=push)](https://github.com/aeilot/AgentBox/actions/workflows/ci.yml?query=branch%3Amain+event%3Apush)
[Releases](https://github.com/aeilot/AgentBox/releases) · [Install](deploy/INSTALL.md) · [Guide](docs/guide.md) · [Security](SECURITY.md) · [简体中文](README.zh-CN.md)

**Run AI agents in exclusive Linux MicroVMs. Keep the project alive between runs.**

A **Group** owns a CPU budget, memory budget and durable objects. An **Agent** leases a MicroVM to run commands. When the lease ends, the VM can go away. Another process can reopen the Group by ID and read the results.

AgentBox runs on one Linux host. A Rust daemon coordinates QEMU/KVM, cgroup v2 and a SQLite ledger. The CLI, Python SDK and Rust SDK connect over a local Unix socket.

> [!IMPORTANT]
> **v1.0 targets controlled deployments on dedicated hosts.** Private VMs are the default. Single-use prewarming is opt-in. Same-VM snapshot reuse is experimental and limited to one trust domain. Independent security review and long-duration qualification remain open. See the [release checks](docs/qualification.md).

## Run a command

**Setting up a host?** Follow the [Linux installation guide](deploy/INSTALL.md). Release archives are available for x86-64 and AArch64. They include the daemon, systemd files, verification tools and a builder for the locked guest image.

**Already have access?** Install the [release wheel](https://github.com/aeilot/AgentBox/releases/latest) with Python 3.11+ on the host. Set the socket and credential paths supplied by the operator.

```sh
python3 -m venv .venv
.venv/bin/python -m pip install --no-index ./agentbox_runtime-1.0.0-py3-none-any.whl
. .venv/bin/activate
export AGENTBOX_SOCKET=/run/agentbox/api.sock
export AGENTBOX_TOKEN_FILE="$HOME/.config/agentbox/demo.key"

agentbox info
agentbox run -- python3 -c 'print(6 * 7)'
```

The final command prints `42`. It creates a temporary Group, runs Python in a private VM, waits for reclamation and deletes the Group. Pass `--group GROUP_ID` to use an existing project.

## Save results across leases

The first agent writes a result. A second agent reads it in a new VM. The application explicitly transfers the bytes through the Group.

```python
import asyncio

from agentbox import Client, Group


async def main():
    client = Client.from_env()
    host = await client.info()
    group = await Group.create(
        client=client, name="analysis", cpu=1, memory=host["slot_memory_mib"]
    )
    try:
        async with group.lease("writer", image=host["image"]) as writer:
            result = await writer.run(["python3", "-c", "print(sum(range(10)))"])
            if result.code:
                raise RuntimeError(result.stderr.decode(errors="replace"))
            await group.put("total", result.stdout)

        project = await Group.open(group.id, client=client)
        async with project.lease("reader", image=host["image"]) as reader:
            result = await reader.run(["cat"], stdin=await project.get("total"))
            if result.code:
                raise RuntimeError(result.stderr.decode(errors="replace"))
            print(result.stdout.decode().strip())  # 45
    finally:
        await group.delete(force=True)


asyncio.run(main())
```

The example deletes its project on exit. To keep a project, save `group.id` and delete it when the workflow finishes. Client disconnects leave persistent Groups intact.

[Python example](examples/hello.py) · [Rust example](examples/hello.rs) · [Three-agent AI Pipeline](examples/ai_pipeline.py) · [CLI and SDK reference](docs/guide.md)

## How the warm pool works

The host can prepare VMs ahead of demand. Each VM has a separate kernel, one vCPU, 512 MiB of guest memory and an ephemeral filesystem. It has no network adapter, host directory mounts or passthrough devices.

| SDK request | Host policy | After a lease |
| --- | --- | --- |
| `reuse="none"` | Private execution on any host | Destroy the VM |
| `reuse="fresh"` | Single-use pool | Destroy the VM and refill with a new one |
| `reuse="global"` | Accept the operator’s policy | Replace the VM or verify a reset from the sealed baseline |

Use `warm="required"` to wait for inventory. A fresh-only request cannot use a snapshot pool. Snapshot reuse requires explicit consent from the operator, the credential and the caller. An unconfirmed reset blocks new global leases and drains inventory until operator recovery.

![Two Groups use three exclusive MicroVMs in sequence. Revoke access, settle CPU usage, replace or verify the VM, then commit the next batch.](docs/architecture.svg)

Each VM stays in its own cgroup. The host reserves capacity once. A Group is charged from binding until revocation is confirmed. The pool accounts for preparation and reset. Unknown CPU intervals stay visible in the ledger.

## BoxLite migration

The [AI Pipeline port](docs/ai-pipeline.md) preserves all five handlers in the [pinned upstream example](https://github.com/boxlite-ai/boxlite/blob/911b12897b92ffbc34fd0d07bc355cc743e23652/examples/python/07_advanced/ai_pipeline/host.py). The coder, reviewer and tester each receive their own VM. [Run it with the installed SDK](docs/guide.md#run-the-boxlite-ai-pipeline) or use the integration tests to exercise two independent Groups under both pool policies.

The supported workload uses a fixed, diskless Linux guest. Arbitrary OCI images, network access, persistent guest volumes, shared execution, GPUs and multi-host scheduling are outside v1.

## Operate and contribute

- [Install, upgrade and roll back](deploy/INSTALL.md)
- [Manage credentials, budgets, pool recovery and monitoring](docs/guide.md)
- [Check release evidence and limitations](docs/qualification.md)
- [Build and test from source](CONTRIBUTING.md)
- [Read the changelog](CHANGELOG.md)

## License

Original AgentBox code is available under the [MIT License](LICENSE). The adapted BoxLite example and other third-party material retain their [original terms and notices](third_party/README.md).
