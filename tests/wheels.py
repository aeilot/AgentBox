"""Install a pinned, offline Python dependency and replace the private VM."""

import asyncio

from harness import ROOT, Host, options
from lifecycle import expect, project

# isort: split
from agentbox import Wheelhouse

PINS = {
    "idna-3.11-py3-none-any.whl": "771a87f49d9defaf64091e6e6fe9c18d4833f140bd19464795bc32d966ca37ea",
    "pip-26.3.1-py3-none-any.whl": "5a08f47025d7d2502ca1434017098ba9ad26ab253cbfde8065aa4accc0d22afb",
}


async def main():
    packages = Wheelhouse(ROOT / ".build/wheelhouse", PINS)
    with Host(options(), slots=1, pool=False) as host:
        group = await project(host, "user", allow=False)
        probe = ["python", "-c", "import importlib.util as u; assert u.find_spec('idna') is None"]
        async with group.lease("setup", image=host.digest) as guest:
            assert (await guest.run(probe)).code == 0
            result = await packages.install(guest, "idna==3.11")
            assert "idna-3.11" in result
            check = await guest.run(["python", "-c", "import idna; print(idna.__version__)"])
            assert check.stdout == b"3.11\n", check
            assert (
                await guest.run(["sh", "-c", 'test -z "$(ls -A | grep agentbox-wheels)"'])
            ).code == 0
            await expect("Conflict", packages.install(guest, "idna"))
        async with group.lease("clean", image=host.digest) as guest:
            assert (await guest.run(probe)).code == 0
        await group.delete()
        host.verify_history(host.inspect(), empty=True)
        print(
            "PASS  offline guest pip with pinned code, exact version, site conflict and clean replacement"
        )


if __name__ == "__main__":
    asyncio.run(main())
