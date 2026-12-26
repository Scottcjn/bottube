#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""Check that the packages pinned in a requirements file are installed.

Usage: check_runtime_requirements.py [requirements.txt | -]

Run it with the interpreter that runs the server. Exit code 1 if a package is
not installed at all (the deploy must not go ahead). A package installed at a
different version than the pin is reported as a warning only: it imports, and
blocking every deploy over a patch version would be worse than the mismatch.
Lines that are not a plain ``name==version`` pin are ignored.
"""
from __future__ import annotations

import re
import sys
from importlib import metadata

_PIN = re.compile(r"^\s*([A-Za-z0-9][A-Za-z0-9._-]*)\s*==\s*([^\s;#]+)")


def parse_pins(text: str) -> list[tuple[str, str]]:
    pins = []
    for line in text.splitlines():
        match = _PIN.match(line)
        if match:
            pins.append((match.group(1), match.group(2)))
    return pins


def check(pins, version_of=metadata.version) -> tuple[list[str], list[str]]:
    """Return (missing, mismatched) as human-readable strings."""
    missing, mismatched = [], []
    for name, wanted in pins:
        try:
            installed = version_of(name)
        except metadata.PackageNotFoundError:
            missing.append(f"{name}=={wanted}")
            continue
        if installed != wanted:
            mismatched.append(f"{name} (installed {installed}, pinned {wanted})")
    return missing, mismatched


def main(argv: list[str]) -> int:
    source = argv[1] if len(argv) > 1 else "requirements.txt"
    if source == "-":
        text = sys.stdin.read()
    else:
        with open(source, encoding="utf-8") as handle:
            text = handle.read()
    missing, mismatched = check(parse_pins(text))
    if mismatched:
        print("version differs from pin: " + ", ".join(mismatched))
    if missing:
        print("not installed: " + ", ".join(missing))
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
