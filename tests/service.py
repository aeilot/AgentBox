"""Live Linux supervisor test. Only target the control-plane child of our temporary unit."""

import asyncio
import os
import signal
import socket
import struct
import sys
from pathlib import Path

from harness import ROOT, AgentBoxError, Group, Host, options
from lifecycle import read_exact, rows


def daemon_peer(host):
    """Keep the PID check and signal tied to the same kernel process."""
    with socket.socket(socket.AF_UNIX) as client:
        client.connect(str(host.socket))
        peer = client.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i"))
    pid, uid, _ = struct.unpack("3i", peer)
    if pid <= 1 or uid != os.geteuid():
        raise RuntimeError("unexpected daemon peer")
    fd = os.pidfd_open(pid)
    try:
        stat = Path(f"/proc/{pid}/stat").read_text()
        ppid = int(stat.rsplit(") ", 1)[1].split()[1])
        if ppid != host.proc.pid or not os.path.samefile(f"/proc/{pid}/exe", host.daemon):
            raise RuntimeError("not the daemon started by our temporary supervisor")
        return fd
    except BaseException:
        os.close(fd)
        raise


async def wait_for_recovery(host, group, starts):
    async with asyncio.timeout(20):
        while True:
            if host.proc.poll() is not None:
                raise RuntimeError("supervisor exited before reattachment")
            if len(rows(host, "start")) >= starts:
                try:
                    return await Group.open(group.id, client=host.client("supervised"))
                except AgentBoxError as err:
                    if err.code not in {"Unavailable", "OutcomeUnknown"}:
                        raise
            await asyncio.sleep(0.1)


async def exercise(host):
    client = host.provision("supervised", allow=False)
    info = await client.info()
    assert info["enforced"] and not info["dev"] and not info["global"]
    group = await Group.create(client=client, name="service", cpu=1, memory=768)
    await group.put("record", b"committed")
    agent = await group.spawn("reader", image=host.digest)
    stream = await agent.exec(["cat"])
    await stream.write(b"first\n")
    assert await read_exact(stream.stdout, 6) == b"first\n"
    reload = await asyncio.create_subprocess_exec(
        sys.executable,
        "-I",
        ROOT / "deploy/delegated.py",
        "reload",
        str(host.proc.pid),
        host.socket,
    )
    assert await reload.wait() == 0
    assert len(rows(host, "start")) == 2
    refreshed = await wait_for_recovery(host, group, 2)
    assert (await refreshed.agent(agent.id)).batch_id == agent.batch_id
    await stream.write(b"after handoff\n")
    assert await read_exact(stream.stdout, 14) == b"after handoff\n"
    process = daemon_peer(host)
    try:
        signal.pidfd_send_signal(process, signal.SIGKILL)
    finally:
        os.close(process)
    # The supervisor delays its first restart. Do not start a replacement in the test.
    await stream.write(b"same stream\n")
    assert await read_exact(stream.stdout, 12) == b"same stream\n"
    reopened = await wait_for_recovery(host, group, 3)
    assert await reopened.get("record") == b"committed"
    recovered = await reopened.agent(agent.id)
    assert recovered.batch_id == agent.batch_id
    await stream.write(b"after recovery\n")
    await stream.close_stdin()
    result = await stream.collect()
    assert result.code == 0 and result.stdout == b"after recovery\n"
    await recovered.stop()
    report = await reopened.wait_reclaimed(agent.batch_id)
    assert report.destroyed == 1 and not report.reset_verified
    await reopened.delete()
    assert len(rows(host, "start")) == 3
    assert len(rows(host, "prepared")) == len(rows(host, "exec")) == 1
    assert host.inspect()["reserved_mib"] == 0
    print("PASS  planned handoff and crash recovery, one VM, one command, no replay")


def main():
    args = options()
    if args.dev or not args.cgroup_root or not __debug__:
        raise SystemExit("run with assertions enabled in a delegated Linux control/slots tree")
    sys.path.insert(0, str(ROOT / "deploy"))
    from delegated import delegated_root

    if not os.path.samefile(delegated_root(), args.cgroup_root):
        raise SystemExit("test root is not the delegated slots subtree")
    host = Host(args, slots=1, pool=False)
    # delegated.py service discovers the same root and supplies --cgroup-root itself.
    host.args = [
        sys.executable,
        "-I",
        ROOT / "deploy/delegated.py",
        "service",
        *host.args[: host.args.index("--cgroup-root")],
    ]
    with host:
        asyncio.run(exercise(host))


if __name__ == "__main__":
    main()
