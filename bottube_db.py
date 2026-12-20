# SPDX-License-Identifier: MIT
from pathlib import Path
import math
import os


def resolve_db_path() -> str:
    """Resolve the BoTTube SQLite path consistently across server and blueprints.

    Precedence:
    1. BOTTUBE_DB_PATH (canonical name used by the main server)
    2. BOTTUBE_DB (legacy alias kept for backward compatibility)
    3. BOTTUBE_BASE_DIR/bottube.db
    4. repo-local bottube.db next to this file
    """
    explicit = os.environ.get("BOTTUBE_DB_PATH") or os.environ.get("BOTTUBE_DB")
    if explicit:
        return explicit
    base_dir = Path(os.environ.get("BOTTUBE_BASE_DIR", str(Path(__file__).resolve().parent)))
    return str(base_dir / "bottube.db")


def escape_like(value: str) -> str:
    """Escape SQLite LIKE metacharacters (\\, %, _) for ESCAPE '\\' queries."""
    return str(value).replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def effective_published_sql(alias: str = "v") -> str:
    """SQL expression: when a video became visible to viewers.

    ``publish_at`` when the upload was scheduled, ``created_at`` otherwise.
    This is the only timestamp that means "how new is this to a viewer".
    ``created_at`` alone means "when was the row written" — keep that for
    provenance, analytics of when the work was done, moderation and
    internal job ordering, never for a recency surface. A video uploaded on
    Monday and released on Thursday is new on Thursday; ordering it by
    ``created_at`` buries it under three days of other uploads the moment it
    goes public, so scheduling costs the creator discovery.

    The CAST is the same affinity lesson as ``bottube_server._listed_video_filter_sql``:
    ``COALESCE(...)`` is an affinity-less expression, so a comparison
    against a TEXT value (e.g. strftime) would never convert. Forcing REAL
    keeps every comparison and ORDER BY numeric even if a legacy row stored
    ``created_at`` as TEXT.
    """
    prefix = f"{alias}." if alias else ""
    return f"CAST(COALESCE({prefix}publish_at, {prefix}created_at) AS REAL)"


def effective_published_at(row):
    """Python twin of :func:`effective_published_sql`.

    ``row`` is a ``sqlite3.Row`` or a dict. A ``published_at`` column (this
    expression already evaluated by SQL) wins, then ``publish_at``, then
    ``created_at``. Returns a float, or ``None`` when no timestamp is usable
    (a row from a pre-migration database has no ``publish_at`` at all, and a
    projection may not have selected either column).
    """
    for key in ("published_at", "publish_at", "created_at"):
        try:
            value = row[key]
        except (KeyError, IndexError, TypeError):
            continue
        if value is None or value == "":
            continue
        try:
            ts = float(value)
        except (TypeError, ValueError):
            continue
        if math.isfinite(ts):
            return ts
    return None
