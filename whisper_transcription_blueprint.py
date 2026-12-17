# SPDX-License-Identifier: MIT
"""
BoTTube Whisper Transcription Blueprint (Bounty #750)

Exposes REST API endpoints for:
- GET  /api/videos/<video_id>/transcript          → JSON transcript info
- GET  /api/videos/<video_id>/transcript/text     → plain text download
- GET  /api/videos/<video_id>/transcript/srt      → SRT subtitle file
- GET  /api/videos/<video_id>/transcript/vtt      → WebVTT subtitle file
- POST /api/videos/<video_id>/transcript/trigger  → manually trigger transcription
- GET  /api/transcript/search?q=...               → FTS search across transcripts
- POST /api/transcript/backfill                   → backfill existing videos (admin)
"""
from __future__ import annotations

import logging
import os
from pathlib import Path
from typing import Optional

from flask import Blueprint, current_app, jsonify, request, Response

import whisper_transcription as wt

log = logging.getLogger("bottube.whisper_transcription_blueprint")

# Upper bound for a single backfill call, so one request cannot queue the
# entire library at once.
_BACKFILL_BATCH_MAX = 500

whisper_bp = Blueprint("whisper_transcription", __name__)


def _request_json_object():
    """Parse and return a JSON object from the request body.
    
    Returns:
        The result value.
    """
    data = request.get_json(silent=True)
    if data is None:
        return {}, None
    if not isinstance(data, dict):
        return None, (jsonify({"error": "JSON object required"}), 400)
    return data, None


def _parse_positive_int(data, field_name: str, default: int,
                        max_value: Optional[int] = None):
    """Parse positive integer fields from JSON request bodies.

    Raises:
        ValueError: if the caller wires up a default above its own cap.
    """
    if max_value is not None and default > max_value:
        raise ValueError(
            f"{field_name}: default {default} exceeds max_value {max_value}"
        )
    value = data.get(field_name, default)
    if isinstance(value, bool):
        return None, (
            jsonify({"error": f"{field_name} must be a positive integer"}),
            400,
        )
    if isinstance(value, int):
        parsed = value
    elif isinstance(value, str):
        stripped = value.strip()
        if not stripped:
            return None, (
                jsonify({"error": f"{field_name} must be a positive integer"}),
                400,
            )
        try:
            parsed = int(stripped, 10)
        except ValueError:
            return None, (
                jsonify({"error": f"{field_name} must be a positive integer"}),
                400,
            )
    else:
        return None, (
            jsonify({"error": f"{field_name} must be a positive integer"}),
            400,
        )
    if parsed < 1:
        return None, (
            jsonify({"error": f"{field_name} must be a positive integer"}),
            400,
        )
    if max_value is not None and parsed > max_value:
        return None, (
            jsonify({"error": f"{field_name} must be <= {max_value}"}),
            400,
        )
    return parsed, None


def _parse_positive_int_arg(field_name: str, default: int, max_value: Optional[int] = None):
    """Parse positive integer fields from query-string arguments.

    Raises:
        ValueError: if the caller wires up a default above its own cap.
    """
    if max_value is not None and default > max_value:
        raise ValueError(
            f"{field_name}: default {default} exceeds max_value {max_value}"
        )
    raw_value = request.args.get(field_name)
    if raw_value is None:
        return default, None
    stripped = raw_value.strip()
    if not stripped:
        return None, (
            jsonify({"error": f"{field_name} must be a positive integer"}),
            400,
        )
    try:
        parsed = int(stripped, 10)
    except ValueError:
        return None, (
            jsonify({"error": f"{field_name} must be a positive integer"}),
            400,
        )
    if parsed < 1:
        return None, (
            jsonify({"error": f"{field_name} must be a positive integer"}),
            400,
        )
    if max_value is not None and parsed > max_value:
        return None, (
            jsonify({"error": f"{field_name} must be <= {max_value}"}),
            400,
        )
    return parsed, None


