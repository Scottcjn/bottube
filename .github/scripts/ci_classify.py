#!/usr/bin/env python3
"""Classify a finished CI job's outcome: success, timeout, cancellation, or failure.

Why this exists (rustchain-bounties#16472): on 2026-08-06 BoTTube PRs
#1639/#1640 showed four red checks at exactly 15m01s. The runner logs
proved a GitHub Actions platform degradation (action-download 503s and
hosted-runner acquisition timeouts) — no workflow step ever ran, yet
contributors were told their work failed.

Attribution rules (GitHub runner semantics, StepsRunner.cs; refined
across maintainer reviews on PR #2403):

- A step that hits its ``timeout-minutes`` limit ends with outcome AND
  conclusion ``failure`` (TaskResult.Failed). The steps context alone
  therefore cannot distinguish a step timeout from a real failure.
- A step timeout is only claimed with evidence tied to *that* step:
  a check-run annotation naming the step, or the step's measured
  duration reaching its declared ``timeout-minutes`` limit. A timeout
  annotation about some other step proves nothing about this one.
- ``cancelled`` means the job was cancelled — but a whole-job timeout
  also reports ``cancelled`` (the job is cut off at its limit), which
  must not be read as "superseded by a newer run". A job timeout is
  claimed with evidence too: a job-level timeout annotation, or the
  job's elapsed time reaching its declared job ``timeout-minutes``.
  A cancellation with neither is a genuine supersede/manual cancel.
- Timing and annotations come from the Actions API for this run.
  Each lookup degrades independently: if the annotations call fails,
  timing evidence still counts, and vice versa. Without evidence a
  failed step stays ``failure`` and a cancelled job stays
  ``cancelled`` (fail-closed: never blame infrastructure on a guess).

Advisory steps (``continue-on-error``) report outcome ``failure`` with
conclusion ``success``; the conclusion is the job-visible verdict, so
they never classify the job failed.

This script runs as the last step of a job (``if: always()``), writes
``classification``, ``culprit`` and ``timeout_kind`` (``step``/``job``)
job outputs, a step-summary section, and a one-line annotation. It
always exits 0: classification must never change the job's own
conclusion.

Environment:
    STEPS_JSON     JSON of the ``steps`` context (``toJSON(steps)``)
    JOB_STATUS     ``job.status`` at classification time
    JOB_NAME       job id / display name for messages
    GH_TOKEN       token for the Actions API evidence lookup (optional)
    GITHUB_REPOSITORY / GITHUB_RUN_ID / GITHUB_RUN_ATTEMPT /
    GITHUB_API_URL standard Actions variables (optional)
    WORKFLOW_PATH  workflow file to read timeout limits from
                   (default .github/workflows/ci.yml)
"""

from __future__ import annotations

import json
import os
import re
import sys
import urllib.request
from datetime import datetime, timezone

TIMEOUT = "timeout"
FAILURE = "failure"
SUCCESS = "success"
CANCELLED = "cancelled"

KIND_STEP = "step"
KIND_JOB = "job"

# A step/job cut off by its limit runs for (almost) exactly the
# limit; allow a few seconds of runner teardown slack.
TIMEOUT_SLACK_SECONDS = 15

STEP_TIMEOUT_ANNOTATION_MARKERS = (
    "has timed out",
    "timed out after",
)

JOB_TIMEOUT_ANNOTATION_MARKERS = (
    "exceeded the maximum execution time",
    "maximum execution time of",
)


def effective_outcome(info: dict) -> str:
    """Job-visible outcome of a step (advisory failures count as success)."""
    outcome = str((info or {}).get("outcome", "")).lower()
    conclusion = str((info or {}).get("conclusion", "")).lower()
    if conclusion == "success" and outcome == "failure":
        return "success"
    return outcome


def _annotation_text(ann: dict) -> str:
    return " ".join(
        str((ann or {}).get(k, "")) for k in ("title", "message", "annotation_level")
    ).lower()


def annotation_timeout_for_step(annotations: list, step_name: str) -> bool:
    """True when a timeout annotation names this step.

    Step-timeout annotations carry the step's display name in the
    title and/or message ("The action 'Install dependencies' has
    timed out after 8 minutes"). An annotation about a different
    step — or a job-level one — is not evidence for this step.
    """
    name = (step_name or "").strip().lower()
    if not name:
        return False
    for ann in annotations or []:
        text = _annotation_text(ann)
        if not any(marker in text for marker in STEP_TIMEOUT_ANNOTATION_MARKERS):
            continue
        title = str((ann or {}).get("title", "")).strip().lower()
        message = str((ann or {}).get("message", "")).lower()
        if title == name or name in message:
            return True
    return False


