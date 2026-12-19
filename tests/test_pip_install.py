"""Unit tests for .github/scripts/pip_install.py (bounty #16472)."""

import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / ".github" / "scripts"))

import pip_install


class FakeRunner:
    def __init__(self, codes):
        self.codes = list(codes)
        self.calls = []

    def __call__(self, cmd):
        self.calls.append(cmd)
        return subprocess.CompletedProcess(cmd, self.codes.pop(0))


def test_success_first_try_no_sleep():
    runner = FakeRunner([0])
    sleeps = []
    assert pip_install.install(["pytest"], runner=runner, sleep=sleeps.append) == 0
    assert len(runner.calls) == 1
    assert sleeps == []


def test_retries_then_succeeds():
    runner = FakeRunner([1, 1, 0])
    sleeps = []
    assert pip_install.install(["-r", "requirements-ci.txt"], runner=runner, sleep=sleeps.append) == 0
    assert len(runner.calls) == 3
    assert sleeps == [5, 15]


def test_gives_up_after_three_attempts_with_pip_code():
    runner = FakeRunner([2, 2, 2])
    assert pip_install.install(["nope"], runner=runner, sleep=lambda _: None) == 2
    assert len(runner.calls) == 3


def test_command_carries_timeout_and_retries_flags():
    runner = FakeRunner([0])
    pip_install.install(["flake8"], runner=runner, sleep=lambda _: None)
    cmd = runner.calls[0]
    assert cmd[1:4] == ["-m", "pip", "install"]
    assert "--timeout" in cmd and "30" in cmd
    assert "--retries" in cmd and "5" in cmd
    assert cmd[-1] == "flake8"


def test_main_requires_args():
    assert pip_install.main([]) == 2