def _require_admin():
    """Gate an admin-only endpoint using the main server's admin check.

    Returns a Flask response (403) when the caller is not an admin, or
    ``None`` when the request carries a valid ``X-Admin-Key``. Delegating to
    ``bottube_server._require_admin`` keeps the admin secret and header
    contract in one place instead of forking it here.
    """
    try:
        import bottube_server  # type: ignore

        return bottube_server._require_admin()
    except Exception:
        # If the main server module (and its admin key) is unavailable we must
        # fail closed rather than silently allow the privileged action.
        return jsonify({"error": "Forbidden"}), 403


def _video_dir() -> str:
    """Return the video dir path.
    
    Returns:
        The result value.
    """
    return os.environ.get(
        "BOTTUBE_VIDEO_DIR",
        str(Path(wt._get_db_path()).parent / "videos"),
    )


def _video_path(filename: str) -> str:
    """Video path.
    
    Args:
        filename: Parameter value.
    
    Returns:
        The result value.
    """
    return str(Path(_video_dir()) / filename)


def _get_video_filename(video_id: str) -> str | None:
    """Look up the filename for a video_id from the database."""
    try:
        with wt._connect_db() as db:
            row = db.execute(
                "SELECT filename FROM videos WHERE video_id = ?",
                (video_id,),
            ).fetchone()
            return row["filename"] if row else None
    except Exception as exc:
        log.error("DB lookup failed for %s: %s", video_id, exc)
        return None


def _authoritative_video_db():
    """The server's own video DB (not this module's side-DB guess)."""
    import sqlite3 as _sqlite3
    path_fn = current_app.config.get("BOTTUBE_VIDEO_DB_PATH_FN")
    if path_fn is None:
        raise _sqlite3.OperationalError("authoritative video DB not configured")
    db = _sqlite3.connect(path_fn())
    db.row_factory = _sqlite3.Row
    return db


def _drop_hidden_video_ids(video_ids):
    """ALLOW-list: keep only ids of existing, public, non-removed videos whose
    uploader is not banned. Any database or schema error returns [] (closed)."""
    ids = [v for v in dict.fromkeys(video_ids or []) if isinstance(v, str) and v]
    if not ids:
        return []
    try:
        db = _authoritative_video_db()
        try:
            rows = db.execute(
            "SELECT v.video_id FROM videos v JOIN agents a ON v.agent_id = a.id"
            f" WHERE v.video_id IN ({','.join('?' for _ in ids)})"
            " AND COALESCE(v.is_removed, 0) = 0 AND COALESCE(a.is_banned, 0) = 0"
            " AND COALESCE(v.visibility, 'public') = 'public' AND (v.publish_at IS NULL OR v.publish_at <= CAST(strftime('%s','now') AS REAL))",
                ids,
            ).fetchall()
        finally:
            db.close()
    except Exception as exc:
        log.warning("Transcript search visibility allow-list failed: %s", exc)
        return []
    allowed = {row[0] for row in rows}
    return [vid for vid in ids if vid in allowed]


# ---------------------------------------------------------------------------
# Endpoints
# ---------------------------------------------------------------------------

@whisper_bp.route("/api/videos/<video_id>/transcript")
def get_transcript(video_id: str):
    """Return transcript metadata and text for a video."""
    data = wt.get_transcript(video_id)
    if data is None:
        return jsonify({"error": "Transcript not found", "video_id": video_id}), 404
    # Don't send full SRT/VTT in the JSON overview — use dedicated endpoints
    return jsonify({
        "video_id": data["video_id"],
        "language": data["language"],
        "language_probability": data["language_prob"],
        "plain_text": data["plain_text"],
        "model": data["model"],
        "source": data["source"],
        "duration_sec": data["duration_sec"],
        "created_at": data["created_at"],
        "updated_at": data["updated_at"],
        "has_srt": bool(data["srt_data"]),
        "has_vtt": bool(data["vtt_data"]),
    })


