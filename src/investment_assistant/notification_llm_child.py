"""Watchdog for the tool-free CLI; kill its process group if its owner exits."""

import os
import signal
import subprocess
import sys
import time


def main():
    timeout, parent = min(300, float(sys.argv[1])), int(sys.argv[2])
    process = subprocess.Popen(sys.argv[3:])
    deadline = time.monotonic() + timeout
    while process.poll() is None:
        if os.getppid() != parent or time.monotonic() >= deadline:
            os.killpg(os.getpgrp(), signal.SIGTERM)
        time.sleep(0.2)
    raise SystemExit(process.returncode)


if __name__ == '__main__':
    main()
