"""Trusted OCI launcher inside a dedicated, pinned guest. No host paths or NICs."""

import json
import os
import subprocess
from pathlib import Path

ROOT = Path("/run/oci")
BUNDLE = ROOT / "bundle"
STATE = ROOT / "state"
RUNTIME_ENV = {"PATH": "/usr/bin:/bin", "HOME": str(ROOT), "TMPDIR": str(ROOT / "tmp")}
LIMITS = {
    "RLIMIT_NOFILE": 256,
    "RLIMIT_NPROC": 128,
    "RLIMIT_CORE": 0,
    "RLIMIT_FSIZE": 64 << 20,
}


def enter():
    os.setgroups([])
    Path("/run/jobs/foreground/cgroup.procs").write_text("0")
    os.umask(0o077)


def mount(path, dest, *options):
    return dict(
        type="bind", source=path, destination=dest, options=["rbind", "nosuid", "nodev", *options]
    )


def configuration(kind, argv, cwd, env):
    # Bind only guest runtime files, workspace and temporary storage. Runtime
    # state, supervisor, host channel and job hierarchy stay outside the OCI root.
    mounts = [
        dict(
            destination="/proc", type="proc", source="proc", options=["nosuid", "nodev", "noexec"]
        ),
        dict(
            destination="/dev",
            type="tmpfs",
            source="tmpfs",
            options=["nosuid", "strictatime", "mode=755", "size=8192k"],
        ),
        dict(
            destination="/dev/pts",
            type="devpts",
            source="devpts",
            options=["nosuid", "noexec", "newinstance", "ptmxmode=0666", "mode=0620"],
        ),
        *[mount("/" + p, "/" + p, "ro") for p in ("bin", "usr", "lib", "etc")],
        mount("/run/oci/helpers", "/agentbox", "ro"),
        mount("/workspace", "/workspace", "rw"),
        mount("/tmp", "/tmp", "rw"),
    ]
    process = dict(
        terminal=False,
        user=dict(uid=65534, gid=65534, umask=0o077),
        args=["/usr/bin/python3", "-IBS", "/agentbox/oci_task.py", *argv],
        env=[f"{key}={value}" for key, value in env.items()],
        cwd=cwd,
        noNewPrivileges=True,
        capabilities={
            k: [] for k in ("bounding", "effective", "inheritable", "permitted", "ambient")
        },
        rlimits=[dict(type=k, hard=v, soft=v) for k, v in LIMITS.items()],
    )
    linux = dict(namespaces=[{"type": t} for t in ("pid", "network", "ipc", "uts", "mount")])
    if kind == "container":
        linux["cgroupsPath"] = "/foreground/work"
    return dict(
        ociVersion="1.0.2",
        root=dict(path="rootfs", readonly=True),
        process=process,
        linux=linux,
        hostname="agentbox-task",
        mounts=mounts,
    )


class Backend:
    enter = staticmethod(enter)
    runtime_env = RUNTIME_ENV

    def __init__(self, kind):
        self.kind = kind
        ROOT.mkdir(mode=0o700)
        for path in (BUNDLE, STATE, ROOT / "tmp", ROOT / "helpers", BUNDLE / "rootfs"):
            path.mkdir(mode=0o755)
        for helper in ("files.py", "tree.py", "agentbox_guest.py", "oci_task.py"):
            (ROOT / "helpers" / helper).write_bytes((Path("/agentbox") / helper).read_bytes())
        if kind == "gvisor":
            (ROOT / "helpers" / "single-writer").touch(mode=0o444)
        subprocess.run(["/bin/mount", "--bind", "/run/jobs", "/sys/fs/cgroup"], check=True)
        root = ["--root", str(STATE)]
        if kind == "container":
            self.runtime = ["/runtime/runc", *root]
        elif kind == "gvisor":
            self.runtime = [
                "/runtime/runsc",
                *root,
                "--network=none",
                "--platform=systrap",
                "--ignore-cgroups=true",
            ]
        else:
            raise ValueError("unknown tool")

    def command(self, argv, cwd, env):
        # The runtime must never inherit a tenant-supplied PATH or cwd.
        (BUNDLE / "config.json").write_text(json.dumps(configuration(self.kind, argv, cwd, env)))
        return [*self.runtime, "run", "--bundle", str(BUNDLE), "work"]

    def finish(self):
        # Interrupted runs cannot always perform their own deletion. PID 1
        # calls this after the guest command cgroup has emptied.
        def pending():
            # runsc keeps a null network namespace under its private root
            # even after deleting the container. It lives for this VM only.
            return any(
                self.kind != "gvisor" or entry.name != "null-netns" for entry in STATE.iterdir()
            )

        if pending():
            result = subprocess.run(
                [*self.runtime, "delete", "--force", "work"],
                env=RUNTIME_ENV,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=2,
            )
            if result.returncode or pending():
                raise RuntimeError("unconfirmed OCI teardown")
        (BUNDLE / "config.json").unlink()

    def probe(self):
        script = (
            "import os;assert os.geteuid()==os.getegid()==65534;"
            "assert os.getcwd()=='/workspace';"
            "assert not any(os.path.exists(f) for f in "
            "('/agentbox/guest.py','/runtime','/dev/vport0p1','/run/jobs'));"
            "print(os.uname().nodename,os.getpid())"
        )
        argv = self.command(
            ["/usr/bin/python3", "-IBS", "-c", script], "/workspace", {"PATH": "/usr/bin:/bin"}
        )
        result = subprocess.run(
            argv,
            env=RUNTIME_ENV,
            preexec_fn=enter,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=14,
        )
        if result.returncode or result.stdout.strip() != b"agentbox-task 1":
            raise RuntimeError("OCI startup check failed")
        self.finish()
