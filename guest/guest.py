"""PID 1 in the diskless guest. The sole control channel is a root-only virtio port."""

import base64
import ctypes
import errno
import fcntl
import json
import os
import resource
import select
import selectors
import struct
import subprocess
import sys
import termios
import time
import uuid

MAX_FRAME = 256 * 1024
MAX_INPUT = 512 * 1024
CHUNK = 8192
UID = 65534
PROTOCOL = 7
SHARED_LANES = 8
HANDSHAKE_POLL_MS = 20
BASE_ENV = {
    "PATH": "/usr/bin:/bin",
    "HOME": "/workspace",
    "LANG": "C.UTF-8",
    "PYTHONUNBUFFERED": "1",
    "PYTHONDONTWRITEBYTECODE": "1",
}


def port():
    while True:
        try:
            return os.open("/dev/vport0p1", os.O_RDWR | os.O_CLOEXEC)
        except FileNotFoundError:
            time.sleep(0.02)


def enter_directory(cwd):
    # Look up every component as the tenant, relative to an already pinned
    # directory. No symlink traversal, even for an intermediate component.
    parts = cwd.split("/")
    if parts[:2] != ["", "workspace"] or any(p in {"", ".", ".."} for p in parts[2:]):
        raise ValueError("invalid cwd")
    flags = getattr(os, "O_PATH", os.O_RDONLY) | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
    fd = os.open("/workspace", flags)
    try:
        for part in parts[2:]:
            nxt = os.open(part, flags, dir_fd=fd)
            os.close(fd)
            fd = nxt
        os.fchdir(fd)
    finally:
        os.close(fd)


def check_directory(cwd):
    # The nested OCI runtime accepts a pathname. No other tenant process is
    # allowed in this VM between the unprivileged check and runtime launch.
    pid = os.fork()
    if pid == 0:
        try:
            os.setgroups([])
            os.setgid(UID)
            os.setuid(UID)
            enter_directory(cwd)
            os._exit(0)
        except BaseException:
            os._exit(1)
    return os.waitpid(pid, 0)[1] == 0


def resize(fd, window):
    rows, cols = window["rows"], window["cols"]
    if not (1 <= rows <= 4096 and 1 <= cols <= 4096):
        raise ValueError("invalid terminal dimensions")
    fcntl.ioctl(fd, termios.TIOCSWINSZ, struct.pack("HHHH", rows, cols, 0, 0))


def sandbox_child(cwd, application, job, terminal):
    # This process runs single-threaded. Drop all auxiliary groups before the uid.
    os.setgroups([])
    with open(job + "/cgroup.procs", "w", encoding="ascii") as target:
        target.write("0")
    if terminal:
        fcntl.ioctl(0, termios.TIOCSCTTY, 0)
    resource.setrlimit(resource.RLIMIT_NOFILE, (256, 256))
    resource.setrlimit(resource.RLIMIT_NPROC, (128, 128))
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    resource.setrlimit(resource.RLIMIT_FSIZE, (64 << 20, 64 << 20))
    if application:
        # The builder creates this fixed root. No untrusted path is resolved
        # before dropping credentials. The process inherits only its stdio.
        os.chroot("/agentbox/application")
        os.chdir("/")
    os.setgid(UID)
    os.setuid(UID)
    os.umask(0o077)
    enter_directory(cwd)


def encode(data):
    return base64.b64encode(data).decode("ascii")


def valid_id(value):
    return (
        isinstance(value, str) and len(value) == 32 and all(c in "0123456789abcdef" for c in value)
    )


