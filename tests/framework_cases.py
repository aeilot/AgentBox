"""Behavioral comparisons using a real Workspace and the installed AgentBox provider."""

import asyncio
import warnings

from agentbox import Client
from agentbox.pydantic_ai import AgentBoxWorkspaceBackend
from pydantic_ai.workspaces import (
    Workspace,
    WorkspaceOutputLimitError,
    WorkspaceRef,
    WorkspaceTimeoutError,
    WorkspaceUnavailableError,
)


async def main():
    backend = AgentBoxWorkspaceBackend(env={"IFS": ":"})
    assert backend.ref is None
    try:
        first, second = await asyncio.gather(backend.get_sandbox(), backend.get_sandbox())
        assert first.id == second.id
        work = Workspace(backend)
        await work.write_bytes("src/bytes.bin", b"\x00\xff" * 65540)
        assert await work.read_bytes("src/bytes.bin") == b"\x00\xff" * 65540
        with warnings.catch_warnings(record=True) as captured:
            warnings.simplefilter("always")
            assert (await work.run(["chmod", "000", "src/bytes.bin"])).exit_code == 0
            assert any("unreadable entries" in str(item.message) for item in captured)
        assert backend.pending_changes
        try:
            await backend.release()
        except PermissionError:
            pass
        else:
            raise AssertionError("uncommitted edits lost on release")
        assert (await work.run(["chmod", "600", "src/bytes.bin"])).exit_code == 0
        assert not backend.pending_changes
        assert (await work.run(["pwd"], cwd="src")).stdout.endswith("/project/src\n")
        result = await work.run(["/bin/echo", "a b"])
        assert result.stdout == "a b\n"
        assert (await work.run(["ls"], env={"PATH": "/not-present"})).exit_code == 127
        assert (await work.run(["-n"])).exit_code == 127
        assert (await work.run(["sh", "-c", "kill -9 $$"])).exit_code == 137
        try:
            await work.run(
                "echo started; sleep 60 & echo $! > /tmp/child; exec sleep 61",
                shell=True,
                timeout=1,
            )
        except WorkspaceTimeoutError as exc:
            assert exc.stdout == "started\n"
        else:
            raise AssertionError("timeout not reported")
        child = (await work.run(["cat", "/tmp/child"])).stdout.strip()
        assert (
            await work.run(["sh", "-c", 'test ! -e "/proc/$1/stat"', "sh", child])
        ).exit_code == 0
        try:
            await work.run(["yes", "x"], timeout=30)
        except WorkspaceOutputLimitError as exc:
            assert exc.limit == 10 << 20 and exc.stdout == "x\n" * 32768
        else:
            raise AssertionError("output limit not reported")
        ref = backend.ref
        await first.stop()
        assert await work.read_bytes("src/bytes.bin") == b"\x00\xff" * 65540
        assert (await backend.get_sandbox()).id != first.id
        assert backend.ref == ref
        slow = asyncio.create_task(backend.run(["sleep", "60"]))
        await asyncio.sleep(0.25)
        slow.cancel()
        try:
            await slow
        except asyncio.CancelledError:
            pass
        else:
            raise AssertionError("command did not cancel")
        assert (await backend.run(["true"])).exit_code == 0
        await backend.release()
        print(
            "PASS  real Pydantic commands, byte files, output preview, timeout, cancellation and cold reattach"
        )
        try:
            AgentBoxWorkspaceBackend(ref=WorkspaceRef(provider="boxlite", id=ref.id))
        except ValueError:
            pass
        else:
            raise AssertionError("foreign provider accepted")
        other = WorkspaceRef(provider="agentbox", id=ref.id[:33] + "0" * 32)
        try:
            await AgentBoxWorkspaceBackend(ref=other).destroy()
        except WorkspaceUnavailableError:
            pass
        else:
            raise AssertionError("wrong project identity accepted")
    finally:
        await backend.destroy()
    await backend.destroy()
    try:
        await AgentBoxWorkspaceBackend(ref=ref).working_dir()
    except WorkspaceUnavailableError:
        pass
    else:
        raise AssertionError("destroyed reference recreated")
    assert not await Client.from_env().groups()
    initial = AgentBoxWorkspaceBackend()
    boot = asyncio.create_task(initial.get_sandbox())
    await asyncio.sleep(0.05)
    boot.cancel()
    try:
        await boot
    except asyncio.CancelledError:
        pass
    else:
        await initial.destroy()
        raise AssertionError("expected cancelled creation")
    assert not await Client.from_env().groups()
    print("PASS  reference scoping, idempotent destruction, cancelled first boot cleanup")


if __name__ == "__main__":
    asyncio.run(main())
