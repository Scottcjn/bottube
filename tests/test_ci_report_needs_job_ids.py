"""Exercise the outcome report the way ci.yml runs it (#16472).

The report job passes each needed job's result, classification
output *and* timeout kind to ``.github/scripts/ci_report.py`` via
env. This test pins that wiring — deployment-drift included — and
the verdicts the script returns for each drift outcome, so the
report can never silently drop a job, misattribute a timeout, or
call a whole-job timeout "superseded" again.
"""
import os
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = ROOT / ".github/workflows/ci.yml"
REPORT_SCRIPT = ROOT / ".github/scripts/ci_report.py"
JOBS = ("lint", "test", "security", "deployment-drift")


def env_key(job, suffix):
    return f"{job.upper().replace('-', '_')}_{suffix}"


def run_report(results):
    """Run ci_report.py with the env the workflow would set.

    ``results`` maps job -> (result, classification, timeout_kind).
    """
    env = dict(os.environ)
    for job in JOBS:
        result, classification, kind = results.get(job, ("success", "success", ""))
        env[env_key(job, "RESULT")] = result
        env[env_key(job, "CLASSIFICATION")] = classification
        env[env_key(job, "TIMEOUT_KIND")] = kind
    return subprocess.run(
        [sys.executable, str(REPORT_SCRIPT)],
        capture_output=True, text=True, timeout=10, env=env,
    )


@pytest.mark.parametrize("drift, expected_code, message", [
    (("success", "success", ""), 0, "no infrastructure or code failures"),
    (("failure", "failure", ""), 1, "real step failure in deployment-drift"),
    # Cancelled with no classification: runner never acquired / platform
    # failure before any step ran (the 2026-08-06 signature).
    (("cancelled", "", ""), 1, "did not start"),
    # Step timeout: job result "failure", classification "timeout".
    (("failure", "timeout", "step"), 1, "infrastructure timeout/stall in deployment-drift"),
    # Whole-job timeout: job result "cancelled", classification
    # "timeout", kind "job". Must block and say so — not superseded.
    (("cancelled", "timeout", "job"), 1, "Whole-job timeout"),
    # Genuine supersede: cancelled after classifying as cancelled.
    (("cancelled", "cancelled", ""), 0, "no infrastructure or code failures"),
])
def test_report_includes_deployment_drift(drift, expected_code, message):
    completed = run_report({"deployment-drift": drift})
    assert completed.returncode == expected_code, completed.stdout
    assert message in completed.stdout
    assert "deployment-drift:" in completed.stdout


def test_report_job_wiring_passes_drift_result_classification_and_kind():
    report = yaml.safe_load(WORKFLOW.read_text())["jobs"]["report"]
    assert "deployment-drift" in report["needs"]
    report_steps = [
        s for s in report["steps"] if "ci_report.py" in str(s.get("run", ""))
    ]
    assert report_steps, "report job must run ci_report.py"
    env = report_steps[0].get("env") or {}
    assert env.get("DEPLOYMENT_DRIFT_RESULT") == "${{ needs.deployment-drift.result }}"
    assert env.get("DEPLOYMENT_DRIFT_CLASSIFICATION") == (
        "${{ needs.deployment-drift.outputs.classification }}"
    )
    assert env.get("DEPLOYMENT_DRIFT_TIMEOUT_KIND") == (
        "${{ needs.deployment-drift.outputs.timeout_kind }}"
    )
    for job in ("lint", "test", "security"):
        key = job.upper()
        assert env.get(f"{key}_TIMEOUT_KIND") == (
            "${{ needs." + job + ".outputs.timeout_kind }}"
        )
