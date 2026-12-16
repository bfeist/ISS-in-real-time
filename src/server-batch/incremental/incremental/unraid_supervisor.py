"""Run a stage on Linux while its owning SSH connection keeps stdin open."""

import os
import select
import signal
import subprocess
import sys


def main() -> int:
    child = subprocess.Popen(sys.argv[1:], stdin=subprocess.DEVNULL, start_new_session=True)
    try:
        while child.poll() is None:
            if select.select([sys.stdin], [], [], 0.25)[0] and not os.read(0, 1):
                return 130
        return child.returncode if child.returncode >= 0 else 128 - child.returncode
    finally:
        if child.returncode is None:
            # uv and the script share a process group. Stop both on disconnect.
            os.killpg(child.pid, signal.SIGTERM)
            try:
                child.wait(timeout=2)
            except subprocess.TimeoutExpired:
                pass
            try:
                os.killpg(child.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            child.wait()


if __name__ == "__main__":
    sys.exit(main())
