"""Exercise the guide as a local application using the installed wheel and host."""

import os
import subprocess
import sys
from pathlib import Path

import agentbox


def main():
    if sys.prefix == sys.base_prefix or not Path(agentbox.__file__).is_relative_to(sys.prefix):
        raise RuntimeError("expected the SDK from the application virtual environment")
    guide = Path("docs/guide.md").read_text()
    section = guide.split("### Run the BoxLite AI Pipeline\n", 1)[1]
    script = section.split("```sh\n", 1)[1].split("\n```", 1)[0]
    env = dict(os.environ, PATH=f"{Path(sys.executable).parent}:/usr/bin:/bin")
    result = subprocess.run(
        ["/bin/sh", "-c", script], check=True, env=env, stdout=subprocess.PIPE, timeout=210
    )
    if b"Pipeline succeeded, 0 resets verified, 3 VMs destroyed" not in result.stdout:
        raise RuntimeError("unexpected pipeline receipt")
    print("PASS  installed wheel and host ran the three-VM AI Pipeline from the guide")


if __name__ == "__main__":
    main()
