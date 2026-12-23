"""Cross-UID shutdown boundary on the installed service and a live private stream."""

import asyncio
import sys
from pathlib import Path

from harness import AgentBoxError, Client, Group
from installed import API, wait_for_daemon
from lifecycle import expect, read_exact


async def main(directory):
    private, pooled = [
        Client(API, (directory / token).read_text().strip()) for token in ("token", "global")
    ]
    _, info = await wait_for_daemon(private)
    policy = await pooled.info()
    assert policy["pool_strategy"] == "replace" and policy["landlock_scoped"]
    a = await Group.create(client=private, name="private", cpu=1, memory=768)
    b = await Group.create(client=pooled, name="pooled", cpu=1, memory=768)
    try:
        profile = dict(reuse="fresh", image=info["image"], warm="required")
        await expect("PermissionDenied", a.spawn("denied", **profile))
        static = await a.spawn("unaffected", image=info["image"])
        public = await b.spawn("pooled", **profile)
        cat = await static.exec(["cat"])
        pending = await public.exec(["cat"])
        for stream in (cat, pending):
            await stream.write(b"before")
            assert await read_exact(stream.stdout, 6) == b"before"
        (directory / "pooled").touch(exist_ok=False)
        # An operator in a different unit drains first, then escalates to
        # an emergency pause after this client confirms both streams work.
        async with asyncio.timeout(20):
            while (await pooled.info())["global"]:  # noqa: ASYNC110 - external service
                await asyncio.sleep(0.05)
        await expect("PermissionDenied", b.spawn("during", **profile))
        for stream in (cat, pending):
            await stream.write(b"drain")
            assert await read_exact(stream.stdout, 5) == b"drain"
        (directory / "draining").touch(exist_ok=False)
        async with asyncio.timeout(20):
            try:
                await pending.wait()
            except AgentBoxError as error:
                assert error.code in {"StaleLease", "OutcomeUnknown"}
            else:
                raise AssertionError("unexpected successful completion after pool pause")
        assert not (await pooled.info())["global"]
        receipt = await b.wait_reclaimed(public.batch_id)
        assert receipt.destroyed == 1 and receipt.reset_verified == 0
        await expect("PermissionDenied", b.spawn("blocked", **profile))
        await cat.write(b"after")
        await cat.close_stdin()
        result = await cat.collect()
        assert result.stdout == b"after" and result.code == 0
        await static.stop()
        assert (await a.wait_reclaimed(static.batch_id)).destroyed == 1
    finally:
        await a.delete(force=True)
        await b.delete(force=True)
    print("PASS  cross-UID maintenance then emergency pool fence, private execution preserved")


if __name__ == "__main__":
    if not __debug__:
        raise SystemExit("enable assertions")
    asyncio.run(main(Path(sys.argv[1])))
