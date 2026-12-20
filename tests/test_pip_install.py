"""Unit tests for .github/scripts/pip_install.py (bounty #16472).

Retries are network-only: a degraded index self-heals, a broken
requirement fails on the first attempt (maintainer review, PR #2403).
"""

import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / ".github" / "scripts"))

import pip_install


class FakeResult:
    def __init__(self, returncode, stdout="", stderr=""):
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = stderr


def make_runner(results):
    calls = []

    def runner(cmd, capture_output=False, text=False):
        calls.append(cmd)
        return results[min(len(calls) - 1, len(results) - 1)]

    return runner, calls


def test_success_first_try():
    runner, calls = make_runner([FakeResult(0, "ok")])
    assert pip_install.install(["flake8"], runner=runner, sleep=lambda s: None) == 0
    assert len(calls) == 1
    assert "--timeout" in calls[0] and "--retries" in calls[0]


def test_network_failure_retries_then_succeeds():
    runner, calls = make_runner([
        FakeResult(1, stderr="WARNING: Retrying ... Read timed out."),
        FakeResult(0, "ok"),
    ])
    assert pip_install.install(["flake8"], runner=runner, sleep=lambda s: None) == 0
    assert len(calls) == 2


def test_broken_requirement_fails_fast():
    runner, calls = make_runner([
        FakeResult(1, stderr="ERROR: No matching distribution found for nope-pkg"),
    ])
    assert pip_install.install(["nope-pkg"], runner=runner, sleep=lambda s: None) == 1
    assert len(calls) == 1


def test_network_failure_exhausts_attempts():
    runner, calls = make_runner([
        FakeResult(1, stderr="503 Service Unavailable"),
    ])
    assert pip_install.install(["flake8"], runner=runner, sleep=lambda s: None) == 1
    assert len(calls) == pip_install.ATTEMPTS


def test_is_network_failure_classification():
    assert pip_install.is_network_failure("Connection reset by peer")
    assert pip_install.is_network_failure("HTTP 504 Gateway Timeout")
    assert not pip_install.is_network_failure("ERROR: Invalid requirement: 'foo bar'")
    assert not pip_install.is_network_failure("Failed building wheel for pkg")
    assert not pip_install.is_network_failure("")
