"""Group owns durable resources. Agent handles are unique to one lease."""

import asyncio
import base64
import hashlib
import re
from collections.abc import AsyncIterator, Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Sequence

from . import tree, visual
from .archive import WorkspaceArchive, upload
from .jobs import Job
from .network import publish
from .transport import AgentBoxError, Client, Completed, Execution, request_key, require_capability
from .volume import Volume
from .workspace import Workspace, download


def _context(argv, cwd, env):
    if isinstance(argv, (str, bytes)):
        raise TypeError("argv must be a sequence of strings")
    context = {}
    if cwd is not None:
        if not isinstance(cwd, str):
            raise TypeError("cwd must be a string")
        context["cwd"] = cwd
    if env is not None:
        if not isinstance(env, Mapping):
            raise TypeError("env must be a string mapping")
        values = dict(env)
        if not all(isinstance(k, str) and isinstance(v, str) for k, v in values.items()):
            raise TypeError("env must be a string mapping")
        if values:
            context["env"] = values
    return context


def memory_mib(value: str | int) -> int:
    if type(value) is int and value > 0:
        return value
    if isinstance(value, str) and (m := re.fullmatch(r"([1-9][0-9]*)(MiB|GiB)", value)):
        return int(m[1]) * (1024 if m[2] == "GiB" else 1)
    raise ValueError("expected a positive integer MiB value or a MiB/GiB string")


def select_profile(
    info: dict,
    image: str | None,
    vcpus: int | None,
    guest_memory: str | int | None,
    network="none",
    isolation="microvm",
) -> dict:
    """Select one approved profile. Never pick a digest by list order."""
    if isolation == "shared":
        isolation = "microvm"
    if isolation not in ("container", "gvisor"):
        if image is None:
            image = info["image"]
        if vcpus is None:
            vcpus = 1
        if guest_memory is None:
            guest_memory = 512
    guest_mib = memory_mib(guest_memory) if guest_memory is not None else None
    if vcpus is not None and (type(vcpus) is not int or vcpus <= 0):
        raise ValueError("expected positive integer vcpus")
    options = info.get("profiles")
    if options is None:
        options = [
            dict(
                image=info["image"],
                vcpus=1,
                guest_memory_mib=512,
                network="none",
                slot_memory_mib=info["slot_memory_mib"],
            )
        ]
    matches = [
        item
        for item in options
        if (image is None or item["image"] == image)
        and (vcpus is None or item["vcpus"] == vcpus)
        and (guest_mib is None or item["guest_memory_mib"] == guest_mib)
        and item["network"] == network
        and isolation in ("auto", item.get("isolation", "microvm"))
    ]
    if len(matches) == 1:
        return matches[0]
    if matches:
        raise AgentBoxError("IsolationUnavailable", "specify an unambiguous image and size")
    raise AgentBoxError("IsolationUnavailable", "the host did not approve this machine profile")


def profile(
    *,
    image: str,
    isolation="microvm",
    sharing=None,
    reuse="none",
    vcpus=1,
    guest_memory="512MiB",
    network="none",
) -> dict:
    if isolation == "shared" and sharing in (None, "shared"):
        isolation, sharing = "microvm", "shared"
    if sharing is None:
        sharing = "exclusive"
    return dict(
        image=image,
        isolation=isolation,
        sharing=sharing,
        reuse=reuse,
        vcpus=vcpus,
        guest_memory_mib=memory_mib(guest_memory),
        network=network,
    )


@dataclass(frozen=True)
class Artifact:
    """Metadata for one durable Group object."""

    key: str
    bytes: int


@dataclass(frozen=True)
class ReclaimReport:
    reset_verified: int
    destroyed: int


