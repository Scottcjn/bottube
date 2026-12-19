#!/usr/bin/env python3
"""Preflight: are the environment variables a step needs actually set?

The skip-cleanly pattern: a job that depends on a secret or service
configuration must say so plainly and skip, instead of crashing (or,
worse, hanging) in a way that blames the contributor. This script
checks that each named variable is present and non-empty — values are
never printed — writes ``configured=true/false`` to ``$GITHUB_OUTPUT``,
and on failure emits one ``::warning::`` per missing variable plus a
step-summary section naming the remediation. It always exits 0; the
calling workflow gates the real step on the output.

Usage: preflight_env.py [--label NAME] [--remediation TEXT] VAR [VAR...]
"""

from __future__ import annotations

import argparse
import os
import sys


def missing_vars(names: list[str], environ) -> list[str]:
    return [name for name in names if not str(environ.get(name, "")).strip()]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--label", default="step", help="name used in messages")
    parser.add_argument(
        "--remediation",
        default="Set the missing repository secret(s) under "
        "Settings -> Secrets and variables -> Actions.",
        help="how to fix the missing configuration",
    )
    parser.add_argument("vars", nargs="+", help="environment variables that must be set")
    args = parser.parse_args(argv)

    missing = missing_vars(args.vars, os.environ)
    configured = not missing

    output_path = os.environ.get("GITHUB_OUTPUT")
    if output_path:
        with open(output_path, "a", encoding="utf-8") as out:
            out.write(f"configured={'true' if configured else 'false'}\n")

    if configured:
        print(f"{args.label}: configuration present; step will run.")
        return 0

    for name in missing:
        print(f"::warning::{args.label} skipped: {name} is not set.")
    summary_path = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary_path:
        with open(summary_path, "a", encoding="utf-8") as summary:
            summary.write(f"## {args.label} skipped\n\n")
            summary.write("The step did not run because configuration is missing:\n\n")
            for name in missing:
                summary.write(f"- `{name}` is not set\n")
            summary.write(f"\n{args.remediation}\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