def annotation_says_job_timeout(annotations: list) -> bool:
    """True when an annotation reports the whole job hitting its limit."""
    for ann in annotations or []:
        text = _annotation_text(ann)
        if any(marker in text for marker in JOB_TIMEOUT_ANNOTATION_MARKERS):
            return True
    return False


def timing_says_timeout(step_timing: dict, timeout_minutes) -> bool:
    """True when a failed step's measured duration reached its limit."""
    if not step_timing or not timeout_minutes:
        return False
    duration = step_timing.get("duration_seconds")
    if duration is None:
        return False
    return duration >= float(timeout_minutes) * 60 - TIMEOUT_SLACK_SECONDS


def job_timing_says_timeout(job_elapsed_seconds, job_timeout_minutes) -> bool:
    """True when the job's elapsed time reached its job-level limit."""
    if job_elapsed_seconds is None or not job_timeout_minutes:
        return False
    return float(job_elapsed_seconds) >= float(job_timeout_minutes) * 60 - TIMEOUT_SLACK_SECONDS


def classify(steps: dict, job_status: str, timing: dict | None = None,
             annotations: list | None = None,
             timeouts: dict | None = None,
             step_names: dict | None = None,
             job_elapsed_seconds=None,
             job_timeout_minutes=None) -> tuple[str, str, str]:
    """Return (classification, culprit_step_id, timeout_kind).

    ``steps`` maps step id -> {"outcome": ..., "conclusion": ...}.
    ``timing`` maps step id -> {"duration_seconds": float, ...} from the
    Actions API (optional). ``timeouts`` maps step id -> timeout-minutes
    parsed from the workflow (optional). ``step_names`` maps step id ->
    display name, used to match timeout annotations to the failed step
    (optional). ``job_elapsed_seconds`` / ``job_timeout_minutes`` carry
    the whole-job timeout evidence (optional). ``timeout_kind`` is
    ``"step"`` or ``"job"`` when classification is ``timeout``, else "".
    """
    timing = timing or {}
    timeouts = timeouts or {}
    step_names = step_names or {}
    first_cancelled = ""
    first_failed = ""
    for step_id, info in (steps or {}).items():
        if step_id == "classify":
            continue
        outcome = effective_outcome(info)
        if outcome == "cancelled" and not first_cancelled:
            first_cancelled = step_id
        elif outcome == "failure" and not first_failed:
            first_failed = step_id

    if first_failed:
        if annotation_timeout_for_step(annotations, step_names.get(first_failed, "")):
            return TIMEOUT, first_failed, KIND_STEP
        if timing_says_timeout(timing.get(first_failed), timeouts.get(first_failed)):
            return TIMEOUT, first_failed, KIND_STEP
        return FAILURE, first_failed, ""
    if first_cancelled or job_status == "cancelled":
        # A whole-job timeout also lands here (job reports cancelled).
        # Keep it apart from a supersede: only timeout evidence — a
        # job-level annotation or elapsed time at the job limit —
        # separates the two.
        if annotation_says_job_timeout(annotations):
            return TIMEOUT, first_cancelled, KIND_JOB
        if job_timing_says_timeout(job_elapsed_seconds, job_timeout_minutes):
            return TIMEOUT, first_cancelled, KIND_JOB
        return CANCELLED, first_cancelled, ""
    if job_status == "success":
        return SUCCESS, "", ""
    return FAILURE, "", ""


