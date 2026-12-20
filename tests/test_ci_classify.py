"""Unit tests for .github/scripts/ci_classify.py (bounty #16472).

GitHub runner semantics pinned here (maintainer review, PR #2403):
a step that hits its timeout-minutes limit ends as outcome/conclusion
``failure`` (TaskResult.Failed); ``cancelled`` means the job was
cancelled. A failed step is therefore only a timeout with evidence —
a timeout annotation, or a measured duration that reached the step's
declared limit. Without evidence it stays a real failure.
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / ".github" / "scripts"))

from ci_classify import (
    FAILURE,
    SUCCESS,
    TIMEOUT,
    CANCELLED,
    classify,
    message,
    parse_workflow_steps,
)


def steps(**outcomes):
    return {sid: {"outcome": outcome, "conclusion": outcome} for sid, outcome in outcomes.items()}


def test_all_success():
    cls, culprit = classify(steps(checkout="success", install="success"), "success")
    assert cls == SUCCESS
    assert culprit == ""


def test_step_failure_without_evidence_is_failure():
    # A step that exits non-zero quickly: no annotation, duration far
    # below its limit. Must stay a real failure.
    cls, culprit = classify(
        steps(checkout="success", install="failure"),
        "failure",
        timing={"install": {"duration_seconds": 42}},
        timeouts={"install": 8},
    )
    assert cls == FAILURE
    assert culprit == "install"


def test_step_timeout_by_duration_is_timeout():
    # Step timeouts report as failure; the duration reaching the
    # declared limit is the evidence that separates them.
    cls, culprit = classify(
        steps(checkout="success", install="failure", test="skipped"),
        "failure",
        timing={"install": {"duration_seconds": 8 * 60 - 2}},
        timeouts={"install": 8},
    )
    assert cls == TIMEOUT
    assert culprit == "install"


def test_step_timeout_by_annotation_is_timeout():
    ann = [{"title": "", "message": "The action 'Install dependencies' has timed out after 8 minutes."}]
    cls, culprit = classify(
        steps(checkout="success", install="failure"),
        "failure",
        annotations=ann,
    )
    assert cls == TIMEOUT
    assert culprit == "install"


def test_cancelled_step_is_cancelled_not_timeout():
    # Job cancellation (manual/concurrency): steps report cancelled.
    cls, culprit = classify(
        steps(checkout="success", install="cancelled"),
        "cancelled",
    )
    assert cls == CANCELLED
    assert culprit == "install"


def test_cancelled_job_without_step_evidence():
    cls, culprit = classify(steps(checkout="success"), "cancelled")
    assert cls == CANCELLED
    assert culprit == ""


def test_advisory_continue_on_error_is_not_failure():
    # pylint/bandit-report run continue-on-error: outcome=failure,
    # conclusion=success. The job is green; the classifier must agree.
    advisory = {
        "checkout": {"outcome": "success", "conclusion": "success"},
        "pylint": {"outcome": "failure", "conclusion": "success"},
    }
    cls, culprit = classify(advisory, "success")
    assert cls == SUCCESS
    assert culprit == ""


def test_failure_wins_over_cancelled_later_step():
    cls, culprit = classify(
        steps(test="failure", coverage="cancelled"),
        "failure",
        timing={"test": {"duration_seconds": 300}},
        timeouts={"test": 18},
    )
    assert cls == FAILURE
    assert culprit == "test"


def test_timeout_message_blames_infrastructure_not_code():
    text = message("test", TIMEOUT, "install")
    assert "TIMED OUT" in text
    assert "install" in text


def test_failure_message_names_real_failure():
    text = message("test", FAILURE, "run-tests")
    assert "FAILED" in text
    assert "run-tests" in text


WORKFLOW_SNIPPET = """
jobs:
  lint:
    runs-on: ubuntu-latest
    timeout-minutes: 10
    steps:
    - name: Runner boot marker
      run: echo hi
      timeout-minutes: 1

    - uses: actions/checkout@v7
      id: checkout
      timeout-minutes: 3

    - name: Install dependencies
      id: install
      run: pip install flake8
      timeout-minutes: 8

  test:
    runs-on: ubuntu-latest
    timeout-minutes: 20
    steps:
    - name: Run tests
      id: run-tests
      run: pytest
      timeout-minutes: 18
"""


def test_parse_workflow_steps_reads_ids_and_timeouts():
    parsed = parse_workflow_steps(WORKFLOW_SNIPPET, "lint")
    assert parsed["checkout"]["timeout_minutes"] == 3
    assert parsed["install"]["timeout_minutes"] == 8
    assert parsed["install"]["name"] == "Install dependencies"
    # Job-level timeout must not leak into a step.
    assert "run-tests" not in parsed
    test_parsed = parse_workflow_steps(WORKFLOW_SNIPPET, "test")
    assert test_parsed["run-tests"]["timeout_minutes"] == 18
