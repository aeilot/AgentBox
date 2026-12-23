"""Exercise real runc and runsc tasks inside private, offline AgentBox VMs."""

import asyncio
import json
import sys

from harness import ROOT, Group, Host, options
from lifecycle import expect, read_exact, rows

ROLES = ("container", "gvisor")
PROBE = """
import json,os
print(json.dumps([os.getuid(), os.getgid(), os.getpid(), os.uname().nodename,
                  os.uname().release, os.getcwd(), os.getenv('AGENT_COLOR')]))
assert not any(os.path.exists(p) for p in (
    "/run/jobs", "/runtime", "/agentbox/guest.py", "/dev/vport0p1", "/run/oci"))
"""


def configure(host, args):
    profiles = []
    for role in ROLES:
        folder = ROOT / ".build" / (args.arch + "-" + role)
        profiles.append(
            dict(
                tools=role,
                image_dir=str(folder.resolve()),
                image_digest=(folder / "digest").read_text().strip(),
                guest_memory_mib=1024,
                vcpus=1,
                slot_memory_mib=1408,
            )
        )
    path = host.root / "profiles.json"
    path.write_text(json.dumps(profiles))
    host.args.extend(["--profiles-file", path])
    return profiles


async def exercise(host, group, entry):
    role = entry["tools"]
    image = entry["image_digest"]
    spec = dict(image=image, guest_memory=1024)
    for change in (
        dict(),
        dict(isolation=role, reuse="global"),
        dict(isolation=role, sharing="shared"),
    ):
        await expect("IsolationUnavailable", group.spawn("invalid", **spec, **change))
    await expect("IsolationUnavailable", group.spawn("wrong", isolation=role, image=host.digest))
    await expect("InvalidInput", group.open_session("thread", isolation=role, **spec))
    async with group.lease(role, isolation=role) as agent:
        report = await group.stats()
        assert (
            report["agents"][0]["isolation"] == role
            and report["usage"]["reserved_bytes"] == 1408 << 20
        )
        assert (await agent.network_info())["name"] == "none"
        await expect("IsolationUnavailable", agent.start(["id"], service=True))
        assert (await agent.run(["mkdir", "src"])).code == 0
        assert (await agent.run(["missing-program"])).code == 127
        task = await agent.run(
            ["python3", "-c", PROBE], cwd="/workspace/src", env={"AGENT_COLOR": "blue"}
        )
        assert task.code == 0, task
        identity = json.loads(task.stdout)
        assert identity[:4] == [65534, 65534, 1, "agentbox-task"] and identity[-2:] == [
            "/workspace/src",
            "blue",
        ], identity
        assert ("gvisor" in identity[4]) == (role == "gvisor")
        assert (await agent.run(["ln", "-s", "src", "link"])).code == 0
        for cwd in ("/workspace/link", "/workspace/missing"):
            await expect("InvalidInput", agent.run(["pwd"], cwd=cwd))
        data = bytes(range(256)) * 1101
        task = await agent.run(["sh", "-c", "cat; printf err >&2; exit 17"], stdin=data)
        assert task.code == 17 and task.stdout == data and task.stderr == b"err", (
            task.code,
            len(task.stdout),
            task.stderr[:200],
        )
        local = host.root / (role + ".dat")
        local.write_bytes(data)
        await agent.copy_in(local, "/workspace/src/data")
        await expect("Conflict", agent.copy_in(local, "/workspace/src/data"))
        directory = host.root / (role + ".dir")
        directory.mkdir()
        (directory / "value").write_bytes(b"before")
        await agent.copy_in(directory, "/workspace/src")
        (directory / "value").write_bytes(b"after")
        await expect("Conflict", agent.copy_in(directory, "/workspace/src"))
        assert (await agent.run(["cat", "src/" + directory.name + "/value"])).stdout == b"before"
        out = host.root / (role + ".out")
        await agent.copy_out("/workspace/src/data", out)
        assert out.read_bytes() == data
        io = await agent.exec(["sh", "-c", "echo ready; sleep 60"])
        assert await read_exact(io.stdout, 6) == b"ready\n"
        assert await io.cancel() == -9
        restored = await agent.run(["cat", "src/data"])
        assert restored.code == 0 and restored.stdout == data, (
            restored.code,
            restored.stderr[:200],
        )
        print(
            "PASS ",
            role,
            identity[4],
            "private OCI, context, binary streams, files, cancellation and reuse within lease",
        )


async def cli(host, args, entry):
    env = host.env("isolated")
    env.pop("AGENTBOX_IMAGE_DIGEST")
    proc = await asyncio.create_subprocess_exec(
        sys.executable,
        "-m",
        "agentbox",
        "run",
        "--isolation",
        entry["tools"],
        *(["--allow-dev"] if args.dev else []),
        "--",
        "uname",
        "-n",
        env=env,
        stdout=asyncio.subprocess.PIPE,
    )
    out, _ = await proc.communicate()
    assert proc.returncode == 0 and out == b"agentbox-task\n", (proc.returncode, out)


async def run(args):
    host = Host(args, slots=3, pool=False)
    profiles = configure(host, args)
    with host:
        client = host.provision("isolated")
        group = await Group.create(client=client, name="policy", cpu=1, memory=1408)
        try:
            for entry in profiles:
                await exercise(host, group, entry)
                assert not await group.agents()
                await cli(host, args, entry)
        finally:
            await group.delete(force=True)
        assert not rows(host, "quarantine")
        assert len(rows(host, "bind")) == 4
        host.verify_history(host.inspect(), empty=True)
        print("PASS  CLI profile selection, no pooled or downgraded tasks, complete teardown")


if __name__ == "__main__":
    asyncio.run(run(options()))
