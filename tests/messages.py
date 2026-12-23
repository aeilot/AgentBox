"""Pipeline failures and a daemon crash inside a real, nested guest call."""

import asyncio
import importlib.util
from contextlib import contextmanager
from io import StringIO
from uuid import uuid4

from harness import Host, options
from lifecycle import project, rows


@contextmanager
def observe():
    import logging

    logger = logging.getLogger("agentbox.orchestration")
    buf = StringIO()
    stream = logging.StreamHandler(buf)
    logger.setLevel(logging.INFO)
    logger.propagate = False
    logger.addHandler(stream)
    try:
        yield buf
    finally:
        logger.removeHandler(stream)


def variant(root, text):
    # Source inspection in bind() must see a real file, even for modified inputs.
    path = root / f"case_{uuid4().hex}.py"
    path.write_text(text)
    spec = importlib.util.spec_from_file_location(path.stem, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


async def run(host, group, source, observe_crash=False):
    module = variant(host.root, source)
    batch = uuid4().hex
    with observe() as log:
        task = asyncio.create_task(module.run_round(group, host.profile, batch))
        if observe_crash:
            async with asyncio.timeout(30):
                while "Running tests from reviewer" not in log.getvalue():
                    if task.done():
                        raise AssertionError(task.result())
                    await asyncio.sleep(0.01)
            host.crash()
            await asyncio.to_thread(host.start)
        result = await asyncio.wait_for(task, 55)
        messages = log.getvalue()
    report = await group.wait_reclaimed(batch)
    assert report.reset_verified == 3 and not report.destroyed, report
    return result, messages


async def suite(host, source):
    group = await project(host, "pipeline")
    await group.prewarm(count=3, **host.profile)
    for data, reason in (("", "Empty code"), ("x = 1", "No function definition found")):
        changed = source.replace('"code": generated_code,', f'"code": {data!r},')
        result, log = await run(host, group, changed)
        assert result == {"status": "failed", "reason": reason}, result
        assert "Running tests from reviewer" not in log
    bad = source.replace("fibonacci(20) == 6765", "fibonacci(20) == 123")
    result, log = await run(host, group, bad)
    assert result["status"] == "failed" and result["reason"].startswith("Tests failed:")
    assert "Test assertion failed" in log
    print("PASS  two reviewer rejections, failing guest assertion, non-success terminal events")
    slow = source.replace(
        "                namespace = {}",
        "                import time\n"
        "                time.sleep(4)\n                namespace = {}",
    )
    result, log = await run(host, group, slow, observe_crash=True)
    assert result["status"] == "success"
    assert log.count("All tests passed!") == 1 and log.count("Running tests from reviewer") == 1
    assert "Pipeline complete: success" in log and "Pipeline succeeded!" in log
    assert len(rows(host, "exec")) == 12 and len(rows(host, "reserve")) == 3
    await group.delete()
    print("PASS  daemon restarted during nested reviewer → tester call, exactly one test execution")


if __name__ == "__main__":
    args = options()
    with Host(args) as host:
        asyncio.run(suite(host, args.pipeline.read_text()))
