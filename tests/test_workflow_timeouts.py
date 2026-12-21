"""Workflow-shape guard for bounty #16472.

The 2026-08-06 incident turned into contributor blame because nothing
bounded or attributed CI hangs. The timeout hardening fixed the bounds
once; this test keeps them fixed: every job and every step in every
workflow must declare ``timeout-minutes``, every job must start with
the runner boot marker (so a log with no marker means the runner never
booted — platform side), the boot marker must not cry wolf with an
unreliable API probe, and the CI jobs must keep their outcome
classification wiring (classification *and* timeout kind). A job
added later without these fails the suite instead of failing a
contributor.
"""

from pathlib import Path

import yaml

WORKFLOWS = Path(__file__).resolve().parent.parent / ".github" / "workflows"
BOOT_MARKER = "Runner boot marker"


def load_workflows():
    loaded = {}
    for path in sorted(WORKFLOWS.glob("*.yml")):
        loaded[path.name] = yaml.safe_load(path.read_text(encoding="utf-8"))
    return loaded


def jobs_of(workflow):
    return workflow.get("jobs") or {}


def test_every_job_has_timeout():
    for name, workflow in load_workflows().items():
        for job_id, job in jobs_of(workflow).items():
            timeout = job.get("timeout-minutes")
            assert isinstance(timeout, int) and timeout > 0, (
                f"{name}: job '{job_id}' has no positive timeout-minutes"
            )


def test_every_step_has_timeout():
    for name, workflow in load_workflows().items():
        for job_id, job in jobs_of(workflow).items():
            for step in job.get("steps") or []:
                timeout = step.get("timeout-minutes")
                label = step.get("name") or step.get("uses") or "<unnamed>"
                assert isinstance(timeout, int) and timeout > 0, (
                    f"{name}: job '{job_id}' step '{label}' has no positive timeout-minutes"
                )


def test_every_job_starts_with_boot_marker():
    for name, workflow in load_workflows().items():
        if name == "rtc-reward.yml":
            continue  # payout workflow: timeouts only (maintainer review)
        for job_id, job in jobs_of(workflow).items():
            steps = job.get("steps") or []
            assert steps, f"{name}: job '{job_id}' has no steps"
            assert steps[0].get("name") == BOOT_MARKER, (
                f"{name}: job '{job_id}' first step is not the runner boot marker"
            )


def test_boot_marker_does_not_cry_wolf():
    # The marker's job is presence/absence in the log. The old
    # api.github.com/zen probe warned "infrastructure degraded" on
    # green runs (maintainer review, PR #2403) — a warning that fires
    # on healthy runs trains everyone to ignore it. No probe, no
    # degraded warning: absence of the marker is the signal.
    for name, workflow in load_workflows().items():
        for job_id, job in jobs_of(workflow).items():
            for step in job.get("steps") or []:
                if step.get("name") != BOOT_MARKER:
                    continue
                run = str(step.get("run", ""))
                assert "runner-booted" in run, (
                    f"{name}: job '{job_id}' boot marker lost its marker line"
                )
                assert "infrastructure degraded" not in run, (
                    f"{name}: job '{job_id}' boot marker still warns "
                    "'infrastructure degraded' from an unreliable probe"
                )
                assert "api.github.com/zen" not in run, (
                    f"{name}: job '{job_id}' boot marker still probes "
                    "api.github.com/zen"
                )


def test_ci_jobs_classify_outcomes():
    workflow = load_workflows()["ci.yml"]
    for job_id in ("lint", "test", "security", "deployment-drift"):
        job = jobs_of(workflow)[job_id]
        outputs = job.get("outputs") or {}
        assert "classification" in outputs, f"ci.yml: job '{job_id}' lost its classification output"
        assert "timeout_kind" in outputs, (
            f"ci.yml: job '{job_id}' lost its timeout_kind output "
            "(whole-job timeouts would read as superseded again)"
        )
        classify_steps = [
            s for s in job.get("steps") or [] if s.get("id") == "classify"
        ]
        assert classify_steps, f"ci.yml: job '{job_id}' lost its classify step"
        assert classify_steps[0].get("if") == "always()"


def test_ci_report_consumes_classifications():
    workflow = load_workflows()["ci.yml"]
    report = jobs_of(workflow)["report"]
    run_text = "\n".join(str(s.get("run", "")) for s in report.get("steps") or [])
    assert "ci_report.py" in run_text


def test_rtc_reward_is_bounded_timeouts_only():
    # Maintainer review (PR #2403): rtc-reward gets time limits and
    # nothing else in this PR — payout gating changes belong in
    # their own PR. No boot marker, no preflight, no concurrency.
    # The reward action gives up on its own after ~5 minutes and
    # comments "pending"; the step limit must outlast that (8 min)
    # inside a 10-minute job, or the timeout kills the action
    # before it can report (second maintainer review).
    workflow = load_workflows()["rtc-reward.yml"]
    assert "concurrency" not in workflow
    job = jobs_of(workflow)["reward"]
    assert job.get("timeout-minutes") == 10, "rtc-reward job timeout must be 10"
    steps = job.get("steps") or []
    assert len(steps) == 1, "rtc-reward must keep its single award step"
    assert steps[0].get("name") == "Award RTC to contributor"
    assert steps[0].get("timeout-minutes") == 8, "rtc-reward step timeout must be 8"
