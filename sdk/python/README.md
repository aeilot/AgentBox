# AgentBox for Python

Run an agent in an exclusive Linux MicroVM. Keep its results in a Group after the VM is reclaimed. The client uses Python 3.11+ and the standard library.

Install the wheel from the [AgentBox release](https://github.com/aeilot/AgentBox/releases) on the machine running `agentboxd`. Ask the host operator for a local credential. Set `AGENTBOX_SOCKET` and `AGENTBOX_TOKEN_FILE` to the socket and the private file containing that credential.

```sh
agentbox info
agentbox run -- python3 -c 'print(6 * 7)'
```

```python
import asyncio

from agentbox import Client, Group


async def main():
    client = Client.from_env()
    host = await client.info()
    group = await Group.create(client=client, name="demo", cpu=1, memory=host["slot_memory_mib"])
    try:
        async with group.lease("writer", image=host["image"]) as agent:
            result = await agent.run(["printf", "hello"])
            if result.code:
                raise RuntimeError(result.stderr.decode(errors="replace"))
            await group.put("answer", result.stdout)
        print((await group.get("answer")).decode())
    finally:
        await group.delete(force=True)


asyncio.run(main())
```

The example deletes its Group at the end. To persist results, save `group.id`, keep the Group and use `await Group.open(group_id, client=client)` from a later process.

Each lease uses a private VM by default. Request `reuse="fresh", warm="required"` to wait for a never-leased VM from a host configured for single-use warming. Same-VM snapshot reuse is experimental and restricted to a shared trust domain.

In 1.1, use `async with group.workspace("editor", image=host["image"]) as project` to check out a Group project. `await project.run(["python3", "check.py"], env={"COLOR": "blue"})` runs in `/workspace/project`. Use `await project.save()` before releasing the checkout. The [1.1 guide](https://github.com/aeilot/AgentBox/blob/main/docs/1.1.md) covers environment limits, tree transfers, versions and recovery.

See the [guide](https://github.com/aeilot/AgentBox/blob/main/docs/guide.md) and [trust model](https://github.com/aeilot/AgentBox/blob/main/SECURITY.md). The client does not install a host service or a guest image.