class Group:
    def __init__(self, client: Client, config: dict):
        self._client = client
        self.id = config["id"]
        self.name = config["name"]
        self.version = config["version"]

    @classmethod
    async def create(
        cls,
        *,
        name: str,
        cpu: int,
        memory: str | int,
        request_id: str | None = None,
        client: Client | None = None,
    ):
        client = client or Client.from_env()
        return cls(
            client,
            await client.request(
                "create", name=name, cpu=cpu, memory_mib=memory_mib(memory), request_id=request_id
            ),
        )

    @classmethod
    async def open(cls, group_id: str, *, client: Client | None = None):
        client = client or Client.from_env()
        return cls(client, await client.request("open", group=group_id))

    async def _request(self, op, **kwargs):
        return await self._client.request(op, group=self.id, **kwargs)

    async def stats(self) -> dict:
        return await self._request("stats")

    async def _volume(self, kind, *, request_id=None, **fields):
        return await self._request(
            "volume", action=dict(kind=kind, **fields), request_id=request_id
        )

    async def volumes(self) -> list[Volume]:
        require_capability(await self._client.info(), "volumes")
        return [Volume(self, **item) for item in (await self._volume("list"))["volumes"]]

    async def open_volume(self, volume_id: str) -> Volume:
        require_capability(await self._client.info(), "volumes")
        return Volume(self, **await self._volume("info", volume=volume_id))

    async def create_volume(self, name: str, *, request_id: str | None = None) -> Volume:
        require_capability(await self._client.info(), "volumes")
        return Volume(self, **await self._volume("create", name=name, request_id=request_id))

    async def _workspace(self, kind, *, request_id=None, **fields):
        return await self._request(
            "workspace", action=dict(kind=kind, **fields), request_id=request_id
        )

    async def workspace_info(self) -> dict:
        require_capability(await self._client.info(), "workspace")
        return await self._workspace("info")

    async def clear_workspace(self, version: int, *, request_id=None) -> dict:
        """Remove the saved project if no writer is active and the version matches."""
        return await self._workspace("clear", version=version, request_id=request_id)

    async def export_workspace(self, destination: str | Path) -> dict:
        """Export one committed version. No running VM or writer lease is needed."""
        metadata = await self.workspace_info()
        data = await download(self, metadata)
        await asyncio.to_thread(tree.publish, data, destination)
        return metadata

    async def backup_workspace(self, destination: str | Path) -> dict:
        """Save one published version to a new portable archive."""
        metadata = await self.workspace_info()
        archive = WorkspaceArchive(await download(self, metadata))
        await asyncio.to_thread(archive.write, destination)
        return dict(archive.summary(), version=metadata["version"], group=self.id)

    async def import_workspace(
        self, archive: WorkspaceArchive, *, expected_version: int, request_id=None
    ) -> dict:
        """Import an independently validated tree, preserving concurrent changes."""
        return await upload(self, archive, expected_version, request_id)

    async def clone_workspace(
        self, destination: str, *, version: int, sha256: str, request_id=None
    ) -> dict:
        """Copy a pinned version to another empty Group on this service."""
        require_capability(await self._client.info(), "workspace_archive")
        return await self._client.request(
            "clone_workspace",
            group=destination,
            source=self.id,
            source_version=version,
            sha256=sha256,
            request_id=request_id,
        )

    @asynccontextmanager
    async def workspace(
        self, name: str, *, auto_save: bool = False, source=None, expected_version=None, **kwargs
    ) -> AsyncIterator[Workspace]:
        """Start a private checkout in its own lease. Save explicitly by default."""
        if kwargs.get("sharing") == "shared" or kwargs.get("isolation") == "shared":
            raise AgentBoxError("IsolationUnavailable", "project checkout requires exclusive use")
        require_capability(await self._client.info(), "workspace")
        async with self.lease(name, **kwargs) as agent:
            project = await Workspace.checkout(
                agent, auto_save=auto_save, source=source, expected_version=expected_version
            )
            try:
                yield project
            finally:
                try:
                    await project.release()
                except AgentBoxError as exc:
                    if exc.code not in ("StaleLease", "NotFound"):
                        raise

    async def resize(self, *, cpu=None, memory=None, version=None, request_id=None) -> dict:
        response = await self._request(
            "resize",
            cpu=cpu,
            version=self.version if version is None else version,
            memory_mib=memory_mib(memory) if memory is not None else None,
            request_id=request_id,
        )
        self.version = max(self.version, response["version"])
        return response

    async def configure_resources(
        self,
        *,
        cpu_weight: int = 100,
        cpu_burst_us_per_vcpu: int = 0,
        memory_low_percent: int = 0,
        version: int | None = None,
        request_id=None,
    ) -> dict:
        """Replace idle Group settings. Omitted fields return to kernel defaults."""
        require_capability(await self._client.info(), "resource_policy")
        response = await self._request(
            "configure_resources",
            version=self.version if version is None else version,
            policy=dict(
                cpu_weight=cpu_weight,
                cpu_burst_us_per_vcpu=cpu_burst_us_per_vcpu,
                memory_low_percent=memory_low_percent,
            ),
            request_id=request_id,
        )
        self.version = max(self.version, response["version"])
        return response

    async def reclaim_idle(self, *, request_id=None) -> dict:
        """Schedule destruction of parked sessions, preserving live checkouts."""
        require_capability(await self._client.info(), "reclaim_idle")
        return await self._request("reclaim_idle", request_id=request_id)

    async def delete(self, *, force: bool = False, request_id=None) -> None:
        await self._request("delete", force=force, request_id=request_id)

    async def put(self, key: str, data: bytes, *, request_id=None) -> None:
        await self._request(
            "put", key=key, data=base64.b64encode(data).decode("ascii"), request_id=request_id
        )

    async def get(self, key: str) -> bytes:
        value = await self._request("get", key=key)
        return base64.b64decode(value["data"], validate=True)

    async def artifacts(self) -> list[Artifact]:
        """List object metadata in key order, without downloading contents."""
        result = await self._request("artifacts")
        return [Artifact(item["key"], item["bytes"]) for item in result["artifacts"]]

    async def remove(self, key: str, *, request_id: str | None = None) -> bool:
        """Return whether the key existed at the original commit of this request."""
        result = await self._request("remove", key=key, request_id=request_id)
        return result["removed"]

    async def prewarm(self, *, count: int, request_id=None, **spec) -> dict:
        if "image" not in spec:
            spec["image"] = (await self._client.info())["image"]
        return await self._request(
            "prewarm", profile=profile(**spec), count=count, request_id=request_id
        )

    async def spawn_many(
        self,
        names: Sequence[str],
        *,
        warm="prefer",
        lease_s=120,
        timeout_s=60,
        request_id=None,
        **spec,
    ) -> list["Agent"]:
        if isinstance(names, str):
            raise TypeError("names must be a sequence of roles")
        batch = request_key(request_id)
        if spec.get("isolation") in ("container", "gvisor"):
            shape = select_profile(
                await self._client.info(),
                spec.get("image"),
                spec.get("vcpus"),
                spec.get("guest_memory"),
                spec.get("network", "none"),
                spec["isolation"],
            )
            spec.update(
                image=shape["image"],
                vcpus=shape["vcpus"],
                guest_memory=shape["guest_memory_mib"],
            )
        elif "image" not in spec:
            spec["image"] = (await self._client.info())["image"]
        response = await self._request(
            "spawn",
            names=list(names),
            profile=profile(**spec),
            warm=warm,
            lease_s=lease_s,
            timeout_s=timeout_s,
            request_id=batch,
        )
        return [
            Agent(self, a["id"], a["name"], a["expires_ms"], batch, a.get("sharing", "exclusive"))
            for a in response["agents"]
        ]

    def browser(self, name: str, **options):
        """Start an exclusive, operator-approved Chromium guest."""
        return visual.browser(self, name, **options)

    def desktop(self, name: str, **options):
        """Start an exclusive, offline X11 desktop."""
        return visual.desktop(self, name, **options)

    async def spawn(self, name: str, **kwargs) -> "Agent":
        return (await self.spawn_many([name], **kwargs))[0]

    async def open_session(
        self,
        thread: str,
        *,
        lease_s: int = 900,
        idle_s: int = 120,
        timeout_s: int = 60,
        require_existing: bool = False,
        request_id: str | None = None,
        **spec,
    ) -> "Session":
        """Check out a private thread VM. Resuming never extends its hard deadline."""
        info = await self._client.info()
        require_capability(info, "retained_sessions")
        if "image" not in spec:
            spec["image"] = info["image"]
        result = await self._request(
            "open_session",
            thread=thread,
            profile=profile(**spec),
            lease_s=lease_s,
            idle_s=idle_s,
            timeout_s=timeout_s,
            require_existing=require_existing,
            request_id=request_id,
        )
        a = result["agents"][0]
        agent = Agent(self, a["id"], a["name"], a["expires_ms"], a["batch"])
        return Session(agent, result["resumed"], result["idle_s"])

    @asynccontextmanager
    async def lease(self, name: str, **kwargs) -> AsyncIterator["Agent"]:
        """Stop a single Agent on scope exit and wait for its final receipt."""
        agent = await self.spawn(name, **kwargs)
        try:
            yield agent
        finally:
            try:
                await agent.stop()
            except AgentBoxError as exc:
                if exc.code != "CleanupPending":
                    raise
            await self.wait_reclaimed(agent.batch_id)

    async def agents(self) -> list["Agent"]:
        result = await self._request("agents")
        return [
            Agent(
                self,
                a["id"],
                a["name"],
                a["expires_ms"],
                a.get("batch"),
                a.get("sharing", "exclusive"),
            )
            for a in result["agents"]
        ]

    async def agent(self, agent_id: str) -> "Agent":
        for agent in await self.agents():
            if agent.id == agent_id:
                return agent
        raise AgentBoxError("StaleLease", "agent no longer leased")

    async def wait_reclaimed(self, batch_id: str, timeout_s=120) -> ReclaimReport:
        result = await self._request("reclaimed", batch=batch_id, timeout_s=timeout_s)
        return ReclaimReport(**result)


