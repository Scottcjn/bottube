"""Unit tests for .github/scripts/preflight_env.py (bounty #16472).

Simulates the unconfigured case (secret absent) that the rtc-reward
workflow must skip cleanly instead of crashing behind
continue-on-error.
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / ".github" / "scripts"))

import preflight_env


def run_preflight(tmp_path, monkeypatch, environ, *argv):
    output = tmp_path / "github_output"
    summary = tmp_path / "github_summary"
    monkeypatch.setenv("GITHUB_OUTPUT", str(output))
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))
    for key in list(environ):
        monkeypatch.setenv(key, environ[key])
    code = preflight_env.main(list(argv))
    return code, output.read_text() if output.exists() else "", summary.read_text() if summary.exists() else ""


def test_missing_secret_skips_cleanly(tmp_path, monkeypatch, capsys):
    monkeypatch.delenv("RTC_ADMIN_KEY", raising=False)
    code, output, summary = run_preflight(
        tmp_path, monkeypatch, {}, "--label", "RTC reward", "RTC_ADMIN_KEY"
    )
    assert code == 0
    assert "configured=false" in output
    assert "RTC_ADMIN_KEY" in summary
    assert "::warning::RTC reward skipped: RTC_ADMIN_KEY is not set." in capsys.readouterr().out


def test_present_secret_configures(tmp_path, monkeypatch):
    code, output, summary = run_preflight(
        tmp_path, monkeypatch, {"RTC_ADMIN_KEY": "present"}, "RTC_ADMIN_KEY"
    )
    assert code == 0
    assert "configured=true" in output
    assert summary == ""


def test_blank_secret_counts_as_missing(tmp_path, monkeypatch):
    code, output, _ = run_preflight(tmp_path, monkeypatch, {"RTC_ADMIN_KEY": "   "}, "RTC_ADMIN_KEY")
    assert code == 0
    assert "configured=false" in output


def test_secret_value_never_printed(tmp_path, monkeypatch, capsys):
    run_preflight(tmp_path, monkeypatch, {"RTC_ADMIN_KEY": "s3cr3t-value"}, "RTC_ADMIN_KEY")
    assert "s3cr3t-value" not in capsys.readouterr().out


def test_missing_vars_helper():
    assert preflight_env.missing_vars(["A", "B"], {"A": "1"}) == ["B"]
    assert preflight_env.missing_vars(["A"], {"A": ""}) == ["A"]
    assert preflight_env.missing_vars(["A"], {"A": "x"}) == []
