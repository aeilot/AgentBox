"""Local AgentBox client. Control operations emit JSON. Guest streams stay binary."""

import argparse
import asyncio
import json
import os
import sys
from dataclasses import asdict
from uuid import uuid4

from . import AgentBoxError, Client, Group, Workspace, WorkspaceArchive, __version__
from .group import select_profile
from .transport import require_capability
from .volume import publish as publish_volume

OBJECT_LIMIT = 128 * 1024
INPUT_LIMIT = 16 * 1024 * 1024


def parser() -> argparse.ArgumentParser:
    root = argparse.ArgumentParser(
        prog="agentbox",
        description="Manage Group resources and run commands in isolated Linux environments.",
        epilog="Set AGENTBOX_SOCKET and AGENTBOX_TOKEN_FILE to use a local service.",
    )
    root.add_argument("--version", action="version", version=f"agentbox {__version__}")
    commands = root.add_subparsers(dest="command", required=True)
    commands.add_parser("info", help="show the runtime, guest digest and allowed pool policy")
    commands.add_parser("groups", help="list your Groups")
    create = commands.add_parser("create", help="create a persistent Group")
    create.add_argument("name")
    create.add_argument("--cpu", type=int, default=1)
    create.add_argument("--memory", help="Group budget, e.g. 2GiB (default: one slot per CPU)")
    create.add_argument("--request-id")
    pack = commands.add_parser(
        "workspace-pack", help="pack a directory into a new portable archive offline"
    )
    pack.add_argument("directory")
    pack.add_argument("archive")
    verify = commands.add_parser(
        "workspace-verify",
        help="verify an archive offline and optionally rehearse in a new directory",
    )
    verify.add_argument("archive")
    verify.add_argument("--sha256", required=True)
    verify.add_argument("--extract", metavar="NEW_DIR")
    for command, help_text in (
        ("volume-list", "list the Group's named volumes"),
        ("volume-create", "create an empty named volume"),
        ("volume-fork", "create a branch or sealed snapshot"),
        ("volume-delete", "delete an exact volume version"),
        ("volume-backup", "save one version to a new portable archive"),
        ("volume-import", "publish a verified archive to a volume"),
    ):
        op = commands.add_parser(command, help=help_text)
        op.add_argument("group", metavar="GROUP_ID")
        if command not in {"volume-list", "volume-create"}:
            op.add_argument("volume", metavar="VOLUME_ID")
            op.add_argument("--version", required=True, type=int)
        if command not in {"volume-list", "volume-backup"}:
            op.add_argument("--request-id")
        if command in {"volume-create", "volume-fork"}:
            op.add_argument("name")
        if command == "volume-fork":
            op.add_argument("--sealed", action="store_true", help="prevent later writes")
        if command in {"volume-backup", "volume-import"}:
            op.add_argument("archive")
        if command == "volume-import":
            op.add_argument("--sha256", required=True)
    for command, help_text in (
        ("stats", "show limits, leases and measured usage"),
        ("resize", "change a Group budget"),
        ("configure-resources", "replace CPU and memory settings on an idle Group"),
        ("reclaim-idle", "retire parked sessions in this Group"),
        ("delete", "delete a Group and its persistent data"),
        ("artifacts", "list object keys and sizes"),
        ("put", "save a binary object, up to 128 KiB"),
        ("get", "write an object to stdout"),
        ("remove", "delete one object"),
        ("workspace-backup", "save the committed version as a new portable archive"),
        ("workspace-import", "import a verified archive at an exact destination version"),
        ("workspace-clone", "clone a committed version to another empty Group"),
        ("workspace-info", "show the committed project and staged reservation"),
        ("workspace-export", "export the committed project into a new directory"),
        ("workspace-clear", "clear a specific project version with no live writer"),
    ):
        op = commands.add_parser(command, help=help_text)
        op.add_argument("group", metavar="GROUP_ID")
        if command == "workspace-export":
            op.add_argument("destination")
        if command in {"workspace-backup", "workspace-import"}:
            op.add_argument("archive")
        if command == "workspace-clone":
            op.add_argument("destination", metavar="EMPTY_GROUP_ID")
        if command in {"workspace-import", "workspace-clone"}:
            op.add_argument("--sha256", required=True)
        if command in {"workspace-clear", "workspace-import", "workspace-clone"}:
            op.add_argument("--version", type=int, required=True)
            op.add_argument("--request-id")
        if command in {"put", "get", "remove"}:
            op.add_argument("key")
        if command == "configure-resources":
            op.add_argument("--version", type=int, required=True)
            op.add_argument("--cpu-weight", type=int, default=100)
            op.add_argument("--cpu-burst-us-per-vcpu", type=int, default=0)
            op.add_argument("--memory-low-percent", type=int, default=0)
        if command in {"resize", "delete", "put", "remove", "configure-resources", "reclaim-idle"}:
            op.add_argument("--request-id")
        if command == "resize":
            op.add_argument("--cpu", type=int)
            op.add_argument("--memory", help="e.g. 2GiB")
            op.add_argument("--version", type=int, help="required current Group version")
        if command == "delete":
            op.add_argument("--force", action="store_true", help="also revoke active leases")
        if command == "put":
            op.add_argument("--input", default="-", help="file or - for stdin (default)")
    run = commands.add_parser(
        "run",
        help="run a command and release the Agent",
        usage="agentbox run [options] -- PROGRAM [ARG ...]",
        description="Run one argv without a shell. By default a temporary Group is deleted on exit.",
    )
    run.add_argument("--group", metavar="GROUP_ID", help="use an existing persistent Group")
    run.add_argument(
        "--workspace",
        action="store_true",
        help="check out this Group's project and save it on observed command exit",
    )
    run.add_argument(
        "--project-from",
        metavar="DIR",
        help="initialize the working tree from a local directory at --project-version",
    )
    run.add_argument("--project-version", type=int, help="require this workspace version")
    run.add_argument("--name", default="worker", help="Agent name within the Group")
    run.add_argument(
        "--image",
        default=os.environ.get("AGENTBOX_IMAGE_DIGEST"),
        help="pin the trusted guest digest (default: AGENTBOX_IMAGE_DIGEST or server)",
    )
    run.add_argument("--network", default="none", help="approved private network name")
    run.add_argument("--vcpus", type=int, help="approved vCPU count")
    run.add_argument("--application", action="store_true", help="use the bundled OCI entrypoint")
    run.add_argument("--guest-memory", help="approved guest RAM, e.g. 1GiB")
    run.add_argument("--input", help="file or - for stdin, up to 16 MiB (default: empty)")
    run.add_argument("--cwd", help="existing absolute directory under /workspace in this VM")
    run.add_argument(
        "--copy-in",
        nargs=2,
        action="append",
        default=[],
        metavar=("LOCAL", "GUEST"),
        help="copy into this lease before starting the command",
    )
    run.add_argument(
        "--copy-out",
        nargs=2,
        action="append",
        default=[],
        metavar=("GUEST", "LOCAL"),
        help="copy out after command exit, including a nonzero exit",
    )
    run.add_argument(
        "--env",
        metavar="KEY=VALUE",
        action="append",
        default=[],
        help="one command environment entry, repeat for different keys (avoid secrets)",
    )
    run.add_argument("--timeout", type=int, default=60, help="guest timeout, 1–3600 seconds")
    run.add_argument(
        "--queue-timeout", type=int, default=60, help="admission timeout, 1–300 seconds"
    )
    run.add_argument(
        "--reuse",
        choices=("none", "fresh", "global"),
        default="none",
        help="private VM, never-leased pool VM, or accept host policy",
    )
    run.add_argument(
        "--isolation",
        choices=("microvm", "auto", "shared", "container", "gvisor"),
        default="microvm",
    )
    run.add_argument("--warm", choices=("prefer", "required"), default="prefer")
    run.add_argument(
        "--allow-dev",
        action="store_true",
        help="explicitly accept a development service for trusted commands",
    )
    run.add_argument("argv", nargs=argparse.REMAINDER)
    return root


