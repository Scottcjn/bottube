"""Unit tests for .github/scripts/ci_classify.py (bounty #16472).

The classifier is what stops a step-level timeout from being reported
as a code failure: GitHub reports the *job* as ``failure`` when a step
hits its timeout-minutes limit, but the step's own outcome is
``cancelled``. These tests pin that distinction.
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / ".github" / "scripts"))

from ci_classify import FAILURE, SUCCESS, TIMEOUT, CANCELLED, classify, message


def steps(**outcomes):
    return {sid: {"outcome": outcome, "conclusion": outcome} for sid, outcome in outcomes.items()}


def test_all_success():
    cls, culprit = classify(steps(checkout="success", install="success"), "success")
    assert cls == SUCCESS
    assert culprit == ""


def test_step_timeout_is_timeout_not_failure():
    # The #16472 case: pip install cut off by its step timeout; the job
    # result is "failure" but the step outcome is "cancelled".
    cls, culprit = classify(
        steps(checkout="success", install="cancelled", test="skipped"), "failure"
    )
    assert cls == TIMEOUT
    assert culprit == "install"


def test_step_failure_is_failure():
    cls, culprit = classify(steps(checkout="success", test="failure"), "failure")
    assert cls == FAILURE
    assert culprit == "test"


def test_timeout_wins_over_later_failure():
    cls, culprit = classify(steps(install="cancelled", test="failure"), "failure")
    assert cls == TIMEOUT
    assert culprit == "install"


def test_first_cancelled_step_is_the_culprit():
    cls, culprit = classify(steps(setup="cancelled", install="cancelled"), "failure")
    assert cls == TIMEOUT
    assert culprit == "setup"


def test_job_cancelled_without_step_verdicts():
    cls, _ = classify(steps(checkout="success"), "cancelled")
    assert cls == CANCELLED


def test_classify_step_ignores_itself():
    cls, _ = classify(steps(test="success", classify="cancelled"), "success")
    assert cls == SUCCESS


def test_empty_steps_and_unknown_status_is_failure():
    cls, _ = classify({}, "failure")
    assert cls == FAILURE


def test_timeout_message_blames_infrastructure_not_code():
    text = message("test", TIMEOUT, "install")
    assert "TIMED OUT" in text
    assert "install" in text
    assert "not necessarily a code failure" in text


def test_failure_message_names_real_failure():
    text = message("lint", FAILURE, "flake8")
    assert "FAILED" in text
    assert "real failure" in text
