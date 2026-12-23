"""Optional live contract. Use an installed wheel with the pinned DeerFlow harness."""

import asyncio
from functools import partial

from agentbox.deerflow import AgentBoxProvider
from deerflow.community.boxlite.box import BoxliteBox
from deerflow.sandbox.exceptions import SandboxRuntimeError
from deerflow.sandbox.lease import acquire_sandbox_client_lease

# isort: split
from harness import Host, options
from lifecycle import project

DATA = "/mnt/user-data"
PROJECT = DATA + "/workspace"
NOTE = PROJECT + "/note.txt"
UPLOAD = DATA + "/uploads/blob"


def workload(box):
    assert isinstance(box, BoxliteBox) and not box.resumed
    assert box.execute_command('printf %s "$COLOR"', env={"COLOR": "blue"}) == "blue"
    assert box.execute_command('test -z "$COLOR"') == "(no output)"
    assert box.execute_command("printf step; exit 19") == "step\nExit Code: 19"
    box.write_file(NOTE, "first\n")
    box.write_file(NOTE, "第二行\n", append=True)
    assert box.read_file(NOTE, start_line=2) == "第二行"
    payload = bytes(range(256)) * 256
    box.update_file(UPLOAD, payload)
    assert box.download_file(UPLOAD) == payload
    assert any("note.txt" in line for line in box.list_dir(PROJECT))
    assert box.glob(PROJECT, "*.txt") == ([NOTE], False)
    matches, truncated = box.grep(PROJECT, "first", literal=True)
    assert not truncated and len(matches) == 1
    assert box.execute_command("test -d /mnt/skills && echo live > /tmp/identity") == "(no output)"
    return box.execute_command("cat /run/boot_id")


async def exercise(args):
    with Host(args, slots=2, pool=False) as host:
        red = await project(host, "north", allow=False)
        blue = await project(host, "south", allow=False)
        groups = {"a": red, "b": blue}
        create = partial(
            AgentBoxProvider, groups, image=host.digest, allow_dev=args.dev, idle_s=90, lease_s=240
        )
        provider = create()
        assert provider.sandbox_network_mode() == "isolated"
        borrow = partial(acquire_sandbox_client_lease, provider, "thread", owner_prefix="live")
        try:
            try:
                await provider.acquire_async("thread", user_id="unmapped")
                raise AssertionError("expected missing binding")
            except PermissionError:
                pass
            first, other = await asyncio.gather(borrow(user_id="a"), borrow(user_id="a"))
            assert first.sandbox is other.sandbox
            a = first.sandbox
            assert provider.get_scoped(a.id, thread_id="thread", user_id="b") is None
            assert provider.get_scoped(a.id, thread_id="thread", user_id="a") is a
            boot = await asyncio.to_thread(workload, a)
            assert boot.strip() and "Error" not in boot
            await first.release()
            assert provider.get(a.id) is a and (await red.stats())["leases"]["parked"] == 0
            await other.release()
            assert provider.get(a.id) is None and a.is_closed
            assert (await red.stats())["leases"]["parked"] == 1
            assert a.execute_command("true").startswith("Error")
            print("PASS  upstream lease manager, two holders, command, upload, text, glob and grep")
            second = await borrow(user_id="b")
            assert not second.sandbox.resumed
            assert (
                second.sandbox.execute_command("test ! -e " + NOTE + " && test ! -e /tmp/identity")
                == "(no output)"
            )
            assert second.sandbox.execute_command("cat /run/boot_id") != boot
            await second.release()
            host.crash()
            host.start()
            again = await borrow(user_id="a")
            current = again.sandbox
            assert current is not a and current.id != a.id and current.resumed
            provider.release(a.id)
            assert current.execute_command("cat /run/boot_id") == boot
            assert current.execute_command("cat /tmp/identity").strip() == "live"
            assert current.read_file(NOTE) == "first\n第二行\n"
            assert current.execute_command("sleep 3", timeout=0.25).endswith("Exit Code: 124")
            assert current.execute_command("printf done") == "done"
            await again.release()
            provider.delete_thread_upload("thread", "blob", user_id="a")
            try:
                provider.delete_thread_upload("thread", "../note", user_id="a")
                raise AssertionError("expected a filename")
            except ValueError:
                pass
            final = await borrow(user_id="a")
            assert final.sandbox.execute_command("test ! -e " + UPLOAD) == "(no output)"
            assert final.sandbox.read_file(NOTE).startswith("first")
            assert (
                final.sandbox.execute_command("mkdir /mnt/user-data/uploads/dir") == "(no output)"
            )
            await final.release()
            try:
                provider.delete_thread_upload("thread", "dir", user_id="a")
                raise AssertionError("cannot remove a directory as a file")
            except SandboxRuntimeError:
                pass
            provider.delete_thread_storage("thread", user_id="b")
            assert not (await blue.stats())["leases"]["leased"]
            print(
                "PASS  private resume across restart, stale handle, separate users, timeout and deletion"
            )

            # A second application worker takes over and parks the same VM.
            # Shutting down the old worker must not destroy the newer checkout.
            replacement = create()
            try:
                leased = await acquire_sandbox_client_lease(
                    replacement, "thread", user_id="a", owner_prefix="new"
                )
                assert (
                    leased.sandbox.resumed
                    and leased.sandbox.execute_command("cat /run/boot_id") == boot
                )
                await leased.release()
                provider.shutdown()
                assert (await red.stats())["leases"]["parked"] == 1
            finally:
                replacement.shutdown()
        finally:
            provider.shutdown()
        assert not (await red.stats())["leases"]["leased"]
        assert host.inspect()["created"] == 2 and not host.inspect()["pooled_slots"]
        await red.delete()
        await blue.delete()
        history = host.verify_history(host.inspect(), empty=True)
        assert not history["active_reservations"]
        print("PASS  delayed cleanup from a previous worker leaves the next interval intact")


if __name__ == "__main__":
    asyncio.run(exercise(options()))
