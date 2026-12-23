"""Role bootstrap for Python workloads. This module runs only as the unprivileged guest user."""

import json
import sys

_LIMIT = 128 * 1024
_input = sys.stdin.buffer
_output = sys.stdout.buffer


def _send(kind, **payload):
    encoded = json.dumps(
        dict(kind=kind, **payload), allow_nan=False, separators=(",", ":")
    ).encode()
    if len(encoded) > _LIMIT:
        raise ValueError("message too large")
    _output.write(encoded + b"\n")
    _output.flush()


def _receive():
    line = _input.readline(_LIMIT + 2)
    if not line:
        raise EOFError
    if len(line) > _LIMIT + 1 or not line.endswith(b"\n"):
        raise ValueError("invalid message")
    return json.loads(line)


def send_message(target, data):
    _send("request", target=target, data=data)
    response = _receive()
    if response["kind"] != "reply":
        raise RuntimeError("unexpected reply")
    return response["data"]


def publish_event(name, data):
    _send("publish", name=name, data=data)


def _load(spec):
    if spec is None:
        return None
    namespace = {"__name__": "__agentbox_role__"}
    exec(compile(spec["source"], "<role>", "exec"), namespace)
    return namespace[spec["name"]]


def main():
    sys.modules["agentbox_guest"] = sys.modules[__name__]
    sys.stdout = sys.stderr
    boot = _receive()
    task = _load(boot["task"])
    handler = _load(boot["handler"])
    events = {name: _load(spec) for name, spec in boot["events"].items()}
    _send("ready")
    if task:
        task()
        return
    while True:
        msg = _receive()
        if msg["kind"] == "stop":
            return
        if msg["kind"] == "message":
            result = handler(msg["sender"], msg["data"])
            _send("response", id=msg["id"], data=result)
        elif msg["kind"] == "event":
            events[msg["name"]](msg["data"])
        else:
            raise ValueError("invalid role command")


if __name__ == "__main__":
    main()
