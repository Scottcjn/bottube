"""Unit tests for .github/scripts/ci_classify.py (bounty #16472).

GitHub runner semantics pinned here (maintainer reviews, PR #2403):
a step that hits its timeout-minutes limit ends as outcome/conclusion
``failure`` (TaskResult.Failed); ``cancelled`` means the job was
cancelled. A failed step is therefore only a timeout with evidence
tied to that step — a timeout annotation naming it, or a measured
duration that reached the step's declared limit. A whole-job timeout
also reports ``cancelled`` and is only separated from a supersede by
job-level evidence: a job timeout annotation, or elapsed time that
reached the job's declared limit.
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / ".github" / "scripts"))

from ci_classify import (
    FAILURE,
    KIND_JOB,
    KIND_STEP,
    SUCCESS,
    TIMEOUT,
    CANCELLED,
    annotation_says_job_timeout,
    annotation_timeout_for_step,
    classify,
    message,
    parse_job_timeout,
    parse_workflow_steps,
)


def steps(**outcomes):
    return {sid: {"outcome": outcome, "conclusion": outcome} for sid, outcome in outcomes.items()}


def test_all_success():
    cls, culprit, kind = classify(steps(checkout="success", install="success"), "success")
    assert cls == SUCCESS
    assert culprit == ""
    assert kind == ""


def test_step_failure_without_evidence_is_failure():
    # A step that exits non-zero quickly: no annotation, duration far
    # below its limit. Must stay a real failure.
    cls, culprit, kind = classify(
        steps(checkout="success", install="failure"),
        "failure",
        timing={"install": {"duration_seconds": 42}},
        timeouts={"install": 8},
    )
    assert cls == FAILURE
    assert culprit == "install"
    assert kind == ""


def test_step_timeout_by_duration_is_timeout():
    # Step timeouts report as failure; the duration reaching the
    # declared limit is the evidence that separates them.
    cls, culprit, kind = classify(
        steps(checkout="success", install="failure", test="skipped"),
        "failure",
        timing={"install": {"duration_seconds": 8 * 60 - 2}},
        timeouts={"install": 8},
    )
    assert cls == TIMEOUT
    assert culprit == "install"
    assert kind == KIND_STEP


def test_step_timeout_by_annotation_naming_the_step():
    ann = [{
        "title": "Install dependencies",
        "message": "The action 'Install dependencies' has timed out after 8 minutes.",
    }]
    cls, culprit, kind = classify(
        steps(checkout="success", install="failure"),
        "failure",
        annotations=ann,
        step_names={"install": "Install dependencies"},
    )
    assert cls == TIMEOUT
    assert culprit == "install"
    assert kind == KIND_STEP


def test_timeout_annotation_about_another_step_is_not_evidence():
    # A timeout annotation naming a different step must not turn this
    # step's real failure into a timeout (review item 5).
    ann = [{
        "title": "Run tests",
        "message": "The action 'Run tests' has timed out after 18 minutes.",
    }]
    cls, culprit, kind = classify(
        steps(checkout="success", install="failure"),
        "failure",
        annotations=ann,
        step_names={"install": "Install dependencies"},
        timing={"install": {"duration_seconds": 30}},
        timeouts={"install": 8},
    )
    assert cls == FAILURE
    assert culprit == "install"
    assert kind == ""


def test_job_timeout_annotation_is_not_step_evidence():
    ann = [{
        "title": "",
        "message": "The job running on runner X has exceeded the maximum execution time of 10 minutes.",
    }]
    assert annotation_says_job_timeout(ann)
    assert not annotation_timeout_for_step(ann, "Install dependencies")


def test_cancelled_step_is_cancelled_not_timeout():
    # Job cancellation (manual/concurrency) with no timeout evidence.
    cls, culprit, kind = classify(
        steps(checkout="success", install="cancelled"),
        "cancelled",
        job_elapsed_seconds=120,
        job_timeout_minutes=10,
    )
    assert cls == CANCELLED
    assert culprit == "install"
    assert kind == ""


def test_whole_job_timeout_by_elapsed_time_is_timeout():
    # Job cut off at its 10-minute limit: the running step reports
    # cancelled and job.status is cancelled — same shape as a
    # supersede, separated only by elapsed time at the limit.
    cls, culprit, kind = classify(
        steps(checkout="success", install="cancelled"),
        "cancelled",
        job_elapsed_seconds=10 * 60 + 3,
        job_timeout_minutes=10,
    )
    assert cls == TIMEOUT
    assert culprit == "install"
    assert kind == KIND_JOB


def test_whole_job_timeout_by_annotation_is_timeout():
    ann = [{
        "title": "",
        "message": "The job running on runner X has exceeded the maximum execution time of 10 minutes.",
    }]
    cls, culprit, kind = classify(
        steps(checkout="success", install="cancelled"),
        "cancelled",
        annotations=ann,
    )
    assert cls == TIMEOUT
    assert culprit == "install"
    assert kind == KIND_JOB


def test_supersede_before_limit_stays_cancelled():
    # Cancelled 2 minutes into a 10-minute job: a newer run replaced
    # this one. Must not be upgraded to a timeout.
    cls, culprit, kind = classify(
        steps(checkout="success", install="cancelled"),
        "cancelled",
        job_elapsed_seconds=2 * 60,
        job_timeout_minutes=10,
    )
    assert cls == CANCELLED
    assert kind == ""


def test_cancelled_job_without_step_evidence():
    cls, culprit, kind = classify(steps(checkout="success"), "cancelled")
    assert cls == CANCELLED
    assert culprit == ""


def test_advisory_continue_on_error_is_not_failure():
    # pylint/bandit-report run continue-on-error: outcome=failure,
    # conclusion=success. The job is green; the classifier must agree.
    advisory = {
        "checkout": {"outcome": "success", "conclusion": "success"},
        "pylint": {"outcome": "failure", "conclusion": "success"},
    }
    cls, culprit, kind = classify(advisory, "success")
    assert cls == SUCCESS
    assert culprit == ""


def test_failure_wins_over_cancelled_later_step():
    cls, culprit, kind = classify(
        steps(test="failure", coverage="cancelled"),
        "failure",
        timing={"test": {"duration_seconds": 300}},
        timeouts={"test": 18},
    )
    assert cls == FAILURE
    assert culprit == "test"


def test_timeout_message_blames_infrastructure_not_code():
    text = message("test", TIMEOUT, "install", KIND_STEP)
    assert "TIMED OUT" in text
    assert "install" in text


def test_job_timeout_message_says_not_superseded():
    text = message("test", TIMEOUT, "install", KIND_JOB)
    assert "job limit" in text
    assert "not superseded" in text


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


def test_parse_job_timeout_reads_job_level_limit():
    assert parse_job_timeout(WORKFLOW_SNIPPET, "lint") == 10
    assert parse_job_timeout(WORKFLOW_SNIPPET, "test") == 20
    assert parse_job_timeout(WORKFLOW_SNIPPET, "missing") is None


def test_annotations_failure_keeps_timing_evidence(tmp_path, monkeypatch):
    # Review item 5: if the annotations call fails, the timing
    # evidence gathered from the jobs call must survive.
    import ci_classify
    from datetime import datetime, timezone

    workflow = tmp_path / "ci.yml"
    workflow.write_text(WORKFLOW_SNIPPET, encoding="utf-8")

    def fake_api_get(url, token):
        if "/annotations" in url:
            raise RuntimeError("annotations endpoint down")
        return {
            "jobs": [{
                "id": 42,
                "name": "lint",
                "started_at": "2026-12-20T00:00:00Z",
                "steps": [{
                    "name": "Install dependencies",
                    "started_at": "2026-12-20T00:01:00Z",
                    "completed_at": "2026-12-20T00:09:00Z",
                }],
            }]
        }

    monkeypatch.setattr(ci_classify, "_api_get", fake_api_get)
    env = {
        "GH_TOKEN": "x",
        "GITHUB_REPOSITORY": "o/r",
        "GITHUB_RUN_ID": "1",
        "JOB_NAME": "lint",
        "WORKFLOW_PATH": str(workflow),
    }
    now = datetime(2026, 12, 20, 0, 9, 30, tzinfo=timezone.utc)
    timing, annotations, timeouts, names, elapsed, limit = ci_classify.fetch_evidence(env, now=now)
    assert annotations == []
    assert timing["install"]["duration_seconds"] == 480
    assert names["install"] == "Install dependencies"
    assert limit == 10
    assert elapsed == 570
    cls, culprit, kind = classify(
        steps(install="failure"), "failure",
        timing=timing, annotations=annotations, timeouts=timeouts, step_names=names,
    )
    assert (cls, culprit, kind) == (TIMEOUT, "install", KIND_STEP)
