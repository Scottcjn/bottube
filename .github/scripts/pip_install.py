#!/usr/bin/env python3
"""Install pip packages with bounded, network-only retries.

A single ``pip install`` against a degraded package index either hangs
until the step timeout or fails the job outright — the same
infrastructure-blames-the-contributor pattern as
rustchain-bounties#16472. This wrapper:

- always passes ``--timeout 30 --retries 5`` to pip (per-connection
  timeout and pip's own network retries),
- retries the whole command up to 3 attempts with backoff (5s, 15s)
  only when pip's output shows a network/index failure (timeouts,
  connection errors, 5xx responses), so a transient index 503
  self-heals,
- fails immediately, with pip's exit code, on a non-network error
  (bad requirement, missing distribution, build failure): retrying
  those cannot help and only delays the real signal,
- streams pip's output unchanged and exits with pip's final exit code.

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

NETWORK_MARKERS = (
    "timeout",
    "timed out",
    "connection",
    "network",
    "temporary failure",
    "name or service not known",
    "503",
    "502",
    "504",
    "service unavailable",
    "bad gateway",
    "gateway timeout",
    "ssl",
    "eof occurred",
    "connection reset",
    "connection aborted",
    "read timed out",
    "max retries exceeded",
    "newconnectionerror",
    "proxyerror",
    "remote disconnected",
)

NON_NETWORK_MARKERS = (
    "no matching distribution",
    "could not find a version that satisfies",
    "invalid requirement",
    "no such option",
    "error: invalid",
    "failed building wheel",
    "metadata-generation-failed",
    "subprocess-exited-with-error",
    "resolutionimpossible",
    "conflicting dependencies",
)


def is_network_failure(output: str) -> bool:
    """True only when pip's output points at the network/index."""
    text = (output or "").lower()
    if any(marker in text for marker in NON_NETWORK_MARKERS):
        return False
    return any(marker in text for marker in NETWORK_MARKERS)


def install(args: list[str], runner=subprocess.run, sleep=time.sleep) -> int:
    cmd = [sys.executable, "-m", "pip", "install", *PIP_FLAGS, *args]
    code = 1
    for attempt in range(1, ATTEMPTS + 1):
        result = runner(cmd, capture_output=True, text=True)
        out = (result.stdout or "") + (result.stderr or "")
        if out:
            sys.stdout.write(out)
            if not out.endswith("\n"):
                sys.stdout.write("\n")
            sys.stdout.flush()
        code = result.returncode
        if code == 0:
            return 0
        if not is_network_failure(out):
            print(
                f"::error::pip install failed (exit {code}) with a "
                "non-network error; not retrying — this is the "
                "requirement or the build, not the package index.",
                flush=True,
            )
            return code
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
        "The log shows network/5xx errors — this is package-index "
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
