"""Unit tests for .github/scripts/ci_report.py (bounty #16472).

The report must sort each job into success / never-started / timeout /
failure / superseded so a contributor can tell infrastructure stalls
from real failures at a glance.
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / ".github" / "scripts"))

from ci_report import (
    FAILURE,
    NEVER_STARTED,
    SUCCESS,
    SUPERSEDED,
    TIMEOUT,
    classify_job,
    verdict,
)


def test_success():
    assert classify_job("success", "success") == SUCCESS


def test_step_timeout_reported_as_job_failure():
    # Job result "failure" + classification "timeout" = step timeout.
    assert classify_job("failure", "timeout") == TIMEOUT


def test_real_failure():
    assert classify_job("failure", "failure") == FAILURE


def test_never_started_runner_acquisition():
    # Cancelled with no classification output: the job never ran a step
    # (2026-08-06 hosted-runner acquisition signature).
    assert classify_job("cancelled", "") == NEVER_STARTED


def test_superseded_by_newer_run():
    assert classify_job("cancelled", "cancelled") == SUPERSEDED
    assert classify_job("cancelled", "success") == SUPERSEDED


def test_missing_classification_with_failure_is_failure():
    assert classify_job("failure", "") == FAILURE


def test_verdict_all_success_exits_zero():
    code, lines = verdict({job: SUCCESS for job in ("lint", "test", "security", "deployment-drift")})
    assert code == 0
    assert len(lines) == 4


def test_verdict_timeout_blocks_with_infra_wording():
    classes = {"lint": SUCCESS, "test": TIMEOUT, "security": SUCCESS, "deployment-drift": SUCCESS}
    code, lines = verdict(classes)
    assert code == 1
    assert any("test: timeout" in line for line in lines)


def test_verdict_superseded_alone_does_not_block():
    classes = {job: SUPERSEDED for job in ("lint", "test", "security", "deployment-drift")}
    code, _ = verdict(classes)
    assert code == 0


def test_verdict_never_started_blocks():
    classes = {"lint": NEVER_STARTED, "test": SUCCESS, "security": SUCCESS, "deployment-drift": SUCCESS}
    code, lines = verdict(classes)
    assert code == 1
    assert any("did not start" in line for line in lines)
