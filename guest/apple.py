"""PID 1 for the Apple guest."""

import ctypes
import errno
import os
import select
import selectors
import signal
import stat
import sys
import time

if __package__:
    from .guest import HANDSHAKE_POLL_MS, PROTOCOL, Supervisor
else:
    sys.path.insert(0, "/agentbox")
    from guest import HANDSHAKE_POLL_MS, PROTOCOL, Supervisor


def runtime_layer():
    if not os.path.ismount("/runtime"):
        return False
    with open("/proc/mounts", encoding="ascii") as mounts:
        (mount,) = [fields for line in mounts if (fields := line.split())[1] == "/runtime"]
    if mount[:3] != ["/dev/vda", "/runtime", "squashfs"] or not {"ro", "nodev", "nosuid"}.issubset(
        mount[3].split(",")
    ):
        raise ValueError("unsafe runtime layer mount")
    return True


def restored_port(channel):
    # Linux removes the port from its lookup table before removing the
    # device node. The new node can also appear before the driver is ready.
    # Hold the old descriptor until we prove the new node replaced it.
    previous = os.fstat(channel)
    deadline = time.monotonic() + 1
    while True:
        try:
            fd = os.open("/dev/vport0p1", os.O_RDWR | os.O_CLOEXEC)
        except OSError as exc:
            if exc.errno not in (errno.ENOENT, errno.ENXIO) or time.monotonic() >= deadline:
                raise
            time.sleep(0.00025)
            continue
        try:
            current = os.fstat(fd)
            if (
                not stat.S_ISCHR(current.st_mode)
                or current.st_dev != previous.st_dev
                or current.st_rdev != previous.st_rdev
                or current.st_ino == previous.st_ino
            ):
                raise ValueError("unexpected restored console device")
        except BaseException:
            os.close(fd)
            raise
        return fd


class AppleSupervisor(Supervisor):
    empty_packet = False

    def control(self):
        # A VZ port can deliver an empty virtqueue buffer between pages
        # of one frame. Linux reports a disconnected port through POLLHUP.
        # Keep the partial frame on the same live descriptor. Only the
        # pre-lease handshake below is allowed to replace a descriptor.
        try:
            super().control()
        except EOFError:
            if not self.epoch or self.quiesced or self.empty_packet:
                raise
            poller = select.poll()
            poller.register(self.channel, select.POLLIN)
            if any(flags != select.POLLIN for _, flags in poller.poll(0)):
                raise
            self.empty_packet = True
        else:
            self.empty_packet = False

    def handshake(self):
        self.send("ready", version=PROTOCOL, reconnect=True, runtime_layer=runtime_layer())
        # The host waits for a second, distinct greeting after VZ restore.
        # Never accept an old frame across a port disconnect.
        for restored in (False, True):
            poller = select.poll()
            poller.register(self.channel, select.POLLIN)
            if restored:
                self.send("ready", version=PROTOCOL, restored=True)
            while self.epoch is None:
                events = poller.poll(HANDSHAKE_POLL_MS)
                if not events:
                    continue
                flags = events[0][1]
                if flags == select.POLLIN:
                    self.control()
                    continue
                if flags not in (select.POLLHUP, select.POLLHUP | select.POLLIN):
                    raise EOFError
                if restored or not self.prepared or self.probe or self.buffer:
                    raise EOFError
                if flags & select.POLLIN and os.read(self.channel, 1):
                    raise ValueError("data on disconnected port")
                replacement = restored_port(self.channel)
                os.close(self.channel)
                self.channel = replacement
                break
            else:
                return
        raise EOFError

    def run(self):
        # A pipe EOF can precede waitpid readiness. Wake the selector on exit
        # instead of waiting for the periodic descendant cleanup tick.
        reader, writer = os.pipe2(os.O_NONBLOCK | os.O_CLOEXEC)
        signal.signal(signal.SIGCHLD, lambda *_: None)
        signal.set_wakeup_fd(writer, warn_on_full_buffer=False)
        self.events.register(reader, selectors.EVENT_READ, (self, "child"))
        super().run()

    def on_pipe(self, key, stream):
        if stream == "child":
            os.read(key.fd, 4096)
        else:
            super().on_pipe(key, stream)


if __name__ == "__main__":
    if os.getpid() != 1 or ctypes.CDLL(None).prctl(38, 1, 0, 0, 0) != 0:
        raise SystemExit("unsafe guest initialization")
    AppleSupervisor().run()
