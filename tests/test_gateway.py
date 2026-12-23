"""Protocol and startup checks that never require a service or a key."""

import asyncio
import sys
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "sdk/python"))
from agentbox import AgentBoxError  # noqa: E402
from agentbox.gateway import Gateway, _read, command  # noqa: E402


class Scope(unittest.IsolatedAsyncioTestCase):
    async def test_wire(self):
        reader = asyncio.StreamReader()
        reader.feed_data(b'{"v":1,"v":2}\n')
        with self.assertRaises(AgentBoxError):
            await _read(reader)
        gid = "a" * 32
        valid = dict(op="exec", group=gid, argv=["id"], context={}, timeout_s=5)

        def parse(data):
            return command({"v": 1, "command": data}, [gid])

        self.assertEqual(parse(valid), valid)
        self.assertIsNone(parse({"op": "groups"}))
        for bad in (
            {"profile": {}},
            {"group": "b" * 32},
            {"group": []},
            {"argv": "id"},
            {"argv": []},
            {"argv": ["id", 42]},
            {"timeout_s": True},
            {"context": {"env": {"FOO": 1}}},
            {"context": {"network": "all"}},
            {"op": "import_workspace"},
        ):
            with self.assertRaises(AgentBoxError):
                parse(valid | bad)

    async def test_requires_enforced_image_and_concrete_private_address(self):
        image = "sha256:" + "0" * 64
        good = dict(image=image, dev=False, enforced=True, accel="kvm")
        client = AsyncMock()
        with (
            patch("agentbox.gateway.tls_context"),
            patch("agentbox.gateway.ssl.PEM_cert_to_DER_cert"),
        ):
            gateway = Gateway(
                client, groups=["a" * 32], image=image, ca="", cert="", key="", client_cert=__file__
            )
        for change in ({"dev": True}, {"enforced": False}, {"accel": "hvf"}, {"image": ""}):
            client.info.return_value = good | change
            with self.assertRaises(AgentBoxError):
                await gateway._host()
        client.info.return_value = good
        await gateway._host()
        for host in ("0.0.0.0", "::", "224.0.0.1"):
            with self.assertRaises(ValueError):
                async with gateway.listen(host):
                    self.fail("unexpected bind")
