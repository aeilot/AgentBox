"""Client side of the disposable CI unit test. Run as a different UID from agentboxd."""

import asyncio
import os
import pwd
import socket
import struct
import sys
from pathlib import Path

from harness import AgentBoxError, Client, Group
from lifecycle import read_exact

API = "/run/agentbox/api.sock"


def peer():
    with socket.socket(socket.AF_UNIX) as connection:
        connection.settimeout(2)
        connection.connect(API)
        data = connection.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i"))
    pid, uid, _ = struct.unpack("3i", data)
    if uid in (0, os.geteuid()) or uid != pwd.getpwnam("agentbox").pw_uid:
        raise RuntimeError("expected a separate non-root service account")
    return pid


async def wait_for_daemon(client, previous=None):
    async with asyncio.timeout(45):
        while True:
            try:
                pid = peer()
                if pid != previous:
                    info = await client.info()
                    assert info["enforced"] and not info["dev"] and not info["global"]
                    return pid, info
            except AgentBoxError as err:
                if err.code not in {"Unavailable", "OutcomeUnknown"}:
                    raise
            except (FileNotFoundError, ConnectionRefusedError, ConnectionResetError):
                pass
            await asyncio.sleep(0.1)


async def main(directory):
    client = Client(API, (directory / "token").read_text().strip())
    pid, info = await wait_for_daemon(client)
    group = await Group.create(client=client, name="systemd", cpu=1, memory=768)
    try:
        agent = await group.spawn("reader", image=info["image"])
        stream = await agent.exec(["cat"])
        await stream.write(b"before\n")
        assert await read_exact(stream.stdout, 7) == b"before\n"
        # The workflow waits for this signal before running systemctl reload.
        (directory / "active").touch(exist_ok=False)
        await wait_for_daemon(client, previous=pid)
        reopened = await Group.open(group.id, client=client)
        recovered = await reopened.agent(agent.id)
        assert recovered.batch_id == agent.batch_id
        await stream.write(b"after\n")
        await stream.close_stdin()
        result = await stream.collect()
        assert result.code == 0 and result.stdout == b"after\n"
        await recovered.stop()
        report = await reopened.wait_reclaimed(agent.batch_id)
        assert report.destroyed == 1 and not report.reset_verified
    finally:
        await group.delete(force=True)
    print("PASS  installed systemd service, separate client UID, live stream across reload")


if __name__ == "__main__":
    if not __debug__:
        raise SystemExit("enable assertions")
    asyncio.run(main(Path(sys.argv[1])))
