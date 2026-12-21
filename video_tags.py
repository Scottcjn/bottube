# SPDX-License-Identifier: MIT
"""Canonical encoding/decoding for the ``videos.tags`` column.

The column stores a JSON array of strings (``["a","b"]``). Both upload paths
always wrote that, but the PATCH ``/api/videos/<id>`` endpoint used to write a
comma-joined string (``a,b``) instead. Every read path ``json.loads()`` the
column, so a PATCHed video made its detail endpoint return HTTP 500.

``tags_column_value`` is the only thing that should build a value for the
column; ``parse_tags_column`` reads it back and tolerates the legacy
comma-joined rows instead of raising.
"""
from __future__ import annotations

import json


def split_tag_string(raw) -> list:
    """Split a comma-separated tag string into a clean list of tags."""
    return [t.strip() for t in str(raw).split(",") if t.strip()]


def parse_tags_column(raw) -> list:
    """Parse a ``videos.tags`` value into a list of tag strings.

    Accepts the canonical JSON array, an already-decoded list, and the legacy
    comma-joined string written by PATCH before this was fixed. Never raises:
    a row in any other shape reads back as an empty list rather than a 500.
    """
    if not raw:
        return []
    if isinstance(raw, list):
        return [t for t in raw if isinstance(t, str) and t.strip()]
    text = str(raw).strip()
    if not text:
        return []
    if text.startswith("["):
        try:
            parsed = json.loads(text)
        except Exception:
            # Truncated or otherwise broken JSON: salvage what we can.
            return split_tag_string(text.strip("[]"))
        if isinstance(parsed, list):
            return [t for t in parsed if isinstance(t, str) and t.strip()]
        return []
    return split_tag_string(text)


def tags_column_value(tags) -> str:
    """Build the canonical ``videos.tags`` value: a JSON array of strings.

    A string input is treated as comma-separated, matching what the form
    upload paths accept.
    """
    if tags is None:
        return json.dumps([])
    if isinstance(tags, str):
        tags = split_tag_string(tags)
    return json.dumps([t for t in tags if isinstance(t, str) and t.strip()])


def is_canonical_tags_column(raw) -> bool:
    """True when the stored value is already a JSON array of strings."""
    if raw is None or raw == "":
        # An empty column reads back as [] everywhere; not worth rewriting.
        return True
    if isinstance(raw, list):
        return False
    try:
        parsed = json.loads(str(raw))
    except Exception:
        return False
    return isinstance(parsed, list) and all(isinstance(t, str) for t in parsed)
