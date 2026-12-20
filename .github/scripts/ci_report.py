#!/usr/bin/env python3
"""Aggregate per-job CI classifications into one contributor-facing verdict.

Companion to ci_classify.py (rustchain-bounties#16472). The previous
report job grepped ``needs.*.result`` for ``cancelled`` and called
everything else a real failure. That misattributes three cases:

- a step-level timeout reports the job as ``failure``, so a hang was
  announced as "a real failure" in the contributor's code;
- a whole-job timeout reports the job as ``cancelled``, so a job cut
  off at its limit was announced as "superseded by a newer run" and
  the report passed — ci_classify now separates the two with
  evidence (job-level timeout annotation or elapsed time at the job
  limit) and reports it as classification ``timeout`` with
  ``timeout_kind=job``;
- a job that never acquired a runner (the 2026-08-06 15m01s signature)
  reports ``cancelled`` with no classification output at all, which is
  platform infrastructure, indistinguishable in the old report from a
  run superseded by a newer push.

This script consumes each job's result, its classification output and
its timeout kind, and sorts every job into exactly one class:

- ``success``        job completed green
- ``never-started``  cancelled with no classification: runner
                     acquisition / platform failure before any step ran
                     (check the job log for the boot marker — absent
                     means the runner never booted)
- ``timeout``        a step was cut off by its timeout-minutes limit
                     (kind ``step``), or the whole job was cut off at
                     its job limit (kind ``job``)
- ``failure``        a step exited non-zero: real failure
- ``superseded``     cancelled after classifying as cancelled: a newer
                     run replaced this one (concurrency) or it was
                     cancelled manually, not a verdict on the code

Exit code: 1 if any job is never-started, timeout, or failure; 0 if
everything succeeded or was merely superseded.

Environment: for each job name in JOBS, ``<JOB>_RESULT``,
``<JOB>_CLASSIFICATION`` and ``<JOB>_TIMEOUT_KIND`` (upper-cased,
dashes -> underscores; kind may be empty for older runs).
"""

from __future__ import annotations

import os
import sys

JOBS = ("lint", "test", "security", "deployment-drift")

NEVER_STARTED = "never-started"
TIMEOUT = "timeout"
FAILURE = "failure"
SUPERSEDED = "superseded"
SUCCESS = "success"

EXPLANATIONS = {
    NEVER_STARTED: (
        "did not start (runner acquisition or platform failure before "
        "any step ran — infrastructure, not your code; re-run the workflow)"
    ),
    TIMEOUT: (
        "timed out at a step limit (infrastructure stall: runner, "
        "network, or package index — re-run to confirm before debugging code)"
    ),
    FAILURE: "failed on a step (real failure — see that job's log)",
    SUPERSEDED: "cancelled mid-run (superseded by a newer run; no verdict)",
    SUCCESS: "passed",
}

JOB_TIMEOUT_EXPLANATION = (
    "timed out at the job limit (the whole job was cut off at its "
    "timeout-minutes — infrastructure stall, not superseded by a "
    "newer run; re-run to confirm before debugging code)"
)


def env_key(job: str, suffix: str) -> str:
    return f"{job.upper().replace('-', '_')}_{suffix}"


def classify_job(result: str, classification: str, timeout_kind: str = "") -> str:
    result = (result or "").strip().lower()
    classification = (classification or "").strip().lower()
    if result == "success":
        return SUCCESS
    # A timeout classification is evidence-based (ci_classify): a
    # step timeout reports job result "failure", a whole-job timeout
    # reports "cancelled". Both are timeouts here — never let the
    # cancelled result of a job timeout fall through to superseded.
    if classification == "timeout":
        return TIMEOUT
    if classification == "failure":
        return FAILURE
    if result == "cancelled":
        # Classification "cancelled" means ci_classify ran and found
        # no timeout evidence: a genuine supersede/manual cancel.
        # No classification at all means the job never ran a step.
        return SUPERSEDED if classification else NEVER_STARTED
    if classification == "cancelled":
        return SUPERSEDED
    return FAILURE


def explanation(cls: str, timeout_kind: str = "") -> str:
    if cls == TIMEOUT and (timeout_kind or "").strip().lower() == "job":
        return JOB_TIMEOUT_EXPLANATION
    return EXPLANATIONS[cls]


def verdict(classes: dict[str, str],
            kinds: dict[str, str] | None = None) -> tuple[int, list[str]]:
    kinds = kinds or {}
    lines = []
    blocking = False
    for job in JOBS:
        cls = classes[job]
        lines.append(f"{job}: {cls} — {explanation(cls, kinds.get(job, ''))}")
        if cls in (NEVER_STARTED, TIMEOUT, FAILURE):
            blocking = True
    return (1 if blocking else 0), lines


def main() -> int:
    classes = {}
    kinds = {}
    for job in JOBS:
        kind = os.environ.get(env_key(job, "TIMEOUT_KIND"), "")
        kinds[job] = kind
        classes[job] = classify_job(
            os.environ.get(env_key(job, "RESULT"), ""),
            os.environ.get(env_key(job, "CLASSIFICATION"), ""),
            kind,
        )
    code, lines = verdict(classes, kinds)
    for line in lines:
        print(line)
    if code == 0:
        print("::notice::CI outcome: no infrastructure or code failures to report.")
    else:
        infra = [j for j, c in classes.items() if c in (NEVER_STARTED, TIMEOUT)]
        real = [j for j, c in classes.items() if c == FAILURE]
        job_timeouts = [
            j for j in infra
            if classes[j] == TIMEOUT and kinds.get(j, "").strip().lower() == "job"
        ]
        if infra and not real:
            print(
                "::error::CI outcome: infrastructure timeout/stall in "
                + ", ".join(infra)
                + ". This is not necessarily a code failure — re-run the workflow."
            )
        elif real and not infra:
            print(
                "::error::CI outcome: real step failure in "
                + ", ".join(real)
                + ". See the failing job's log."
            )
        else:
            print(
                "::error::CI outcome: infrastructure stall in "
                + ", ".join(infra)
                + " and real step failure in "
                + ", ".join(real)
                + ". Fix the real failure first; re-run for the stall."
            )
        if job_timeouts:
            print(
                "::error::Whole-job timeout (job cut off at its limit, "
                "not superseded) in: " + ", ".join(job_timeouts) + "."
            )
    summary_path = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary_path:
        with open(summary_path, "a", encoding="utf-8") as summary:
            summary.write("## CI outcome report\n\n")
            for line in lines:
                summary.write(f"- {line}\n")
    return code


if __name__ == "__main__":
    sys.exit(main())