def input_bytes(path: str | None, limit: int) -> bytes:
    if path is None:
        return b""
    if path == "-":
        data = sys.stdin.buffer.read(limit + 1)
    else:
        with open(path, "rb") as file:
            data = file.read(limit + 1)
    if len(data) > limit:
        raise ValueError(f"input exceeds {limit} bytes")
    return data


async def run(client: Client, args: argparse.Namespace, data: bytes) -> int:
    info = await client.info()
    if not args.allow_dev and (
        info.get("enforced") is not True
        or info.get("dev") is not False
        or info.get("accel") != "kvm"
    ):
        raise AgentBoxError("IsolationUnavailable", "expected an enforced KVM service")
    shape = select_profile(
        info, args.image, args.vcpus, args.guest_memory, args.network, args.isolation
    )
    if args.cwd is not None or args.env:
        require_capability(info, "exec_context")
    if args.copy_in or args.copy_out:
        require_capability(info, "file_tree")

    if args.group is None:
        group = await Group.create(
            client=client,
            name="run-" + uuid4().hex,
            cpu=shape["vcpus"],
            memory=shape["slot_memory_mib"],
        )
    else:
        group = await Group.open(args.group, client=client)
    try:
        spec = dict(
            image=shape["image"],
            isolation=args.isolation,
            vcpus=shape["vcpus"],
            guest_memory=shape["guest_memory_mib"],
            network=args.network,
            reuse=args.reuse,
            warm=args.warm,
            timeout_s=args.queue_timeout,
            lease_s=min(3600, args.timeout + (120 if args.workspace else 30)),
        )
        lease = (
            group.workspace(
                args.name,
                auto_save=True,
                source=args.project_from,
                expected_version=args.project_version,
                **spec,
            )
            if args.workspace
            else group.lease(args.name, **spec)
        )
        async with lease as target:
            agent = target.agent if isinstance(target, Workspace) else target
            for local, guest in args.copy_in:
                await agent.copy_in(local, guest)
            result = await target.run(
                args.argv, stdin=data, timeout_s=args.timeout, cwd=args.cwd, env=args.env
            )
            sys.stdout.buffer.write(result.stdout)
            sys.stderr.buffer.write(result.stderr)
            for guest, local in args.copy_out:
                await agent.copy_out(guest, local)
            return result.code if 0 <= result.code <= 255 else 125
    finally:
        if args.group is None:
            await group.delete(force=True)


