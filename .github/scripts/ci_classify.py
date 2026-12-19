#!/usr/bin/env python3
"""Classify a finished CI job's outcome: success, step timeout, or failure.

Why this exists (rustchain-bounties#16472): on 2026-08-06 BoTTube PRs
#1639/#1640 showed four red checks at exactly 15m01s. The runner logs
proved a GitHub Actions platform degradation (action-download 503s and
hosted-runner acquisition timeouts) — no workflow step ever ran, yet
contributors were told their work failed.

The timeout hardening that followed bounded every job and step, but the
attribution is still wrong in one case: when a *step* hits its
``timeout-minutes`` limit, GitHub reports the *job* result as
``failure``, not ``cancelled``. A report that only greps job results
for ``cancelled`` therefore calls a step timeout "a real failure" and
blames the contributor's code for an infrastructure stall.

This script runs as the last step of a job (``if: always()``) and
inspects the ``steps`` context outcomes, which do distinguish the two:

- a step with outcome ``cancelled`` was cut off by its step timeout
  (or by job cancellation) -> classification ``timeout``
- a step with outcome ``failure`` exited non-zero -> ``failure``
- otherwise, if the job itself succeeded -> ``success``

It writes ``classification`` and ``culprit`` job outputs, a step-summary
section, and a one-line annotation a contributor can act on. It always
exits 0: classification must never change the job's own conclusion.

Environment:
    STEPS_JSON   JSON of the ``steps`` context (``toJSON(steps)``)
    JOB_STATUS   ``job.status`` at classification time
    JOB_NAME     display name for messages (defaults to ``github.job``)
"""

from __future__ import annotations

import json
import os
import sys

TIMEOUT = "timeout"
FAILURE = "failure"
SUCCESS = "success"
CANCELLED = "cancelled"


def classify(steps: dict, job_status: str) -> tuple[str, str]:
    """Return (classification, culprit_step_id) from step outcomes.

    ``steps`` maps step id -> {"outcome": ..., "conclusion": ...} as in
    the GitHub ``steps`` context. Only steps with an ``id`` appear
    there, so workflows give every substantive step an id.
    """
    first_cancelled = ""
    first_failed = ""
    for step_id, info in steps.items():
        if step_id == "classify":
            continue
        outcome = str((info or {}).get("outcome", "")).lower()
        if outcome == "cancelled" and not first_cancelled:
            first_cancelled = step_id
        elif outcome == "failure" and not first_failed:
            first_failed = step_id
    if first_cancelled:
        return TIMEOUT, first_cancelled
    if first_failed:
        return FAILURE, first_failed
    if job_status == "cancelled":
        return CANCELLED, ""
    if job_status == "success":
        return SUCCESS, ""
    return FAILURE, ""


def message(job_name: str, classification: str, culprit: str) -> str:
    if classification == SUCCESS:
        return f"{job_name}: all steps completed successfully."
    if classification == TIMEOUT:
        where = f" at step '{culprit}'" if culprit else ""
        return (
            f"{job_name}: TIMED OUT{where}. A step was cut off by its "
            "timeout-minutes limit — this is an infrastructure stall "
            "(runner, network, or package index), not necessarily a "
            "code failure. Re-run the workflow to confirm."
        )
    if classification == CANCELLED:
        return (
            f"{job_name}: CANCELLED before completion (superseded by a "
            "newer run or cancelled manually). No step verdict was reached."
        )
    where = f" at step '{culprit}'" if culprit else ""
    return (
        f"{job_name}: FAILED{where}. A step exited non-zero — this is a "
        "real failure; see that step's log above."
    )


def main() -> int:
    job_name = os.environ.get("JOB_NAME", "job")
    job_status = os.environ.get("JOB_STATUS", "").strip().lower()
    try:
        steps = json.loads(os.environ.get("STEPS_JSON") or "{}")
        if not isinstance(steps, dict):
            steps = {}
    except json.JSONDecodeError:
        steps = {}

    classification, culprit = classify(steps, job_status)
    text = message(job_name, classification, culprit)

    output_path = os.environ.get("GITHUB_OUTPUT")
    if output_path:
        with open(output_path, "a", encoding="utf-8") as out:
            out.write(f"classification={classification}\n")
            out.write(f"culprit={culprit}\n")

    if classification == SUCCESS:
        print(f"::notice::{text}")
    elif classification == CANCELLED:
        print(f"::warning::{text}")
    else:
        print(f"::error::{text}")

    summary_path = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary_path:
        with open(summary_path, "a", encoding="utf-8") as summary:
            summary.write(f"### {job_name} outcome: {classification}\n\n{text}\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
