"""Behavioral test for the bottube-verify reachability preflight (#16472).

The preflight captures curl's ``%{http_code}``. The original capture
(``... || echo 000``) appended a second ``000`` on curl failure —
curl already prints ``000`` via ``-w`` before exiting non-zero — so
the code became ``000000``, never equalled ``"000"``, and the check
always reported the instance reachable (maintainer review, PR
#2403). This test runs the workflow's actual capture line against a
dead endpoint and a live one.
"""

import re
import subprocess
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = ROOT / ".github/workflows/bottube-verify.yml"


def capture_line():
    workflow = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))
    steps = workflow["jobs"]["verify"]["steps"]
    preflight = [s for s in steps if s.get("name") == "Preflight BoTTube reachability"]
    assert preflight, "bottube-verify lost its reachability preflight"
    run = str(preflight[0].get("run", ""))
    for line in run.splitlines():
        if line.strip().startswith("code=$("):
            return line.strip(), run
    raise AssertionError("reachability preflight has no code=$(...) capture line")


def run_capture(base):
    line, _ = capture_line()
    script = f'BOTTUBE_BASE="{base}"\n{line}\nprintf "%s" "$code"\n'
    completed = subprocess.run(
        ["bash", "-c", script], capture_output=True, text=True, timeout=30,
    )
    return completed.stdout.strip()


def test_dead_endpoint_captures_exactly_000():
    # Port 1 on loopback: connection refused, curl exits non-zero.
    assert run_capture("http://127.0.0.1:1") == "000"


def test_capture_line_has_no_double_zero_fallback():
    line, run = capture_line()
    assert "|| echo 000" not in line, (
        "the || echo 000 fallback doubles curl's own 000 into 000000"
    )
    assert 'if [ "$code" = "000" ]' in run


@pytest.mark.skipif(
    subprocess.run(["bash", "-c", "command -v python3"], capture_output=True).returncode != 0,
    reason="python3 needed for the live-endpoint half",
)
def test_live_endpoint_captures_real_status():
    server = subprocess.Popen(
        ["python3", "-m", "http.server", "18741", "--bind", "127.0.0.1"],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    try:
        code = ""
        for _ in range(20):
            code = run_capture("http://127.0.0.1:18741")
            if code == "200":
                break
        assert code == "200"
    finally:
        server.terminate()
        server.wait(timeout=10)
