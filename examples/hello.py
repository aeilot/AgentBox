"""Run a command in an exclusive, single-use VM and persist its output."""

import asyncio

from agentbox import Client, Group


async def main():
    client = Client.from_env()
    info = await client.info()
    group = await Group.create(client=client, name="hello", cpu=1, memory=info["slot_memory_mib"])
    try:
        agent = await group.spawn("writer", image=info["image"])
        result = await agent.run(["python3", "-c", "import platform; print(platform.release())"])
        if result.code:
            raise RuntimeError(result.stderr.decode(errors="replace"))
        await group.put("guest-kernel", result.stdout)
        await agent.stop()
        print(await group.wait_reclaimed(agent.batch_id))
        reopened = await Group.open(group.id, client=client)
        print("Guest kernel", (await reopened.get("guest-kernel")).decode().strip())
    finally:
        await group.delete(force=True)


if __name__ == "__main__":
    asyncio.run(main())
