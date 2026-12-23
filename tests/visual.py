"""Optional W9 check. Build both private tool images before running on the selected host."""

import asyncio
import http.client
import json
import re
import struct
from pathlib import Path
from urllib.parse import urlsplit

from harness import ROOT, Group, Host, options
from jobs import until
from lifecycle import expect, rows

FIXTURE = """
from http.server import BaseHTTPRequestHandler, HTTPServer
class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.send_header("Content-Type","text/html")
        self.end_headers()
        self.wfile.write(b'''<title>AgentBox fixture</title>
        <h1>Controlled page</h1><button onclick="document.title='Clicked'">Go</button>''')
server=HTTPServer(("127.0.0.1",8000),Handler)
print("serving",flush=True)
server.serve_forever()
"""
URL = "http://127.0.0.1:8000/"


def extend(parser):
    parser.add_argument("--browser-dir", type=Path)
    parser.add_argument("--desktop-dir", type=Path)
    parser.add_argument("--cdp", action="store_true", help="use the websockets CDP test client")
    parser.add_argument("--only", choices=["browser", "desktop"])


def configure(host, args):
    profiles = []
    for role, memory in (("desktop", 1024), ("browser", 2048)):
        if args.only and role != args.only:
            continue
        folder = getattr(args, role + "_dir") or ROOT / ".build" / (args.arch + "-" + role)
        selector = dict(
            tools=role,
            image_dir=str(folder.resolve()),
            image_digest=(folder / "digest").read_text().strip(),
            guest_memory_mib=memory,
            vcpus=2,
            slot_memory_mib=memory + 384,
        )
        if role == "browser":
            selector["network"] = dict(name="browser-control", ingress=[9222])
        profiles.append(selector)
    path = host.root / "profiles.json"
    path.write_text(json.dumps(profiles))
    host.args.extend(["--profiles-file", path])
    return profiles


def new_page(port):
    client = http.client.HTTPConnection("127.0.0.1", port, timeout=4)
    try:
        client.request("PUT", "/json/new?about:blank")
        reply = client.getresponse()
        assert reply.status == 200
        path = urlsplit(json.loads(reply.read(65536))["webSocketDebuggerUrl"]).path
        assert re.fullmatch("/devtools/page/[0-9a-fA-F]+", path)
        return f"ws://127.0.0.1:{port}" + path
    finally:
        client.close()


async def cdp(browser):
    from websockets.asyncio.client import connect

    async with browser.agent.forward_port(browser.port) as port:
        uri = await asyncio.to_thread(new_page, port)
        async with connect(uri, proxy=None) as ws:
            seq = 0
            loaded = False

            async def receive():
                nonlocal loaded
                obj = json.loads(await ws.recv())
                if obj.get("method") == "Page.loadEventFired":
                    loaded = True
                return obj

            async def request(method, **params):
                nonlocal seq
                seq += 1
                await ws.send(json.dumps(dict(id=seq, method=method, params=params)))
                while True:
                    reply = await receive()
                    if reply.get("id") == seq:
                        return reply["result"]

            await request("Page.enable")
            loaded = False
            await request("Page.navigate", url=URL)
            async with asyncio.timeout(10):
                while not loaded:
                    await receive()
            title = await request("Runtime.evaluate", expression="document.title")
            assert title["result"]["value"] == "AgentBox fixture"
            result = await request(
                "Runtime.evaluate",
                expression="document.querySelector('button').click(); document.title",
            )
            assert result["result"]["value"] == "Clicked"


async def playwright_check(browser):
    from playwright.async_api import async_playwright

    async with async_playwright() as pw, browser.connect(pw) as context:
        page = await context.new_page()
        await page.goto(URL, timeout=10000)
        assert await page.title() == "AgentBox fixture"
        assert await page.locator("h1").text_content() == "Controlled page"
        await page.get_by_role("button").click(timeout=5000)
        assert await page.title() == "Clicked"
        assert (await page.screenshot()).startswith(b"\x89PNG")


async def browser_check(group, image, use_cdp):
    async with group.browser("browser", image=image, network="browser-control") as browser:
        task = await browser.agent.start(["python3", "-c", FIXTURE])
        await until(task, b"serving\n")
        await (cdp(browser) if use_cdp else playwright_check(browser))
    await expect("StaleLease", browser.agent.open_port(9222))
    print(
        "PASS  Chromium inside private guest, controlled page, title, interaction and cleanup",
        "CDP" if use_cdp else "Playwright",
    )


async def desktop_check(group, image):
    command = [
        "xterm",
        "-title",
        "AgentBoxTerminal",
        "-e",
        "sh",
        "-c",
        'read text; printf %s "$text" > /workspace/typed',
    ]
    async with group.desktop(
        "desktop", image=image, width=800, height=600, application=command
    ) as desktop:
        assert (await desktop.agent.network_info())["name"] == "none"
        window = await desktop.run(
            ["xdotool", "search", "--sync", "--onlyvisible", "--name", "AgentBoxTerminal"],
            timeout_s=8,
        )
        assert window.code == 0, (window, await desktop.job.read())
        wid = window.stdout.splitlines()[0].decode()
        assert wid.isdigit()
        data = await desktop.screenshot()
        assert data[:8] == b"\x89PNG\r\n\x1a\n" and struct.unpack_from("!II", data, 16) == (
            800,
            600,
        )
        await desktop.click(12, 17)
        assert (await desktop.run(["xdotool", "windowfocus", "--sync", wid])).code == 0
        await desktop.type_text("text42")
        await desktop.key("Return")
        async with asyncio.timeout(8):
            assert await desktop.job.wait() == 0
        assert (await desktop.agent.run(["cat", "typed"])).stdout == b"text42"
    print("PASS  authenticated offline X11, real terminal input, 800x600 screenshot and shutdown")


async def run(args):
    host = Host(args, slots=4, pool=False)
    profiles = configure(host, args)
    with host:
        client = host.provision("visual", networks=["browser-control"])
        group = await Group.create(client=client, name="app", cpu=2, memory=2560)
        try:
            for profile in profiles:
                image = profile["image_digest"]
                spec = dict(
                    image=image,
                    vcpus=2,
                    guest_memory=profile["guest_memory_mib"],
                    network=profile.get("network", {}).get("name", "none"),
                )
                await expect("IsolationUnavailable", group.spawn("pool", reuse="fresh", **spec))
                await expect("InvalidInput", group.open_session("retained", **spec))
                if profile["tools"] == "desktop":
                    await desktop_check(group, image)
                else:
                    await browser_check(group, image, args.cdp)
                assert not await group.agents()
        finally:
            await group.delete(force=True)
        assert not rows(host, "quarantine")
        assert len(rows(host, "destroyed")) == len(profiles)
        host.verify_history(host.inspect(), empty=True)


if __name__ == "__main__":
    asyncio.run(run(options(extend)))
