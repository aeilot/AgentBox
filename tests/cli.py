"""End-to-end product CLI, upgrade-safe object accounting and lease cleanup."""

import asyncio
import json
import subprocess
import sys

from harness import Group, Host, options
from lifecycle import expect
from policies import metrics


async def objects(host, gid):
    first = await Group.open(gid, client=host.client("one"))
    other = host.client("two")
    second = await Group.create(client=other, name="project", cpu=1, memory=768)
    await expect("NotFound", other.request("artifacts", group=gid))
    await expect("NotFound", other.request("remove", group=gid, key="data"))
    block = b"w" * 131072
    await asyncio.gather(*(first.put(f"block-{i}", block) for i in range(8)))
    await expect("StorageCapacityExceeded", second.put("a", b"1"))
    assert host.pool_status()["artifact_budget_bytes"] == 1024 * 1024
    assert metrics(host)["agentbox_host_artifact_bytes"] == 1024 * 1024
    host.crash()
    host.start()
    assert host.inspect()["artifact_bytes"] == 1024 * 1024
    await expect("StorageCapacityExceeded", second.put("b", b"1"))
    assert await first.remove("block-3", request_id="remove-3")
    assert not await first.remove("block-3")
    await first.put("block-3", b"replaced")
    assert await first.remove("block-3", request_id="remove-3")
    assert await first.get("block-3") == b"replaced"
    await second.put("a", block[:-8])
    await expect("StorageCapacityExceeded", first.put("more", b"x"))
    await second.delete()
    await first.put("more", b"x")
    assert (await first.stats())["usage"]["artifact_count"] == 9
    assert host.inspect()["artifact_bytes"] == 7 * len(block) + 9


def main():
    args = options()
    host = Host(args, slots=1, pool=False)
    host.args.extend(["--artifact-budget-mib", "1"])
    with host:
        host.provision("one", allow=False)
        host.provision("two", allow=False)
        env = host.env("one")

        def call(*argv, input_data=b"", status=0):
            result = subprocess.run(
                [sys.executable, "-m", "agentbox", *argv],
                env=env,
                input=input_data,
                capture_output=True,
                timeout=90,
            )
            assert result.returncode == status, (argv[:2], result.returncode, result.stderr[:400])
            return result

        def control(*argv, **kwargs):
            return json.loads(call(*argv, **kwargs).stdout)

        def denied(code, *argv):
            error = call(*argv, status=125)
            assert error.stdout == b"" and json.loads(error.stderr)["error"]["code"] == code

        info = control("info")
        assert info["version"] == 1
        assert info["capabilities"]["exec_context"] == 1
        assert info["runtime_version"] in call("--version").stdout.decode()
        assert info["artifact_limits"]["object_bytes"] == 131072
        flags = ["--allow-dev"] if args.dev else []
        for bad in (["--env", "KEY"], ["--env", "KEY=one", "--env", "KEY=two"]):
            result = call("run", *flags, *bad, "--", "id", status=2)
            assert b"KEY=one" not in result.stderr
        if args.dev:
            denied("IsolationUnavailable", "run", "--", "id")
        denied("IsolationUnavailable", "run", *flags, "--image", "wrong", "--", "id")
        assert control("groups") == []
        created = control("create", "project", "--request-id", "project-create")
        assert control("create", "project", "--request-id", "project-create") == created
        gid = created["id"]
        resize = ["resize", gid, "--version", "1", "--cpu", "2", "--request-id", "budget"]
        assert control(*resize)["version"] == control(*resize)["version"] == 2
        data = b"a\x00b\xff\n"
        assert control("put", gid, "data", input_data=data) == {"bytes": len(data)}
        assert call("get", gid, "data").stdout == data
        assert control("artifacts", gid) == [{"key": "data", "bytes": len(data)}]
        assert control("remove", gid, "data") == {"removed": True}
        denied("NotFound", "get", gid, "data")
        asyncio.run(objects(host, gid))
        command = call(
            "run",
            *flags,
            "--group",
            gid,
            "--input",
            "-",
            "--cwd",
            "/workspace",
            "--env",
            "COLOR=blue=a",
            "--env",
            "EMPTY=",
            "--",
            "sh",
            "-c",
            'cat; echo "$PWD/$COLOR/${EMPTY-x}" >&2; exit 13',
            status=13,
            input_data=data,
        )
        assert command.stdout == data and command.stderr == b"/workspace/blue=a/\n"
        assert control("stats", gid)["agents"] == []
        assert call("run", *flags, "--", "printf", "ok").stdout == b"ok"
        assert [g["id"] for g in control("groups")] == [gid]
        delete = ["delete", gid, "--request-id", "project-delete"]
        assert control(*delete) == control(*delete) == {"deleted": True}
        assert control("groups") == []
        report = host.inspect()
        assert report["artifact_bytes"] == report["slots"] == 0
        assert report["created"] == report["destroyed"] == 2
        host.verify_history(report, empty=True)
        print("PASS  CLI, binary I/O, budget contention, crash recovery, replay and cleanup")


if __name__ == "__main__":
    main()
