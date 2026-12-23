"""Normalize exec failure in a nested task after OCI has dropped credentials."""

import os
import sys

if __name__ == "__main__":
    if os.getpid() != 1 or os.geteuid() != 65534 or os.getegid() != 65534:
        raise SystemExit("unexpected task identity")
    try:
        os.execvp(sys.argv[1], sys.argv[1:])
    except OSError as exc:
        print(exc.strerror, file=sys.stderr)
        sys.exit(127)