class Supervisor:
    def __init__(self, parent=None):
        self.channel = port() if parent is None else parent.channel
        self.events = selectors.DefaultSelector() if parent is None else parent.events
        self.job = "/run/jobs/foreground" if parent is None else "/run/jobs/service"
        self.service = None
        self.members = {}
        self.backend = None
        self.terminal = None
        self.buffer = bytearray()
        self.proc = None
        self.output = set()
        self.pending = bytearray()
        self.eof = False
        self.fresh = True
        self.quiesced = False
        self.prepared = False
        self.probe = None
        self.epoch = None
        self.execution = None

    def send(self, kind, **fields):
        frame = dict(event=kind, **fields)
        if kind not in {"ready", "prepared", "online", "verified", "quiesced"}:
            if not self.epoch or not self.execution:
                raise ValueError("missing execution scope")
            frame = dict(epoch=self.epoch, execution=self.execution, body=frame)
        data = memoryview((json.dumps(frame) + "\n").encode())
        while data:
            size = os.write(self.channel, data)
            if size == 0:
                raise EOFError
            data = data[size:]

    def launch(self, argv, context):
        if self.proc is not None:
            raise ValueError("busy")
        self.fresh = False
        self.pending.clear()
        self.eof = False
        cwd = context.get("cwd", "/workspace")
        env = context.get("env", {})
        if set(context) - {"cwd", "env"} or any(
            not k.isascii()
            or not k.isidentifier()
            or k in {"HOME", "PWD", "OLDPWD", "LANG"}
            or k.startswith(("AGENTBOX_", "LD_", "DYLD_", "PYTHON", "LC_"))
            or "\0" in v
            for k, v in env.items()
        ):
            self.send("context_rejected")
            return
        application = argv[0] == "/agentbox/application"
        if application:
            try:
                with open("/agentbox/application.json", "rb") as source:
                    defaults = json.load(source)
            except FileNotFoundError:
                self.send("context_rejected")
                return
            argv = defaults["entrypoint"] + (argv[1:] or defaults["cmd"])
            env = defaults["env"] | env
        process_env = BASE_ENV | env
        if self.backend:
            if self.terminal or application or not check_directory(cwd):
                self.send("context_rejected")
                return
            argv = self.backend.command(argv, cwd, process_env)
            process_env = self.backend.runtime_env
            before_exec = self.backend.enter
        else:

            def before_exec():
                sandbox_child(cwd, application, self.job, self.terminal)

        master, slave = None, None
        try:
            if self.terminal:
                master, slave = os.openpty()
                resize(slave, self.terminal)
            self.proc = subprocess.Popen(
                argv,
                stdin=slave if self.terminal else subprocess.PIPE,
                stdout=slave if self.terminal else subprocess.PIPE,
                stderr=slave if self.terminal else subprocess.PIPE,
                start_new_session=True,
                preexec_fn=before_exec,
                bufsize=0,
                env=process_env,
            )
        except subprocess.SubprocessError:
            self.send("context_rejected")
            return
        except OSError as error:
            self.send("stderr", data=encode((str(error) + "\n").encode()))
            self.send("exit", code=127)
            return
        finally:
            if slave is not None:
                os.close(slave)
            if master is not None and self.proc is None:
                os.close(master)
        if self.terminal:
            self.proc.stdin = os.fdopen(os.dup(master), "wb", buffering=0)
            self.proc.stdout = os.fdopen(master, "rb", buffering=0)
        os.set_blocking(self.proc.stdin.fileno(), False)
        for stream in ["stdout"] if self.terminal else ["stdout", "stderr"]:
            pipe = getattr(self.proc, stream)
            self.output.add(pipe)
            self.events.register(pipe, selectors.EVENT_READ, (self, stream))

    def close_input(self):
        if self.proc is None or self.proc.stdin.closed:
            return
        if self.proc.stdin in self.events.get_map():
            self.events.unregister(self.proc.stdin)
        if self.pending:
            self.send("consumed", size=len(self.pending))
            self.pending.clear()
        if self.terminal and self.eof and self.proc.returncode is None:
            # In canonical mode VEOF indicates end of input without closing
            # the master (which is also used to drain terminal output).
            try:
                os.write(self.proc.stdin.fileno(), b"\x04")
            except BlockingIOError:
                self.events.register(self.proc.stdin, selectors.EVENT_WRITE, (self, "stdin"))
                return
            except OSError as exc:
                if exc.errno != errno.EIO:
                    raise
        self.proc.stdin.close()

    def write_input(self):
        if not self.pending:
            self.close_input()
            return
        try:
            sent = os.write(self.proc.stdin.fileno(), self.pending)
            del self.pending[:sent]
            self.send("consumed", size=sent)
        except BlockingIOError:
            return
        except OSError as exc:
            if exc.errno not in (errno.EPIPE, errno.EIO):
                raise
            self.close_input()
            return
        if not self.pending:
            self.events.unregister(self.proc.stdin)
            if self.eof:
                self.close_input()

    def identity(self):
        # The Linux boot ID may already be cached when the snapshot is saved.
        # Present a fresh ID through both procfs and machine-id on each restore.
        identity = uuid.uuid4()
        path = "/run/boot_id"
        bind = not os.path.exists(path)
        with open(path, "w", encoding="ascii") as file:
            file.write(str(identity) + "\n")
        if bind:
            if (
                ctypes.CDLL(None).mount(
                    path.encode(), b"/proc/sys/kernel/random/boot_id", None, 4096, None
                )
                != 0
            ):  # MS_BIND
                raise OSError("cannot rotate guest identity")
        with open("/etc/machine-id", "w", encoding="ascii") as file:
            file.write(identity.hex + "\n")
        with open("/proc/sys/kernel/hostname", "w", encoding="ascii") as file:
            file.write("guest-" + identity.hex[:12])
        with open("/proc/sys/kernel/random/boot_id", encoding="ascii") as file:
            if file.read().strip() != str(identity):
                raise OSError("guest identity mismatch")
        return identity.hex

    def initialize(self, msg):
        if self.epoch is not None:
            raise ValueError("invalid verification epoch")
        if not self.fresh or self.proc or self.pending or self.output or self.buffer:
            raise ValueError("unexpected state during verification")
        if msg["op"] == "prepare":
            # Only this fixed, tenant-free exchange precedes snapshot creation.
            if self.prepared or msg != {"op": "prepare", "version": PROTOCOL}:
                raise ValueError("invalid preparation")
            self.prepared = True
            extra = {}
            if os.path.isfile("/agentbox/profile"):
                with open("/agentbox/profile", encoding="ascii") as marker:
                    extra["tools"] = marker.read(16).strip()
                if extra["tools"] in {"container", "gvisor"}:
                    sys.path.insert(0, "/agentbox")
                    from isolated import Backend

                    self.backend = Backend(extra["tools"])
                    self.backend.probe()
            self.send("prepared", version=PROTOCOL, **extra)
            return
        if not self.prepared:
            raise ValueError("not prepared")
        if msg["op"] == "probe":
            if self.probe or set(msg) != {"op", "nonce"} or not valid_id(msg["nonce"]):
                raise ValueError("invalid probe")
            self.probe = msg["nonce"]
            self.send("online", nonce=self.probe)
            return
        if (
            not self.probe
            or set(msg) != {"op", "challenge", "seed", "nonce"}
            or msg["nonce"] != self.probe
            or not valid_id(msg["challenge"])
        ):
            raise ValueError("invalid verification epoch")
        # Mix fresh host entropy after restore. Never store a tenant key in the image.
        seed = base64.b64decode(msg["seed"], validate=True)
        if len(seed) != 64:
            raise ValueError("bad seed")
        with open("/dev/urandom", "wb", buffering=0) as random:
            if random.write(seed) != len(seed):
                raise OSError("incomplete reseed")
            # RNDRESEEDCRNG asks the kernel to immediately reseed its CRNG.
            fcntl.ioctl(random.fileno(), 0x5207)
        self.epoch = msg["challenge"]
        self.send(
            "verified",
            challenge=self.epoch,
            nonce=self.probe,
            fresh=self.fresh,
            identity=self.identity(),
            clean=not os.listdir("/workspace") and not os.listdir("/tmp"),
            sample=encode(os.urandom(32)),
        )
        self.probe = None

    def handle(self, msg):
        if self.quiesced:
            raise ValueError("guest already quiesced")
        if msg.get("op") == "quiesce":
            if (
                not self.epoch
                or msg.get("epoch") != self.epoch
                or not valid_id(msg.get("nonce"))
                or set(msg) != {"op", "epoch", "nonce"}
            ):
                raise ValueError("invalid quiesce request")
            if (
                self.proc
                or self.pending
                or self.output
                or self.buffer
                or self.service
                or self.members
            ):
                raise ValueError("guest still busy")
            # This incarnation accepts no more work, even if pause fails.
            self.quiesced = True
            self.send("quiesced", epoch=self.epoch, nonce=msg["nonce"])
            return
        if msg.get("op") in {"prepare", "probe", "verify"}:
            self.initialize(msg)
            return
        if not self.epoch or msg.get("epoch") != self.epoch or not valid_id(msg.get("execution")):
            raise ValueError("stale generation")
        execution = msg["execution"]
        body = msg["body"]
        if self.backend and ("lane" in body or body.get("service") or body.get("terminal")):
            raise ValueError("unexpected nested command")
        if body["op"] == "exec" and "lane" in body:
            # Trusted peers share the filesystem and uid. Each command still
            # gets its own child cgroup, input credit and output stream.
            lane = body["lane"]
            if (
                type(lane) is not int
                or not 0 <= lane < SHARED_LANES
                or self.job != "/run/jobs/foreground"
                or self.service
                or self.proc
                or (lane in self.members and self.members[lane].proc)
            ):
                raise ValueError("unexpected shared command")
            self.fresh = False
            peer = Supervisor(self)
            peer.epoch = self.epoch
            peer.job = f"/run/jobs/member-{lane}"
            os.makedirs(peer.job, exist_ok=True)
            self.members[lane] = peer
            peer.handle(msg | {"body": {k: v for k, v in body.items() if k != "lane"}})
            return
        if self.members:
            for peer in self.members.values():
                if peer.execution == execution:
                    peer.handle(msg)
                    return
            raise ValueError("unknown shared command")
        if body["op"] == "exec" and body.get("service"):
            if self.job != "/run/jobs/foreground" or (self.service and self.service.proc):
                raise ValueError("unexpected service")
            self.fresh = False
            self.service = Supervisor(self)
            self.service.epoch = self.epoch
            self.service.handle(msg | {"body": body | {"service": False}})
            return
        if self.service and self.service.execution == execution:
            self.service.handle(msg)
            return
        msg = body
        op = msg["op"]
        if op == "exec":
            if self.execution == execution or self.proc is not None:
                raise ValueError("unexpected command")
            self.execution = execution
            self.terminal = msg.get("terminal")
            self.launch(msg["argv"], msg.get("context", {}))
        elif execution != self.execution:
            raise ValueError("stale command")
        elif not self.proc:
            # Late input for an already completed command is discarded.
            return
        elif op == "stdin" and self.proc:
            chunk = base64.b64decode(msg["data"], validate=True)
            if self.proc.stdin.closed or self.eof:
                self.send("consumed", size=len(chunk))
                return
            if len(self.pending) + len(chunk) > MAX_INPUT:
                raise ValueError("stdin backpressure")
            if not self.pending and chunk:
                self.events.register(self.proc.stdin, selectors.EVENT_WRITE, (self, "stdin"))
            self.pending.extend(chunk)
        elif op == "eof" and self.proc:
            self.eof = True
            if not self.pending:
                self.close_input()
        elif op == "signal" and msg["number"] in (1, 2, 3, 9, 10, 12, 15, 18, 19):
            if self.proc.poll() is None:
                try:
                    os.killpg(self.proc.pid, msg["number"])
                except ProcessLookupError:
                    pass
        elif op == "resize" and self.terminal:
            if not self.proc.stdout.closed:
                resize(self.proc.stdout.fileno(), msg)
        elif op == "cancel" and self.proc:
            self.terminate_descendants()
        else:
            raise ValueError("unknown input")

    def terminate_descendants(self):
        # Each command enters a fixed root-owned guest cgroup before setuid.
        # Detached children stay in that cgroup. A service uses a separate one.
        with open(self.job + "/cgroup.kill", "w", encoding="ascii") as target:
            target.write("1")

    def control(self):
        block = os.read(self.channel, CHUNK)
        if not block:
            raise EOFError
        self.buffer.extend(block)
        if len(self.buffer) > MAX_FRAME:
            raise ValueError("frame too large")
        while b"\n" in self.buffer:
            raw, _, self.buffer = self.buffer.partition(b"\n")
            self.handle(json.loads(raw))

    def reap(self):
        if not self.proc or self.proc.poll() is None:
            return
        self.terminate_descendants()
        self.close_input()
        if not self.output:
            with open(self.job + "/cgroup.events", encoding="ascii") as source:
                if "populated 1" in source.read():
                    return
            if self.backend:
                self.backend.finish()
            self.send("exit", code=self.proc.returncode)
            self.proc = None

    def children(self):
        # PID 1 must also reap orphans while a different job is still active.
        while True:
            try:
                pid, status = os.waitpid(-1, os.WNOHANG)
            except ChildProcessError:
                break
            if pid == 0:
                break
            for job in (self, self.service, *self.members.values()):
                if job and job.proc and job.proc.pid == pid:
                    job.proc.returncode = os.waitstatus_to_exitcode(status)
        self.reap()
        if self.service:
            self.service.reap()
        for peer in self.members.values():
            peer.reap()

    def on_pipe(self, key, stream):
        if key.fileobj.closed:
            return
        if stream == "stdin":
            self.write_input()
            return
        try:
            block = os.read(key.fd, CHUNK)
        except OSError as exc:
            if not self.terminal or exc.errno != errno.EIO:
                raise
            block = b""
        if block:
            self.send(stream, data=encode(block))
        else:
            self.events.unregister(key.fileobj)
            self.output.remove(key.fileobj)
            key.fileobj.close()

    def handshake(self):
        # A restored epoll wait may depend on one device notification. poll()
        # checks the port's read condition again on every call. Only PID 1 can
        # read this port. The shim owns the hard deadline for this exchange.
        poller = select.poll()
        poller.register(self.channel, select.POLLIN)
        self.send("ready", version=PROTOCOL)
        while self.epoch is None:
            for _, flags in poller.poll(HANDSHAKE_POLL_MS):
                if flags != select.POLLIN:
                    raise EOFError
                self.control()

    def run(self):
        self.handshake()
        self.events.register(self.channel, selectors.EVENT_READ, "control")
        while True:
            active = (
                self.proc
                or (self.service and self.service.proc)
                or any(peer.proc for peer in self.members.values())
            )
            for key, _ in self.events.select(timeout=0.03 if active else None):
                if key.data == "control":
                    self.control()
                else:
                    job, stream = key.data
                    job.on_pipe(key, stream)
            self.children()


if __name__ == "__main__":
    if os.getpid() != 1:
        raise SystemExit("must be PID 1 in the AgentBox guest")
    if ctypes.CDLL(None).prctl(38, 1, 0, 0, 0) != 0:  # PR_SET_NO_NEW_PRIVS
        raise SystemExit("cannot set no_new_privs")
    Supervisor().run()
