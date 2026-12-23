"""Opt-in, installed-wheel checks from the real Pydantic AI contract suite.

Run via tests/framework.py --contracts on an isolated KVM host. The adapter
admits one foreground operation at a time and only persists ordinary trees.
"""

import pytest
from agentbox.pydantic_ai import AgentBoxWorkspaceBackend
from pydantic_ai.workspaces.conformance import WorkspaceBackendSuite


@pytest.fixture(scope="module")
def anyio_backend():
    return "asyncio"


@pytest.fixture(scope="module")
async def shared(anyio_backend):
    backend = AgentBoxWorkspaceBackend()
    try:
        yield backend
    finally:
        await backend.destroy()


class TestAgentBox(WorkspaceBackendSuite):
    @pytest.fixture
    def backend(self, shared):
        return shared

    @pytest.fixture
    async def fresh_backend(self):
        created = []

        def create():
            created.append(AgentBoxWorkspaceBackend())
            return created[-1]

        try:
            yield create
        finally:
            for backend in created:
                await backend.destroy()
