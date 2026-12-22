# SPDX-License-Identifier: MIT
"""requirements.txt is what production installs from; the auto-deploy checks it."""
import importlib.util
import subprocess
import sys
from importlib import metadata
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
CHECKER = ROOT / "scripts" / "check_runtime_requirements.py"

_spec = importlib.util.spec_from_file_location("check_runtime_requirements", CHECKER)
checker = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(checker)


def _pins(name: str) -> dict:
    return dict(checker.parse_pins((ROOT / name).read_text(encoding="utf-8")))


def test_runtime_pins_cover_both_signature_libraries():
    pins = _pins("requirements.txt")
    assert set(pins) == {"eth-account", "PyNaCl"}


def test_runtime_pins_match_what_ci_tests():
    runtime, ci = _pins("requirements.txt"), _pins("requirements-ci.txt")
    for name, version in runtime.items():
        assert ci.get(name) == version, f"{name}: requirements.txt and requirements-ci.txt disagree"


def test_parse_pins_ignores_everything_but_plain_pins():
    text = "# comment\n\nFlask==3.1.3\n  PyNaCl == 1.6.2  # note\nrequests>=2\n-r other.txt\n"
    assert checker.parse_pins(text) == [("Flask", "3.1.3"), ("PyNaCl", "1.6.2")]


def test_check_reports_missing_and_mismatched():
    def version_of(name):
        if name == "gone":
            raise metadata.PackageNotFoundError(name)
        return "2.0"

    missing, mismatched = checker.check([("gone", "1.0"), ("old", "1.0"), ("fine", "2.0")], version_of)
    assert missing == ["gone==1.0"]
    assert mismatched == ["old (installed 2.0, pinned 1.0)"]


def test_checker_exit_codes():
    def run(text):
        return subprocess.run(
            [sys.executable, str(CHECKER), "-"], input=text, capture_output=True, text=True, timeout=60
        )

    missing = run("definitely-not-a-real-package-xyz==1.0\n")
    assert missing.returncode == 1
    assert "not installed: definitely-not-a-real-package-xyz==1.0" in missing.stdout

    # Installed at another version: a warning, not a stop.
    other_version = run("pytest==0.0.1\n")
    assert other_version.returncode == 0
    assert "version differs from pin" in other_version.stdout

    assert run("# nothing pinned\n").returncode == 0


def test_autodeploy_script_has_the_dependency_gate():
    script = (ROOT / "scripts" / "bottube_autodeploy.sh").read_text(encoding="utf-8")
    gate = script.index("check_runtime_requirements.py")
    # The gate runs before anything on the server is changed.
    assert gate < script.index("systemctl restart bottube")
    assert gate < script.index('git checkout "$SHA" -- .')
    assert "pip install" not in script.split("# --- dependency gate")[0].split("set -u")[1]
    assert subprocess.run(["bash", "-n", str(ROOT / "scripts" / "bottube_autodeploy.sh")]).returncode == 0