async def volume_control(group: Group, args: argparse.Namespace):
    require_capability(await group._client.info(), "volumes")
    cmd = args.command
    if cmd == "volume-list":
        return (await group._volume("list"))["volumes"]
    if cmd == "volume-create":
        return await group._volume("create", name=args.name, request_id=args.request_id)
    if cmd == "volume-backup":
        head = await group.open_volume(args.volume)
        if head.version != args.version:
            raise AgentBoxError("Conflict", "volume version changed")
        archive = await head.download()
        await asyncio.to_thread(archive.write, args.archive)
        return dict(archive.summary(), version=head.version, volume=head.id)
    if cmd == "volume-import":
        archive = await asyncio.to_thread(WorkspaceArchive.read, args.archive, sha256=args.sha256)
        return await publish_volume(group, args.volume, args.version, archive, args.request_id)
    params = dict(volume=args.volume, version=args.version, request_id=args.request_id)
    if cmd == "volume-fork":
        return await group._volume("fork", name=args.name, sealed=args.sealed, **params)
    if cmd == "volume-delete":
        return await group._volume("delete", **params)
    raise ValueError("unknown volume command")


async def control(client: Client, args: argparse.Namespace, data: bytes):
    cmd = args.command
    if cmd == "info":
        return await client.info()
    if cmd == "groups":
        return await client.groups()
    if cmd == "create":
        memory = args.memory
        if memory is None:
            memory = (await client.info())["slot_memory_mib"] * args.cpu
        group = await Group.create(
            client=client, name=args.name, cpu=args.cpu, memory=memory, request_id=args.request_id
        )
        return {"id": group.id, "name": group.name, "version": group.version}

    # A successful delete must be replayable after the Group disappears.
    if cmd == "delete":
        return await client.request(
            "delete", group=args.group, force=args.force, request_id=args.request_id
        )
    group = await Group.open(args.group, client=client)
    if cmd.startswith("volume-"):
        return await volume_control(group, args)
    if cmd == "workspace-backup":
        return await group.backup_workspace(args.archive)
    if cmd == "workspace-import":
        archive = await asyncio.to_thread(WorkspaceArchive.read, args.archive, sha256=args.sha256)
        return await group.import_workspace(
            archive, expected_version=args.version, request_id=args.request_id
        )
    if cmd == "workspace-clone":
        return await group.clone_workspace(
            args.destination, version=args.version, sha256=args.sha256, request_id=args.request_id
        )
    if cmd == "workspace-info":
        return await group.workspace_info()
    if cmd == "workspace-export":
        return await group.export_workspace(args.destination)
    if cmd == "workspace-clear":
        return await group.clear_workspace(args.version, request_id=args.request_id)
    if cmd == "stats":
        return await group.stats()
    if cmd == "configure-resources":
        return await group.configure_resources(
            cpu_weight=args.cpu_weight,
            cpu_burst_us_per_vcpu=args.cpu_burst_us_per_vcpu,
            memory_low_percent=args.memory_low_percent,
            version=args.version,
            request_id=args.request_id,
        )
    if cmd == "reclaim-idle":
        return await group.reclaim_idle(request_id=args.request_id)
    if cmd == "resize":
        return await group.resize(
            cpu=args.cpu, memory=args.memory, version=args.version, request_id=args.request_id
        )
    if cmd == "artifacts":
        return [asdict(item) for item in await group.artifacts()]
    if cmd == "put":
        await group.put(args.key, data, request_id=args.request_id)
        return {"bytes": len(data)}
    if cmd == "get":
        return await group.get(args.key)
    if cmd == "remove":
        return {"removed": await group.remove(args.key, request_id=args.request_id)}
    raise ValueError("unknown command")


