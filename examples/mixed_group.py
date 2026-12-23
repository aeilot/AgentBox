"""Two cooperating Agents share a VM. A private tester receives only their result."""

import asyncio
from uuid import uuid4

from agentbox import Client, Group


async def checked(agent, argv, **kwargs):
    result = await agent.run(argv, **kwargs)
    if result.code:
        raise RuntimeError(f"{agent.name} exited {result.code}: {result.stderr!r}")
    return result.stdout


async def main():
    client = Client.from_env()
    host = await client.info()
    image = host["image"]
    slot = host["slot_memory_mib"]
    group = await Group.create(client=client, name=f"build-{uuid4().hex}", cpu=2, memory=2 * slot)
    try:
        async with (
            group.lease("planner", image=image, isolation="shared") as planner,
            group.lease("coder", image=image, isolation="shared") as coder,
            group.lease("tester", image=image, isolation="microvm") as tester,
        ):
            await checked(planner, ["sh", "-c", "printf '10 20 30' >plan"])
            total = await checked(
                coder,
                ["python3", "-c", "print(sum(map(int, open('plan').read().split())))"],
            )
            # The tester has no shared filesystem with the other two Agents.
            await checked(tester, ["test", "!", "-e", "plan"])
            await checked(tester, ["python3", "-c", "assert int(input()) == 60"], stdin=total)
            await group.put("verified-total", total)
            stats = await group.stats()
            print(f"{len(stats['agents'])} Agents on {stats['leases']['leased']} VMs")

        project = await Group.open(group.id, client=client)
        print("Verified total", (await project.get("verified-total")).decode().strip())
        print("Reserved bytes", (await project.stats())["usage"]["reserved_bytes"])
    finally:
        await group.delete(force=True)


if __name__ == "__main__":
    asyncio.run(main())
