"""W9. A separate TLS gateway on loopback. Test-only CA and identities expire in a day."""

import asyncio
import json
import os
import subprocess
import sys

from harness import Group, Host, options
from lifecycle import expect, project, read_exact, rows

# isort: split
from agentbox import RemoteClient


def issue(root):
    def cert(*args):
        subprocess.run(
            ["openssl", *args],
            cwd=root,
            env={**os.environ, "OPENSSL_CONF": os.devnull},
            check=True,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            timeout=8,
        )

    key = ["-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:prime256v1", "-nodes"]
    cert(
        "req",
        "-x509",
        *key,
        "-keyout",
        "ca.key",
        "-out",
        "ca.pem",
        "-days",
        "1",
        "-subj",
        "/CN=Fixture CA",
        "-addext",
        "basicConstraints=critical,CA:true",
        "-addext",
        "keyUsage=critical,keyCertSign,cRLSign",
        "-addext",
        "subjectKeyIdentifier=hash",
    )
    for serial, role in enumerate(("gateway", "caller", "other"), start=1):
        cert(
            "req",
            "-new",
            *key,
            "-keyout",
            role + ".key",
            "-out",
            role + ".csr",
            "-subj",
            "/CN=" + role,
        )
        ext = "serverAuth\nsubjectAltName=IP:127.0.0.1" if role == "gateway" else "clientAuth"
        (root / "extensions").write_text(
            "basicConstraints=critical,CA:false\nkeyUsage=critical,digitalSignature\n"
            "subjectKeyIdentifier=hash\nauthorityKeyIdentifier=keyid\nextendedKeyUsage="
            + ext
            + "\n"
        )
        cert(
            "x509",
            "-req",
            "-in",
            role + ".csr",
            "-CA",
            "ca.pem",
            "-CAkey",
            "ca.key",
            "-days",
            "1",
            "-set_serial",
            str(serial),
            "-extfile",
            "extensions",
            "-out",
            role + ".pem",
        )
        (root / (role + ".key")).chmod(0o600)


async def remote(host, allowed, unlisted, port):
    def client(role, addr="127.0.0.1"):
        return RemoteClient(
            addr,
            port,
            ca=host.root / "ca.pem",
            cert=host.root / (role + ".pem"),
            key=host.root / (role + ".key"),
        )

    valid = client("caller")
    await expect("PermissionDenied", client("other").groups())
    await expect("Unavailable", client("caller", "localhost").groups())
    assert [g["id"] for g in await valid.groups()] == [allowed.id]
    await expect("PermissionDenied", valid.run(unlisted.id, ["true"]))
    await expect("InvalidInput", valid._begin(dict(op="groups", token="rejected")))
    await expect("InvalidInput", valid._begin(dict(op="stop", group=allowed.id)))
    await expect("InvalidInput", valid.exec(allowed.id, ["true"], timeout_s=301))
    assert not rows(host, "reserve")
    print("PASS  verified TLS names, pinned client, bounded Group list and command vocabulary")

    stream = await valid.exec(
        allowed.id, ["sh", "-c", "echo ready; cat; echo diagnostic >&2; exit 12"]
    )
    assert await read_exact(stream.stdout, 6) == b"ready\n"
    body = bytes(range(256)) * 1024
    await stream.write(body)
    assert await read_exact(stream.stdout, len(body)) == body
    await stream.close_stdin()
    result = await stream.collect()
    assert result.code == 12 and result.stderr == b"diagnostic\n", result
    assert not await allowed.agents()
    r = await valid.run(
        allowed.id,
        ["sh", "-c", 'printf "%s=%s" "$PWD" "$MARK"'],
        cwd="/workspace",
        env={"MARK": "yes"},
    )
    assert r.code == 0 and r.stdout == b"/workspace=yes", r
    print("PASS  streaming binary stdin before EOF, isolated stderr, context and confirmed release")

    cancel = await valid.exec(allowed.id, ["sleep", "60"])
    assert await cancel.cancel() != 0
    disconnect = await valid.exec(allowed.id, ["sleep", "60"])
    disconnect.disconnect()
    async with asyncio.timeout(12):
        for _ in range(100):
            if not await allowed.agents() and host.inspect()["slots"] == 0:
                break
            await asyncio.sleep(0.1)
        else:
            raise AssertionError("remote disconnect left a charge")
    assert len(rows(host, "reserve")) == len(rows(host, "destroyed")) == 4
    assert not rows(host, "quarantine")
    print("PASS  remote cancellation and disconnect reclaim private leases")


async def run(args):
    if not args.cgroup_root or args.dev:
        print("SKIP  gateway requires enforced Linux KVM")
        return
    with Host(args, slots=2, pool=False) as host:
        a = await project(host, "developer", allow=False)
        other = await Group.create(
            name="unlisted", cpu=1, memory=768, client=host.client("developer")
        )
        await asyncio.to_thread(issue, host.root)
        process = await asyncio.create_subprocess_exec(
            sys.executable,
            "-m",
            "agentbox.gateway",
            "--group",
            a.id,
            "--image",
            host.digest,
            "--bind",
            "127.0.0.1",
            "--port",
            "0",
            "--ca",
            host.root / "ca.pem",
            "--cert",
            host.root / "gateway.pem",
            "--key",
            host.root / "gateway.key",
            "--client-cert",
            host.root / "caller.pem",
            env=host.env("developer"),
            stdout=asyncio.subprocess.PIPE,
        )
        try:
            banner = await asyncio.wait_for(process.stdout.readline(), 10)
            assert banner, "gateway failed to start"
            async with asyncio.timeout(100):
                await remote(host, a, other, json.loads(banner)["port"])
        finally:
            if process.returncode is None:
                process.terminate()
            assert await asyncio.wait_for(process.wait(), 10) == 0
        await a.delete()
        await other.delete()
        host.verify_history(host.inspect(), empty=True)


if __name__ == "__main__":
    asyncio.run(run(options()))
