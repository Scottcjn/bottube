#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""Repair videos.tags rows that are not a canonical JSON array.

Background: PATCH /api/videos/<id> used to store tags as a comma-joined string
(``a,b``) while both upload paths stored ``json.dumps(tags)`` (``["a","b"]``).
Every read path parses the column as JSON, so each PATCHed row made
GET /api/videos/<id> return HTTP 500 until it was rewritten by hand. The server
now writes and reads the canonical format, but rows PATCHed before that fix are
still broken in the database; this rewrites them.

Idempotent: a row already holding a JSON array is left untouched, so the script
can be run repeatedly. Dry run by default; pass --apply to write.

    python3 scripts/repair_video_tags.py --db /root/bottube/bottube.db
    python3 scripts/repair_video_tags.py --db /root/bottube/bottube.db --apply
"""
from __future__ import annotations

import argparse
import os
import sqlite3
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from video_tags import is_canonical_tags_column, tags_column_value  # noqa: E402

DEFAULT_DB = os.environ.get("BOTTUBE_DB_PATH") or os.environ.get("BOTTUBE_DB") \
    or "/root/bottube/bottube.db"


def find_broken(db: sqlite3.Connection) -> list:
    """Return [(video_id, raw, repaired)] for every non-canonical tags row."""
    broken = []
    for row in db.execute("SELECT video_id, tags FROM videos ORDER BY rowid"):
        raw = row["tags"]
        if is_canonical_tags_column(raw):
            continue
        broken.append((row["video_id"], raw, tags_column_value(raw)))
    return broken


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--db", default=DEFAULT_DB, help=f"SQLite path (default: {DEFAULT_DB})")
    parser.add_argument("--apply", action="store_true",
                        help="write the repaired values (default: dry run)")
    parser.add_argument("--limit", type=int, default=0,
                        help="only repair the first N broken rows (0 = all)")
    args = parser.parse_args(argv)

    if not Path(args.db).exists():
        print(f"error: database not found: {args.db}", file=sys.stderr)
        return 2

    db = sqlite3.connect(args.db)
    db.row_factory = sqlite3.Row
    try:
        broken = find_broken(db)
        if args.limit > 0:
            broken = broken[: args.limit]

        if not broken:
            print("No rows to repair: every videos.tags value is a JSON array.")
            return 0

        print(f"{len(broken)} row(s) with a non-canonical tags column:")
        for video_id, raw, repaired in broken:
            print(f"  {video_id}: {raw!r} -> {repaired}")

        if not args.apply:
            print("\nDry run: nothing written. Re-run with --apply to repair.")
            return 0

        for video_id, _raw, repaired in broken:
            db.execute("UPDATE videos SET tags = ? WHERE video_id = ?", (repaired, video_id))
        db.commit()
        print(f"\nRepaired {len(broken)} row(s).")
        return 0
    finally:
        db.close()


if __name__ == "__main__":
    raise SystemExit(main())