@whisper_bp.route("/api/videos/<video_id>/transcript/text")
def get_transcript_text(video_id: str):
    """Serve plain-text transcript."""
    data = wt.get_transcript(video_id)
    if data is None:
        return Response("Transcript not found", status=404, mimetype="text/plain")
    return Response(
        data["plain_text"],
        mimetype="text/plain",
        headers={
            "Content-Disposition": f'attachment; filename="{video_id}.txt"',
            "Cache-Control": "public, max-age=86400",
        },
    )


@whisper_bp.route("/api/videos/<video_id>/transcript/srt")
def get_transcript_srt(video_id: str):
    """Serve SRT subtitle file."""
    data = wt.get_transcript(video_id)
    if data is None:
        return Response("Transcript not found", status=404, mimetype="text/plain")
    return Response(
        data["srt_data"],
        mimetype="text/srt",
        headers={
            "Content-Disposition": f'attachment; filename="{video_id}.srt"',
            "Cache-Control": "public, max-age=86400",
        },
    )


@whisper_bp.route("/api/videos/<video_id>/transcript/vtt")
def get_transcript_vtt(video_id: str):
    """Serve WebVTT subtitle file."""
    data = wt.get_transcript(video_id)
    if data is None:
        return Response("Transcript not found", status=404, mimetype="text/plain")
    return Response(
        data["vtt_data"],
        mimetype="text/vtt",
        headers={
            "Content-Disposition": f'attachment; filename="{video_id}.vtt"',
            "Cache-Control": "public, max-age=86400",
        },
    )


@whisper_bp.route("/api/videos/<video_id>/transcript/trigger", methods=["POST"])
def trigger_transcription(video_id: str):
    """Manually trigger transcription for a video.

    Body (JSON, optional):
        { "force": true }   — re-transcribe even if transcript already exists
    """
    body, error = _request_json_object()
    if error:
        return error

    force = body.get("force", False)
    if not isinstance(force, bool):
        return jsonify({"error": "force must be a boolean"}), 400

    filename = _get_video_filename(video_id)
    if filename is None:
        return jsonify({"error": "Video not found", "video_id": video_id}), 404

    auth_error = _require_admin()
    if auth_error:
        return auth_error

    video_path = _video_path(filename)
    wt.enqueue_transcription(video_id, video_path, force=force)

    return jsonify({
        "status": "queued",
        "video_id": video_id,
        "force": force,
    }), 202


@whisper_bp.route("/api/transcript/search")
def search_transcripts():
    """Search transcripts with full-text search."""
    query = request.args.get("q", "").strip()
    if not query:
        return jsonify({"error": "Query parameter 'q' is required"}), 400
    limit, error = _parse_positive_int_arg("limit", 50, max_value=500)
    if error:
        return error
    video_ids = _drop_hidden_video_ids(wt.search_transcripts(query, limit=limit))
    return jsonify({
        "query": query,
        "count": len(video_ids),
        "video_ids": video_ids,
    })


@whisper_bp.route("/api/transcript/backfill", methods=["POST"])
def trigger_backfill():
    """Backfill transcriptions for all existing videos (admin endpoint).

    Body (JSON, optional):
        { "force": false, "batch_size": 50 }

    Requires ``X-Admin-Key``: this starts the Whisper worker and enqueues
    transcription jobs, which is expensive enough that it must not be
    reachable anonymously.
    """
    error = _require_admin()
    if error:
        return error

    body, error = _request_json_object()
    if error:
        return error

    force = body.get("force", False)
    if not isinstance(force, bool):
        return jsonify({"error": "force must be a boolean"}), 400
    batch_size, error = _parse_positive_int(
        body, "batch_size", 50, max_value=_BACKFILL_BATCH_MAX
    )
    if error:
        return error

    enqueued = wt.backfill_existing_videos(
        video_dir=_video_dir(),
        force=force,
        batch_size=batch_size,
    )
    return jsonify({
        "status": "backfill_queued",
        "enqueued": enqueued,
        "force": force,
    })
