"""Unit tests for .github/scripts/pip_install.py (bounty #16472).

Retries are network-only: a degraded index self-heals, a broken
requirement fails on the first attempt (maintainer reviews, PR
#2403). The index-down case is pinned explicitly: when the index is
unreachable or 5xx, pip still ends with "No matching distribution
found" — the fetch evidence earlier in the output is what makes it
retryable. Output is streamed line by line so the log survives a
step timeout.
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / ".github" / "scripts"))

import pip_install


def make_attempt(results):
    """Fake run_attempt returning (code, output) per call."""
    calls = []

    def run_attempt(cmd):
        calls.append(cmd)
        return results[min(len(calls) - 1, len(results) - 1)]

    return run_attempt, calls


INDEX_503_OUTPUT = (
    "Looking in indexes: https://pypi.org/simple\n"
    "WARNING: Retrying (Retry(total=4, connect=None, read=None, redirect=None, status=None)) "
    "after connection broken by 'NewConnectionError(...): Failed to establish a new connection: "
    "[Errno 111] Connection refused': /simple/flake8/\n"
    "ERROR: Could not find a version that satisfies the requirement flake8 (from versions: none)\n"
    "ERROR: No matching distribution found for flake8\n"
)

NO_NETWORK_OUTPUT = (
    "WARNING: Retrying ... Temporary failure in name resolution\n"
    "ERROR: Could not find a version that satisfies the requirement flake8 (from versions: none)\n"
    "ERROR: No matching distribution found for flake8\n"
)

BAD_REQUIREMENT_OUTPUT = (
    "ERROR: Could not find a version that satisfies the requirement nope-pkg "
    "(from versions: 1.0, 1.1, 2.0)\n"
    "ERROR: No matching distribution found for nope-pkg\n"
)


def test_success_first_try():
    run_attempt, calls = make_attempt([(0, "ok")])
    assert pip_install.install(["flake8"], run_attempt=run_attempt, sleep=lambda s: None) == 0
    assert len(calls) == 1
    assert "--timeout" in calls[0] and "--retries" in calls[0]


def test_network_failure_retries_then_succeeds():
    run_attempt, calls = make_attempt([
        (1, "WARNING: Retrying ... Read timed out."),
        (0, "ok"),
    ])
    assert pip_install.install(["flake8"], run_attempt=run_attempt, sleep=lambda s: None) == 0
    assert len(calls) == 2


def test_index_down_503_retries_despite_no_matching_distribution():
    # The review case: index 503/connection-refused still ends with
    # "No matching distribution found". Fetch evidence wins.
    run_attempt, calls = make_attempt([
        (1, INDEX_503_OUTPUT),
        (0, "ok"),
    ])
    assert pip_install.install(["flake8"], run_attempt=run_attempt, sleep=lambda s: None) == 0
    assert len(calls) == 2


def test_no_network_dns_failure_retries():
    run_attempt, calls = make_attempt([
        (1, NO_NETWORK_OUTPUT),
        (0, "ok"),
    ])
    assert pip_install.install(["flake8"], run_attempt=run_attempt, sleep=lambda s: None) == 0
    assert len(calls) == 2


def test_broken_requirement_fails_fast():
    # Healthy index answered with real versions: the requirement is
    # the problem, retrying cannot help.
    run_attempt, calls = make_attempt([(1, BAD_REQUIREMENT_OUTPUT)])
    assert pip_install.install(["nope-pkg"], run_attempt=run_attempt, sleep=lambda s: None) == 1
    assert len(calls) == 1


def test_network_failure_exhausts_attempts():
    run_attempt, calls = make_attempt([(1, "503 Service Unavailable")])
    assert pip_install.install(["flake8"], run_attempt=run_attempt, sleep=lambda s: None) == 1
    assert len(calls) == pip_install.ATTEMPTS


def test_is_network_failure_classification():
    assert pip_install.is_network_failure("Connection reset by peer")
    assert pip_install.is_network_failure("HTTP 504 Gateway Timeout")
    assert pip_install.is_network_failure(INDEX_503_OUTPUT)
    assert pip_install.is_network_failure(NO_NETWORK_OUTPUT)
    assert not pip_install.is_network_failure(BAD_REQUIREMENT_OUTPUT)
    assert not pip_install.is_network_failure("ERROR: Invalid requirement: 'foo bar'")
    assert not pip_install.is_network_failure("Failed building wheel for pkg")
    assert not pip_install.is_network_failure("")


def test_stream_attempt_streams_output_live(capsys):
    # The default runner must emit pip's lines as they arrive (so the
    # log survives a step timeout), not buffer to process exit. Use a
    # tiny python program as the "pip" command.
    code, out = pip_install._stream_attempt(
        [sys.executable, "-c", "print('line-one', flush=True); print('line-two', flush=True)"]
    )
    assert code == 0
    assert "line-one" in out and "line-two" in out
    captured = capsys.readouterr()
    assert "line-one" in captured.out and "line-two" in captured.out