def main() -> int:
    root = parser()
    args = root.parse_args()
    if args.command == "run":
        if args.workspace and args.group is None:
            root.error("--workspace needs a persistent --group")
        if not args.workspace and (
            args.project_from is not None or args.project_version is not None
        ):
            root.error("project options require --workspace")
        if args.project_from is not None and args.project_version is None:
            root.error("--project-from needs --project-version")
        environment = {}
        for item in args.env:
            key, separator, value = item.partition("=")
            if not key or not separator or key in environment:
                root.error("--env needs a distinct KEY=VALUE for each entry")
            environment[key] = value
        args.env = environment
        if args.argv[:1] == ["--"]:
            args.argv = args.argv[1:]
        if args.application:
            args.argv.insert(0, "/agentbox/application")
        if not args.argv or not args.argv[0]:
            root.error("run needs a command after --")
        if not (1 <= args.timeout <= 3600 and 1 <= args.queue_timeout <= 300):
            root.error("invalid command or admission timeout")
        if args.reuse == "none" and args.warm == "required":
            root.error("required inventory needs --reuse fresh or --reuse global")
        if args.isolation in ("container", "gvisor") and (
            args.application or args.reuse != "none" or args.network != "none"
        ):
            root.error("nested isolation requires a private offline profile without --application")
        if args.isolation == "shared" and (
            not args.group or args.workspace or args.reuse != "none" or args.network != "none"
        ):
            root.error(
                "shared execution needs an existing Group and private offline profile without checkout"
            )
    if args.command == "resize" and args.cpu is None and args.memory is None:
        root.error("resize needs --cpu or --memory")
    if args.command == "resize" and args.request_id is not None and args.version is None:
        root.error("resize with --request-id also needs --version for reliable replay")
    try:
        if args.command in {"workspace-pack", "workspace-verify"}:
            if args.command == "workspace-pack":
                archive = WorkspaceArchive.pack(args.directory)
                archive.write(args.archive)
            else:
                archive = WorkspaceArchive.read(args.archive, sha256=args.sha256)
                if args.extract:
                    archive.extract(args.extract)
            print(json.dumps(archive.summary(), sort_keys=True))
            return 0
        for key in ("AGENTBOX_SOCKET", "AGENTBOX_TOKEN_FILE"):
            if not os.environ.get(key):
                raise ValueError(f"missing {key}")
        client = Client.from_env()
        data = input_bytes(
            getattr(args, "input", None), OBJECT_LIMIT if args.command == "put" else INPUT_LIMIT
        )
        if args.command == "run":
            return asyncio.run(run(client, args, data))
        result = asyncio.run(control(client, args, data))
        if isinstance(result, bytes):
            sys.stdout.buffer.write(result)
        else:
            print(json.dumps(result, sort_keys=True))
        return 0
    except KeyboardInterrupt:
        return 130
    except AgentBoxError as exc:
        error = {"code": exc.code, "message": exc.message}
    except (ValueError, OSError) as exc:
        error = {"code": "ClientError", "message": str(exc)}
    print(json.dumps({"error": error}), file=sys.stderr)
    return 125
