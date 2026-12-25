<h1><picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/brand/agentbox-dark.svg">
  <img src="docs/brand/agentbox.svg" alt="AgentBox" height="62">
</picture></h1>

[![Runtime checks](https://github.com/aeilot/AgentBox/actions/workflows/ci.yml/badge.svg?branch=main&event=push)](https://github.com/aeilot/AgentBox/actions/workflows/ci.yml?query=branch%3Amain+event%3Apush)
[Releases](https://github.com/aeilot/AgentBox/releases) · [Install](deploy/INSTALL.md) · [Guide](docs/guide.md) · [Architecture](docs/architecture.md) · [Security](SECURITY.md) · [简体中文](README.zh-CN.md)

**Run AI agents on Linux. Keep their projects when the VMs stop.**

AgentBox is a single-host sandbox runtime built on Rust, QEMU/KVM and cgroup v2. Create a **Group** to own budgets, files and caches. Start **Agents** inside it and choose which ones share a **Sandbox**. The host daemon handles admission, accounting and recovery.

The [mixed Group example](examples/mixed_group.py) runs a planner and coder together while the tester gets an exclusive VM. All three Agents draw from one Group budget. The [AI Pipeline](docs/ai-pipeline.md) uses three exclusive VMs.

![A Group owns durable data. Three Agents use two VMs and the host maintains a separate warm pool.](docs/architecture.svg)

> [!IMPORTANT]
> **v1.1 targets controlled deployments on dedicated Linux hosts.** Private, offline MicroVMs are the default. Single-use prewarming is opt-in. Snapshot reuse is experimental and limited to one trust domain. Independent security review and long-duration qualification remain open. See the [release checks](docs/qualification.md).

## Run a command

**Setting up a host?** Follow the [Linux installation guide](deploy/INSTALL.md). Release archives are available for x86-64 and AArch64. Verify the [release checksums](deploy/INSTALL.md#1-verify-and-build) first. The archives include the daemon, systemd files, verification tools and a builder for the locked guest image.

**Already have access?** Install the [release wheel](https://github.com/aeilot/AgentBox/releases/tag/v1.1.0) with Python 3.11+ on the host. Set the socket and credential paths supplied by the operator.

```sh
python3 -m venv .venv
.venv/bin/python -m pip install --no-index ./agentbox_runtime-1.1.0-py3-none-any.whl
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

## Choose what survives a turn

| Goal | Interface | What happens at the end |
| --- | --- | --- |
| Work on the same project in a later VM | [`group.workspace("editor")`](docs/1.1.md#keep-a-group-project-across-leases) | `await checkout.save()` publishes a version. Reopen the Group to check it out |
| Branch a dependency cache | [`group.create_volume("cache")`](docs/1.1.md#keep-named-volumes-and-fork-a-cache) | A fork shares unchanged blocks within this Group |
| Keep a live environment between calls | [`group.open_session(thread)`](docs/1.1.md#retain-a-live-private-session) | A parked VM stays charged until resumed, discarded or expired |
| Reconnect to an interactive command | [`agent.start(...)`](docs/1.1.md#reconnect-to-a-command-or-service) | Attach by ID and cursor while its lease is valid |
| Share one trusted environment | [`isolation="shared"`](docs/1.1.md#when-agents-share-one-environment) | Members share files and a UID. The last exit releases the VM |

Operators can approve [additional VM shapes, OCI applications, runc and gVisor](docs/1.1.md#approve-additional-machine-profiles). Both container runtimes run inside a private MicroVM. [Named services](docs/1.1.md#connect-an-approved-service), [Chromium and X11](docs/1.1.md#run-chromium-or-a-virtual-desktop) and the [scoped remote gateway](docs/1.1.md#run-a-scoped-remote-command) each require explicit setup.

## How the warm pool works

The host can prepare VMs before a Group requests them. The primary profile has one vCPU, 512 MiB of guest memory and a 768 MiB host reservation. Each VM has its own kernel. Warm inventory is offline, carries no tenant files and must match the requested profile and policy.

| SDK request | Host policy | After a lease |
| --- | --- | --- |
| `reuse="none"` | Private execution on any host | Destroy the VM |
| `reuse="fresh"` | Single-use pool | Destroy the VM and refill with a new one |
| `reuse="global"` | Accept the operator’s policy | Replace the VM or verify a reset from the sealed baseline |

Use `warm="required"` to wait for inventory. A fresh-only request cannot use a snapshot pool. Snapshot reuse requires explicit consent from the operator, the credential and the caller. An unconfirmed reset blocks new global leases and drains inventory until operator recovery.

![Two Groups use three exclusive MicroVMs in sequence. Revoke access, settle CPU usage, replace or verify the VM, then commit the next batch.](docs/pool-handoff.svg)

Each VM stays in its own cgroup. The host reserves capacity once. A Group is charged from binding until revocation is confirmed. The pool accounts for preparation and reset. Unknown CPU intervals stay visible in the ledger.

In one [AArch64 KVM trial](docs/latency.md), the median private spawn took 945 ms and claiming an already-ready single-use VM took 3.66 ms. The median wait for a ready replacement was 999 ms. The trial used one slot and 20 requests per policy.

## Apple Silicon benchmarks

On one Apple M4, the [direct Virtualization.framework (VZ) worker](apple/README.md#faster-cold-boot-on-direct-vz) with the opt-in Linux guest started faster than BoxLite 0.17.4 in **24 of 24 cold pairs**. Median startup fell by **6.0%** and median time through destruction by **30.2%** against its paired baseline. [GuardedHVF](https://github.com/aeilot/GuardedHVF) reduced median lifecycle time by **42.8%** in a separate 12-pair run. Both Mac paths build from source. The v1.1 packages target Linux.

| Runtime | Cold spawn | Execute | Reclaim | Total |
| --- | ---: | ---: | ---: | ---: |
| AgentBox + GuardedHVF | **106.5 ms** | 21.1 ms | 5.7 ms | **133.9 ms** |
| BoxLite paired with GuardedHVF | 150.3 ms | 25.1 ms | 62.9 ms | 234.0 ms |
| AgentBox + direct VZ with boot seed | **134.1 ms** | 20.9 ms | 5.4 ms | **160.4 ms** |
| BoxLite paired with VZ | 142.7 ms | 24.8 ms | 62.8 ms | 229.7 ms |

Each command used a new, exclusive, offline VM with 1 vCPU and 512 MiB. The same CPython 3.12.16 probe wrote and verified 128 KiB. Services and image caches were ready. Each run excluded one warmup pair, alternated order and used no standby VM or snapshot. Each column reports its own median. The [VZ analysis](docs/evidence/apple-vz-startup/README.md) traces the earlier 43.7 ms deficit to guest boot and documents the security checks.

A separate [direct VZ versus GuardedHVF study](docs/evidence/apple-vz-framework/README.md) measured **130.77 ms** and **101.79 ms** median cold spawn respectively. Managed GuardedHVF started faster in all 24 pairs. The VZ development profile used a smaller dedicated kernel. A separate six-pair trace put 86.28 of 86.87 ms inside the wait for the VZ callback.

Against Apple's [Containerization](https://github.com/apple/containerization) 0.61.0 framework, the direct VZ path started faster in **24 of 24 pairs**:

| Path on the same daemon | Cold spawn | First correct result | Total |
| --- | ---: | ---: | ---: |
| Direct VZ, lean guest with boot seed | **133.4 ms** | **155.6 ms** | **160.8 ms** |
| Containerization worker, common guest | 194.1 ms | 216.1 ms | 221.6 ms |

Most of this lead comes from the smaller guest. With the same guest on both sides, direct VZ was 3.0 ms faster at the paired median. Both paths use Virtualization.framework. Apple's `container` command was [not measured](docs/evidence/apple-containerization-cold/README.md).

For eight sequential leases, GuardedHVF averaged **1,055 ms** with a new VM each time versus **1,889 ms** for BoxLite. Its experimental snapshot cycle took **936 ms** versus **1,908 ms** in a separate comparison. Each batch ran in both orders from empty inventory back to empty. Snapshot reuse is restricted to one trust domain. These short runs measure one host.

Single-use pools now start a replacement as soon as a VM is leased, if the host has spare capacity. On direct VZ, eight short leases from a pool of one fell from **1,558 ms** to **1,395 ms**, and all 24 paired batches of two to eight leases finished sooner. The command itself took 24.8 ms in place of 22.0 ms beside the booting replacement. For commands this short, a new VM each time was still faster at 1,279 ms. See the [refill trial](docs/evidence/apple-pool-refill/README.md).

[VZ results and reproduction](docs/evidence/apple-vz-startup/README.md) · [Containerization comparison](docs/evidence/apple-containerization-cold/README.md) · [GuardedHVF results](docs/evidence/apple-guarded/README.md) · [Run the comparison](apple/README.md#cold-starts-and-contiguous-short-batches) · [Deploy GuardedHVF on a controlled Mac](docs/apple-hvf.md)

## BoxLite migration

The [AI Pipeline port](docs/ai-pipeline.md) preserves all five handlers in the [pinned upstream example](https://github.com/boxlite-ai/boxlite/blob/911b12897b92ffbc34fd0d07bc355cc743e23652/examples/python/07_advanced/ai_pipeline/host.py). The coder, reviewer and tester each receive their own VM. [Run it with the installed SDK](docs/guide.md#run-the-boxlite-ai-pipeline) or use the integration tests to exercise two independent Groups under both pool policies.

The [Python migration adapter](docs/1.1.md#migrate-python-command-callers) covers selected Box, SimpleBox and CodeBox operations with an explicit Group and approved image mappings. The [Pydantic AI comparison](docs/1.1.md#reproduce-the-framework-comparison) repairs a project, releases the VM and reopens the files. The [DeerFlow provider](docs/1.1.md#connect-deerflow-to-a-retained-session) retains the original VM between turns.

Applications that depend on live host mounts, unapproved images, arbitrary internet access or full VM import still need changes. GPUs and multi-host scheduling are outside this release.

## Operate and contribute

- [Explore the 1.1 API](docs/1.1.md) and [Go, Node.js and C clients](docs/bindings.md)
- [Install, upgrade and roll back](deploy/INSTALL.md)
- [Manage credentials, budgets, pool recovery and monitoring](docs/guide.md)
- [Check release evidence and limitations](docs/qualification.md)
- [Build and test from source](CONTRIBUTING.md)
- [Read the changelog](CHANGELOG.md)

## License

Original AgentBox code is available under the [MIT License](LICENSE). The adapted BoxLite example and other third-party material retain their [original terms and notices](third_party/README.md).