def message(job_name: str, classification: str, culprit: str,
            timeout_kind: str = "") -> str:
    if classification == SUCCESS:
        return f"{job_name}: all steps completed successfully."
    if classification == TIMEOUT and timeout_kind == KIND_JOB:
        where = f" during step '{culprit}'" if culprit else ""
        return (
            f"{job_name}: TIMED OUT at the job limit{where}. The whole "
            "job was cut off at its timeout-minutes limit (annotation/"
            "timing evidence) — it was not superseded by a newer run. "
            "This is an infrastructure stall (runner, network, or "
            "package index), not necessarily a code failure. Re-run "
            "the workflow to confirm."
        )
    if classification == TIMEOUT:
        where = f" at step '{culprit}'" if culprit else ""
        return (
            f"{job_name}: TIMED OUT{where}. The step ran to its "
            "timeout-minutes limit (annotation/timing evidence) — this "
            "is an infrastructure stall (runner, network, or package "
            "index), not necessarily a code failure. Re-run the "
            "workflow to confirm."
        )
    if classification == CANCELLED:
        return (
            f"{job_name}: CANCELLED before completion (superseded by a "
            "newer run or cancelled manually). No step verdict was reached."
        )
    where = f" at step '{culprit}'" if culprit else ""
    return (
        f"{job_name}: FAILED{where}. A step exited non-zero before its "
        "timeout limit — this is a real failure; see that step's log above."
    )


# ---------------------------------------------------------------------------
# Evidence lookup (Actions API). Every lookup degrades independently:
# a failed annotations call must not discard timing evidence, and a
# failed timing call must not discard annotations. Evidence is never
# invented.
# ---------------------------------------------------------------------------

def _api_get(url: str, token: str):
    req = urllib.request.Request(
        url,
        headers={
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "ci-classify",
        },
    )
    with urllib.request.urlopen(req, timeout=15) as resp:
        return json.loads(resp.read().decode("utf-8"))


def parse_workflow_steps(workflow_text: str, job_id: str) -> dict:
    """Map step id -> {"name": str, "timeout_minutes": float|None}.

    Minimal indentation scan for the ci.yml shape (no YAML dependency
    in every job): jobs sit at indent 2, steps start with ``- `` at
    indent 4, step keys at indent 6.
    """
    steps: dict[str, dict] = {}
    in_job = False
    current = None

    def flush():
        if current and current.get("id"):
            steps[current["id"]] = {
                "name": current.get("name", ""),
                "timeout_minutes": current.get("timeout_minutes"),
            }

    for raw in workflow_text.splitlines():
        if not raw.strip() or raw.lstrip().startswith("#"):
            continue
        indent = len(raw) - len(raw.lstrip())
        line = raw.strip()
        m = re.match(r"^([A-Za-z0-9_-]+):\s*$", line)
        if m and indent == 2:
            flush()
            current = None
            in_job = m.group(1) == job_id
            continue
        if not in_job:
            continue
        if line.startswith("- "):
            flush()
            current = {"id": None, "name": "", "timeout_minutes": None}
            line = line[2:].strip()
            if not line:
                continue
        if current is None:
            continue
        m = re.match(r"^name:\s*(.+?)\s*$", line)
        if m and indent <= 6:
            current["name"] = m.group(1).strip("\"'")
            continue
        m = re.match(r"^id:\s*(\S+)\s*$", line)
        if m:
            current["id"] = m.group(1)
            continue
        m = re.match(r"^timeout-minutes:\s*([0-9]+(?:\.[0-9]+)?)\s*$", line)
        if m and indent >= 6:
            current["timeout_minutes"] = float(m.group(1))
    flush()
    return steps


def parse_step_timeouts(workflow_text: str, job_id: str) -> dict:
    return {
        sid: info["timeout_minutes"]
        for sid, info in parse_workflow_steps(workflow_text, job_id).items()
        if info.get("timeout_minutes") is not None
    }


def parse_job_timeout(workflow_text: str, job_id: str):
    """The job-level ``timeout-minutes`` for ``job_id``, or None.

    Job keys sit at indent 4; step keys at indent 6+, so the first
    ``timeout-minutes`` at indent 4 inside the job is the job limit.
    """
    in_job = False
    for raw in workflow_text.splitlines():
        if not raw.strip() or raw.lstrip().startswith("#"):
            continue
        indent = len(raw) - len(raw.lstrip())
        line = raw.strip()
        m = re.match(r"^([A-Za-z0-9_-]+):\s*$", line)
        if m and indent == 2:
            in_job = m.group(1) == job_id
            continue
        if not in_job:
            continue
        m = re.match(r"^timeout-minutes:\s*([0-9]+(?:\.[0-9]+)?)\s*$", line)
        if m and indent == 4:
            return float(m.group(1))
    return None


def _parse_ts(value: str):
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except Exception:
        return None


