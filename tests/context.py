"""W1. Per-command context, binary streams and request identity on real guests."""

import asyncio
import json
import os

from harness import Host, options
from lifecycle import expect, project, read_exact, rows


async def exercise(host):
    group = await project(host, "developer", allow=False)
    os.environ["AGENTBOX_CONTEXT_TEST"] = "local-only"
    async with group.lease("editor", image=host.digest) as agent:
        probe = [
            "python3",
            "-c",
            "import os,sys,json; print(json.dumps([os.getcwd(),os.getenv('COLOR'),"
            "os.getenv('EMPTY'),os.getenv('AGENTBOX_CONTEXT_TEST'),sys.argv[1:]]))",
            "",
            "a b",
            "$LANG",
        ]
        assert (await agent.run(["mkdir", "src"])).code == 0
        cwd = "/workspace/src"
        env = {"COLOR": "蓝=blue", "EMPTY": ""}
        ctx = dict(cwd=cwd, env=env, request_id="color")
        first = await agent.run(probe, **ctx)
        assert first.code == 0 and json.loads(first.stdout) == [cwd, "蓝=blue", "", None, probe[3:]]
        await expect(
            "OutcomeUnknown", agent.exec(probe, **(ctx | {"env": dict(reversed(env.items()))}))
        )
        for change in ({"cwd": "/workspace"}, {"env": {"COLOR": "green"}}):
            await expect("Conflict", agent.exec(probe, **(ctx | change)))
        assert json.loads((await agent.run(probe)).stdout) == [
            "/workspace",
            None,
            None,
            None,
            probe[3:],
        ]
        command = [
            "python3",
            "-c",
            "import os;os.write(1,b'a\\x00');os.write(2,b'b\\x00');exit(19)",
        ]
        result = await agent.run(command, cwd=cwd, env=env)
        assert (result.stdout, result.stderr, result.code) == (b"a\0", b"b\0", 19)
        assert (await agent.run(["ls"], env={"PATH": "/not-present"})).code == 127
        assert (await agent.run(["/bin/echo", "a b"], env={"IFS": ":"})).stdout == b"a b\n"

        before = len(rows(host, "exec"))
        for path in (
            "",
            ".",
            "/workspace/",
            "/workspace/..",
            "/workspace2",
            "/tmp",
            "/workspace//src",
        ):
            await expect("InvalidInput", agent.run(["touch", "/workspace/wrong"], cwd=path))
        for invalid in (
            {"AGENTBOX_TEST": "x"},
            {"PYTHONPATH": "src"},
            {"HOME": "/tmp"},
            {"A=B": "x"},
            {"1a": "x"},
            {"Ü": "x"},
            {"A": "\0"},
            {"A": "字" * 1366},
            {"A" * 65: "x"},
            {f"V{i}": "" for i in range(33)},
            {f"V{i}": "x" * 4096 for i in range(4)},
        ):
            await expect("InvalidInput", agent.run(["touch", "/workspace/wrong"], env=invalid))
        await expect("InvalidInput", agent.exec(["echo", "x" * 65518], env=env))
        assert len(rows(host, "exec")) == before

        assert (await agent.run(["ln", "-s", "/tmp", "link"])).code == 0
        for path in ("missing", "link", "link/dir") * 4:
            await expect(
                "InvalidInput", agent.run(["touch", "/workspace/wrong"], cwd="/workspace/" + path)
            )
        assert (await agent.run(["sh", "-c", "test ! -e wrong"])).code == 0
        for cancel in (True, False):
            io = await agent.exec(
                ["sh", "-c", "echo ready; sleep 60"],
                cwd=cwd,
                env=env,
                timeout_s=30 if cancel else 1,
            )
            assert await read_exact(io.stdout, 6) == b"ready\n"
            assert (await io.cancel() if cancel else await io.wait()) == -9
        assert (await agent.run(["pwd"])).stdout == b"/workspace\n"
        assert "蓝=blue" not in json.dumps(host.audit(), ensure_ascii=False)
    await group.delete()
    history = host.inspect()
    assert history["created"] == history["destroyed"] == 1
    host.verify_history(history, empty=True)
    print("PASS  W1 argv, context, binary exit, rejection, cancellation, timeout, no replay")


if __name__ == "__main__":
    with Host(options(), slots=1, pool=False) as host:
        asyncio.run(exercise(host))