@dataclass(frozen=True)
class Agent:
    group: Group
    id: str
    name: str
    expires_ms: int
    batch_id: str | None
    sharing: str = "exclusive"

    async def _tree(self, op: str, path: str, data=b"", *, request_id=None) -> bytes:
        require_capability(await self.group._client.info(), "file_tree")
        args = ["/usr/bin/python3", "-IBS", "/agentbox/tree.py", op, path]
        if op != "pack":
            args.append(hashlib.sha256(data).hexdigest())
        stream = await self.exec(args, request_id=request_id)
        try:
            await stream.write(data)
            await stream.close_stdin()
            result = await stream.collect()
        except asyncio.CancelledError:
            try:
                await stream.cancel()
            except AgentBoxError:
                pass
            raise
        if result.code:
            code = {
                2: "InvalidInput",
                3: "Conflict",
                4: "NotFound",
                5: "StorageCapacityExceeded",
                6: "FilePermissionDenied",
            }
            raise AgentBoxError(code.get(result.code, "OutcomeUnknown"), "file transfer failed")
        return result.stdout

    async def copy_in(self, source: str | Path, destination: str, *, request_id=None) -> None:
        """Copy a local file or directory into this lease without overwriting anything."""
        data = await asyncio.to_thread(tree.pack, source)
        await self._tree("put", destination, data, request_id=request_id)

    async def copy_out(self, source: str, destination: str | Path, *, request_id=None) -> None:
        """Validate a complete guest tree and publish it under a local destination."""
        data = await self._tree("pack", source, request_id=request_id)
        await asyncio.to_thread(tree.publish, data, destination)

    async def exec(
        self,
        argv: Sequence[str],
        *,
        cwd: str | None = None,
        env: Mapping[str, str] | None = None,
        timeout_s=60,
        request_id=None,
    ) -> Execution:
        """Start a command with a lease-local working directory and one-shot environment."""
        context = _context(argv, cwd, env)
        cmd = dict(
            op="exec", group=self.group.id, agent=self.id, argv=list(argv), timeout_s=timeout_s
        )
        if context:
            require_capability(await self.group._client.info(), "exec_context")
            cmd["context"] = context
        reply, reader, writer = await self.group._client._begin(cmd, request_key(request_id))
        return Execution(reply["execution"], reader, writer)

    async def network_info(self) -> dict:
        """List the approved routes without disclosing host socket paths."""
        require_capability(await self.group._client.info(), "network")
        return await self.group._request("network_info", agent=self.id)

    async def open_port(
        self, port: int, *, request_id=None
    ) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
        """Open an authenticated raw stream. Close the writer after use."""
        if type(port) is not int or not 1024 <= port <= 65535:
            raise ValueError("expected an unprivileged guest port")
        require_capability(await self.group._client.info(), "network")
        command = dict(op="connect_port", group=self.group.id, agent=self.id, port=port)
        _, reader, writer = await self.group._client._begin(command, request_key(request_id))
        return reader, writer

    def forward_port(self, port: int, *, local_port: int = 0):
        """Publish on SDK-side loopback. All local processes can use this listener."""
        return publish(self, port, local_port=local_port)

    async def _job(self, kind, *, request_id=None, **params):
        return await self.group._request(
            "job", agent=self.id, action=dict(kind=kind, **params), request_id=request_id
        )

    async def start(
        self,
        argv: Sequence[str],
        *,
        cwd=None,
        env=None,
        timeout_s=600,
        terminal: tuple[int, int] | None = None,
        service=False,
        request_id=None,
    ) -> Job:
        """Start a detachable job on a private VM. Terminal dimensions are rows, columns."""
        require_capability(await self.group._client.info(), "jobs")
        context = _context(argv, cwd, env)
        window = None
        if terminal is not None:
            rows, cols = terminal
            window = dict(rows=rows, cols=cols)
        details = await self._job(
            "start",
            argv=list(argv),
            context=context,
            timeout_s=timeout_s,
            terminal=window,
            service=service,
            request_id=request_id,
        )
        return Job(self, details)

    async def jobs(self) -> list[dict]:
        require_capability(await self.group._client.info(), "jobs")
        return (await self._job("list"))["jobs"]

    async def attach(
        self, execution: str, *, cursor: int = 0, take_input=False, request_id=None
    ) -> Job:
        """Read a live or completed job. Claiming input immediately fences all prior writers."""
        if type(cursor) is not int or cursor < 0:
            raise ValueError("expected a nonnegative cursor")
        details = next((item for item in await self.jobs() if item["execution"] == execution), None)
        if details is None:
            raise AgentBoxError("JobGone", "execution unavailable on this lease")
        if cursor > details["end"]:
            raise AgentBoxError("InvalidInput", "cursor beyond output")
        if take_input:
            details = await self._job("claim", execution=execution, request_id=request_id)
        return Job(self, details, cursor)

    async def run_application(self, args: Sequence[str] = (), **options) -> Completed:
        """Run the approved OCI entrypoint. Nonempty arguments replace Cmd."""
        if isinstance(args, (str, bytes)):
            raise TypeError("pass application arguments as a sequence")
        return await self.run(["/agentbox/application", *args], **options)

    async def run(
        self,
        argv: Sequence[str],
        *,
        stdin=b"",
        cwd: str | None = None,
        env: Mapping[str, str] | None = None,
        timeout_s=60,
        request_id=None,
    ) -> Completed:
        execution = await self.exec(
            argv, cwd=cwd, env=env, timeout_s=timeout_s, request_id=request_id
        )
        await execution.write(stdin)
        await execution.close_stdin()
        return await execution.collect()

    async def stop(self, *, request_id=None) -> None:
        await self.group._request("stop", agent=self.id, request_id=request_id)

    async def park(self, *, request_id=None) -> int:
        """Fence this session handle while retaining the charged private VM."""
        require_capability(await self.group._client.info(), "retained_sessions")
        result = await self.group._request("park_session", agent=self.id, request_id=request_id)
        return result["retained_until_ms"]


@dataclass(frozen=True)
class ParkedSession:
    """A receipt for exactly one parked interval. It cannot execute commands."""

    group: Group
    batch_id: str
    generation: str
    retained_until_ms: int

    async def discard(self, *, request_id: str | None = None) -> bool:
        """Request retirement only if this interval is still parked."""
        reply = await self.group._request(
            "discard_parked", batch=self.batch_id, generation=self.generation, request_id=request_id
        )
        return reply["retiring"]


@dataclass(frozen=True)
class Session:
    agent: Agent
    resumed: bool
    idle_s: int

    async def park(self, *, request_id=None) -> int:
        return await self.agent.park(request_id=request_id)

    async def park_with_receipt(self, *, request_id: str | None = None) -> ParkedSession:
        """Retain the session and return a generation-scoped cleanup receipt."""
        group = self.agent.group
        require_capability(await group._client.info(), "park_receipts")
        if self.agent.batch_id is None:
            raise ValueError("session requires a batch ID")
        reply = await group._request("park_session", agent=self.agent.id, request_id=request_id)
        return ParkedSession(
            group, self.agent.batch_id, reply["generation"], reply["retained_until_ms"]
        )

    async def stop(self, *, request_id=None) -> None:
        await self.agent.stop(request_id=request_id)
