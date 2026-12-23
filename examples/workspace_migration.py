"""Run the same offline Pydantic AI project on AgentBox or the reference BoxLite backend.

Use a dedicated disposable service or BOXLITE_HOME. Each run creates a unique project
and deletes only that project. No model, API key, or guest network access is needed.
"""

import argparse
import asyncio
import gc
import hashlib
import json
from importlib.metadata import version

from pydantic_ai.workspaces import Workspace, WorkspaceRef


async def exercise(provider):
    if provider == "boxlite":
        from pydantic_ai_harness.boxlite_sandbox import BoxLiteSandbox, BoxLiteSandboxBackend

        def open_backend(ref=None):
            return BoxLiteSandboxBackend(image="python:3.12-slim", ref=ref)

        async def destroy(ref):
            await BoxLiteSandbox().destroy(ref)

        async def release(backend):
            if backend.ref is not None:
                await (await backend.get_sandbox()).stop()

        package = "boxlite"
    else:
        from agentbox.pydantic_ai import AgentBoxWorkspaceBackend

        open_backend = AgentBoxWorkspaceBackend

        async def release(backend):
            await backend.release()

        async def destroy(ref):
            await AgentBoxWorkspaceBackend(ref=ref).destroy()

        package = "agentbox-runtime"

    backend = open_backend()
    try:
        workspace = Workspace(backend)
        await workspace.write_text("library.py", "def add(a, b): return a - b\n")
        await workspace.write_text("check.py", "from library import add\nassert add(3, 4) == 7\n")
        failing = await workspace.run(["python3", "-B", "check.py"])
        assert failing.exit_code == 1 and "AssertionError" in failing.stderr
        await workspace.write_text("library.py", "def add(a, b): return a + b\n")
        assert (await workspace.run("printf kept > kept.txt; exit 19", shell=True)).exit_code == 19
        ref = backend.ref
        assert ref is not None
        await release(backend)
        del workspace
        gc.collect()
        backend = open_backend(ref=WorkspaceRef(provider=ref.provider, id=ref.id))
        workspace = Workspace(backend)
        assert await workspace.read_text("kept.txt") == "kept"
        passing = await workspace.run(["python3", "-B", "check.py"])
        assert passing.exit_code == 0, passing
        assert (
            await workspace.run(["sh", "-c", 'printf %s "$COLOR"'], env={"COLOR": "blue"})
        ).stdout == "blue"
        content = await workspace.read_bytes("library.py")
        assert content == b"def add(a, b): return a + b\n"
        assert backend.ref == ref
        report = dict(
            provider=provider,
            runtime=version(package),
            framework=version("pydantic-ai-slim"),
            before=failing.exit_code,
            after=passing.exit_code,
            restored=True,
            library_sha256=hashlib.sha256(content).hexdigest(),
        )
        await release(backend)
    finally:
        if backend.ref is not None:
            await destroy(backend.ref)
    print(json.dumps(report | {"destroyed": True}, sort_keys=True))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--provider", choices=("agentbox", "boxlite"), default="agentbox")
    if not __debug__:
        parser.error("enable assertions")
    asyncio.run(exercise(parser.parse_args().provider))
