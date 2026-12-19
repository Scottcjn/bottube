#!/usr/bin/env python3
"""Install pip packages with bounded retries.

A single ``pip install`` against a degraded package index either hangs
until the step timeout or fails the job outright — the same
infrastructure-blames-the-contributor pattern as
rustchain-bounties#16472. This wrapper:

- always passes ``--timeout 30 --retries 5`` to pip (per-connection
  timeout and pip's own network retries),
- retries the whole command up to 3 attempts with backoff (5s, 15s)
  when pip exits non-zero, so a transient index 503 self-heals,
- streams pip's output unchanged and exits with pip's final exit code,
  so a genuinely broken requirement still fails the step fast.

Usage: pip_install.py [pip install args...]
Example: pip_install.py -r requirements-ci.txt
"""

from __future__ import annotations

import subprocess
import sys
import time

ATTEMPTS = 3
BACKOFF_SECONDS = (5, 15)
PIP_FLAGS = ("--timeout", "30", "--retries", "5")


def install(args: list[str], runner=subprocess.run, sleep=time.sleep) -> int:
    cmd = [sys.executable, "-m", "pip", "install", *PIP_FLAGS, *args]
    code = 1
    for attempt in range(1, ATTEMPTS + 1):
        result = runner(cmd)
        code = result.returncode
        if code == 0:
            return 0
        if attempt < ATTEMPTS:
            delay = BACKOFF_SECONDS[min(attempt - 1, len(BACKOFF_SECONDS) - 1)]
            print(
                f"::warning::pip install attempt {attempt}/{ATTEMPTS} failed "
                f"(exit {code}); retrying in {delay}s (package index may be degraded)",
                flush=True,
            )
            sleep(delay)
    print(
        f"::error::pip install failed after {ATTEMPTS} attempts (exit {code}). "
        "If the log shows network/5xx errors this is package-index "
        "infrastructure, not the change under test.",
        flush=True,
    )
    return code


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if not args:
        print("::error::pip_install.py needs at least one package or -r file", file=sys.stderr)
        return 2
    return install(args)


if __name__ == "__main__":
    sys.exit(main())