def fetch_evidence(env, now=None) -> tuple[dict, list, dict, dict, object, object]:
    """Return (timing, annotations, timeouts, step_names, job_elapsed, job_limit).

    ``timing`` maps step id -> {"duration_seconds": float};
    ``step_names`` maps step id -> display name; ``job_elapsed`` is
    seconds since the job started (None if unknown); ``job_limit`` is
    the job-level timeout-minutes from the workflow (None if unset).
    """
    token = env.get("GH_TOKEN") or env.get("GITHUB_TOKEN") or ""
    repo = env.get("GITHUB_REPOSITORY", "")
    run_id = env.get("GITHUB_RUN_ID", "")
    attempt = env.get("GITHUB_RUN_ATTEMPT", "1") or "1"
    api = (env.get("GITHUB_API_URL") or "https://api.github.com").rstrip("/")
    job_name = env.get("JOB_NAME", "")
    workflow_path = env.get("WORKFLOW_PATH", ".github/workflows/ci.yml")
    now = now or datetime.now(timezone.utc)

    timeouts: dict[str, float] = {}
    step_names: dict[str, str] = {}
    job_limit = None
    try:
        with open(workflow_path, encoding="utf-8") as fh:
            workflow_text = fh.read()
        wf_steps = parse_workflow_steps(workflow_text, job_name)
        timeouts = {
            sid: info["timeout_minutes"]
            for sid, info in wf_steps.items()
            if info.get("timeout_minutes") is not None
        }
        step_names = {
            sid: info["name"] for sid, info in wf_steps.items() if info.get("name")
        }
        job_limit = parse_job_timeout(workflow_text, job_name)
    except Exception:
        timeouts, step_names, job_limit = {}, {}, None

    if not (token and repo and run_id):
        return {}, [], timeouts, step_names, None, job_limit

    timing: dict[str, dict] = {}
    annotations: list = []
    job_elapsed = None
    job = None
    try:
        data = _api_get(
            f"{api}/repos/{repo}/actions/runs/{run_id}/attempts/{attempt}/jobs?per_page=100",
            token,
        )
        jobs = data.get("jobs", []) if isinstance(data, dict) else []
        for candidate in jobs:
            name = str(candidate.get("name", ""))
            if name == job_name or name.startswith(job_name + " "):
                job = candidate
                break
        if job is None and jobs:
            job = jobs[0] if len(jobs) == 1 else None
    except Exception:
        job = None

    if job is not None:
        started = _parse_ts(job.get("started_at", ""))
        if started is not None:
            job_elapsed = (now - started).total_seconds()
        name_to_id = {name: sid for sid, name in step_names.items()}
        for step in job.get("steps", []) or []:
            s_started = _parse_ts(step.get("started_at", ""))
            s_completed = _parse_ts(step.get("completed_at", ""))
            if not (s_started and s_completed):
                continue
            duration = (s_completed - s_started).total_seconds()
            sid = name_to_id.get(str(step.get("name", "")).strip(), "")
            if sid:
                timing[sid] = {"duration_seconds": duration}
        # Annotations are a separate lookup: its failure must not
        # discard the timing evidence gathered above.
        job_id = job.get("id")
        if job_id:
            try:
                ann = _api_get(
                    f"{api}/repos/{repo}/check-runs/{job_id}/annotations?per_page=100",
                    token,
                )
                if isinstance(ann, list):
                    annotations = ann
            except Exception:
                annotations = []
    return timing, annotations, timeouts, step_names, job_elapsed, job_limit


def main() -> int:
    job_name = os.environ.get("JOB_NAME", "job")
    job_status = os.environ.get("JOB_STATUS", "").strip().lower()
    try:
        steps = json.loads(os.environ.get("STEPS_JSON") or "{}")
        if not isinstance(steps, dict):
            steps = {}
    except json.JSONDecodeError:
        steps = {}

    timing, annotations, timeouts, step_names, job_elapsed, job_limit = (
        fetch_evidence(os.environ)
    )
    classification, culprit, timeout_kind = classify(
        steps, job_status, timing=timing, annotations=annotations,
        timeouts=timeouts, step_names=step_names,
        job_elapsed_seconds=job_elapsed, job_timeout_minutes=job_limit,
    )
    text = message(job_name, classification, culprit, timeout_kind)

    output_path = os.environ.get("GITHUB_OUTPUT")
    if output_path:
        with open(output_path, "a", encoding="utf-8") as out:
            out.write(f"classification={classification}\n")
            out.write(f"culprit={culprit}\n")
            out.write(f"timeout_kind={timeout_kind}\n")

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
