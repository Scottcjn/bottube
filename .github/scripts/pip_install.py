#!/usr/bin/env python3
"""Install pip packages with bounded, network-only retries.

A single ``pip install`` against a degraded package index either hangs
until the step timeout or fails the job outright — the same
infrastructure-blames-the-contributor pattern as
rustchain-bounties#16472. This wrapper:

- always passes ``--timeout 30 --retries 5`` to pip (per-connection
  timeout and pip's own network retries),
- streams pip's output line by line as it is produced, so the log
  survives even if the step is later cut off by its timeout (output
  buffered until process exit would be lost with the step),
- retries the whole command up to 3 attempts with backoff (5s, 15s)
  only when pip's output shows a network/index failure, so a
  transient index 503 self-heals,
- fails immediately, with pip's exit code, on a non-network error
  (bad requirement, build failure): retrying those cannot help and
  only delays the real signal,
- exits with pip's final exit code.

Index-down vs bad requirement: when the index is unreachable or
returns 5xx, pip still ends with "No matching distribution found" /
"Could not find a version that satisfies ... (from versions: none)"
— the same words as a genuinely bad requirement. The two are told
apart by the fetch evidence earlier in the output: connection
errors, timeouts, 5xx responses, or failed URL fetches mean the
index never answered, so the "no matching distribution" line is an
infrastructure verdict and the install is retried. A bad requirement
against a healthy index shows the versions the index *did* offer
("from versions: 1.0, 2.0") with no fetch failure, and fails fast.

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

# Evidence the index never gave a usable answer: connection-level
# failures, timeouts, DNS, and 5xx responses. Any of these makes the
# failure retryable even when pip's final line says "No matching
# distribution found".
STRONG_NETWORK_MARKERS = (
    "503",
    "502",
    "504",
    "service unavailable",
    "bad gateway",
    "gateway timeout",
    "could not fetch url",
    "failed to establish a new connection",
    "newconnectionerror",
    "connection reset",
    "connection aborted",
    "connection refused",
    "remote disconnected",
    "max retries exceeded",
    "read timed out",
    "timed out",
    "timeout",
    "temporary failure in name resolution",
    "name or service not known",
    "name resolution",
    "network is unreachable",
    "proxyerror",
    "eof occurred",
    "ssl",
)

# pip's "the index offered nothing" wording. On its own it is
# ambiguous (bad requirement vs dead index); combined with
# "(from versions: none)" it means the index returned no candidates
# at all, which against a healthy index only happens for a package
# that does not exist — but a dead index produces it too, alongside
# fetch failures. The strong markers above decide; these only fail
# fast when no strong marker is present.
NO_CANDIDATES_MARKERS = (
    "no matching distribution",
    "could not find a version that satisfies",
)

NON_NETWORK_MARKERS = (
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
    """True when pip's output points at the network/index, not the requirement."""
    text = (output or "").lower()
    if any(marker in text for marker in STRONG_NETWORK_MARKERS):
        return True
    if any(marker in text for marker in NON_NETWORK_MARKERS):
        return False
    if any(marker in text for marker in NO_CANDIDATES_MARKERS):
        # "from versions: none" = the index offered no candidates.
        # With fetch evidence this is already caught above; without
        # any, pip got an answer and the requirement is the problem.
        return "from versions: none" in text and "warning" in text
    return False


def _stream_attempt(cmd: list[str]) -> tuple[int, str]:
    """Run pip once, streaming output live; return (exit code, output)."""
    proc = subprocess.Popen(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        bufsize=1,
    )
    chunks: list[str] = []
    assert proc.stdout is not None
    for line in proc.stdout:
        sys.stdout.write(line)
        sys.stdout.flush()
        chunks.append(line)
    return proc.wait(), "".join(chunks)


def install(args: list[str], run_attempt=None, sleep=time.sleep) -> int:
    run_attempt = run_attempt or _stream_attempt
    cmd = [sys.executable, "-m", "pip", "install", *PIP_FLAGS, *args]
    code = 1
    for attempt in range(1, ATTEMPTS + 1):
        code, out = run_attempt(cmd)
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
