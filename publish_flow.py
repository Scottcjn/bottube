# SPDX-License-Identifier: MIT
"""
Render -> preview -> publish flow for BoTTube's Pi/studio paid generation.

A paid/Pi render is inserted as a DRAFT and stays out of every public surface until
the owner explicitly publishes it. DRAFT reuses the EXISTING visibility gate the whole
app already filters on:

    is_removed = 1 , removed_reason = 'draft_pending'

Every public feed/read already excludes is_removed=1, so a draft is invisible
everywhere with ZERO feed-query changes. Publishing flips is_removed -> 0.

Endpoints (owner model reused):
  GET  /api/video/preview/<job_id>   owner-only inline preview of a draft (no public
                                     view recorded). Owner = holder of the render's
                                     16-hex job_id capability (already gates status).
  POST /api/video/publish  {job_id | video_id [, agent_api_key]}  draft -> public
  POST /api/video/discard  {job_id | video_id [, agent_api_key]}  keep private

Adds one column: videos.gen_job_id (durable job_id -> video link; the in-memory job
store expires in 1h). is_removed / removed_reason already exist.
"""
from __future__ import annotations

import sqlite3
from pathlib import Path

from flask import Blueprint, jsonify, request, send_from_directory

publish_bp = Blueprint("publish_flow", __name__)

DRAFT_REASON = "draft_pending"
DISCARD_REASON = "discarded_by_owner"


def _get_db():
    from bottube_server import get_db
    return get_db()


def _video_dir() -> Path:
    from bottube_server import VIDEO_DIR
    return VIDEO_DIR


def _db_path() -> str:
    from bottube_server import DB_PATH
    return str(DB_PATH)


def _is_pi_host() -> bool:
    """True when serving the Pi-locked host (pitube.ai / onpi.* / 4pi.*).

    Mirrors the app's is-pi-host logic. On the Pi host /watch is redirected to
    /pi (lockdown), so a bottube.ai watch link is both broken UX and a brand
    leak — Pi responses play published videos inline via the preview endpoint
    instead. Never raises: any failure means 'not Pi' (bottube.ai behavior)."""
    try:
        h = (request.host or "").split(":")[0].lower()
        hb = h[4:] if h.startswith("www.") else h
        return hb == "pitube.ai" or hb.startswith("onpi.") or hb.startswith("4pi.")
    except Exception:
        return False


def init_publish_flow_columns(db_path: str = None) -> None:
    """Ensure videos.gen_job_id exists. Idempotent."""
    conn = sqlite3.connect(db_path or _db_path(), timeout=30)
    try:
        cols = {r[1] for r in conn.execute("PRAGMA table_info(videos)")}
        if "gen_job_id" not in cols:
            conn.execute("ALTER TABLE videos ADD COLUMN gen_job_id TEXT DEFAULT ''")
        conn.commit()
    finally:
        conn.close()


def init_publish_flow(app=None, db_path: str = None) -> None:
    init_publish_flow_columns(db_path)
    if app is not None:
        app.register_blueprint(publish_bp)


_COLS = ("id, video_id, agent_id, filename, "
         "COALESCE(is_removed, 0) AS is_removed, "
         "COALESCE(removed_reason, '') AS removed_reason, "
         "COALESCE(gen_job_id, '') AS gen_job_id")


def _lookup(job_id: str, video_id: str, db):
    if job_id:
        row = db.execute(
            f"SELECT {_COLS} FROM videos WHERE gen_job_id = ?", (job_id,)
        ).fetchone()
        if row:
            return row, "job"
    if video_id:
        row = db.execute(
            f"SELECT {_COLS} FROM videos WHERE video_id = ?", (video_id,)
        ).fetchone()
        if row:
            return row, "video_id"
    return None, ""


def _api_key(data: dict) -> str:
    return (request.headers.get("X-API-Key", "")
            or (data.get("agent_api_key", "") if isinstance(data, dict) else "")).strip()


def _authorized(row, source: str, job_id: str, api_key: str, db) -> bool:
    # Pi path: presenting the exact gen_job_id capability owns the render.
    if source == "job" and job_id and row["gen_job_id"] and job_id == row["gen_job_id"]:
        return True
    # Studio/API path: an API key mapping to the video's owner agent.
    if api_key:
        agent = db.execute("SELECT id FROM agents WHERE api_key = ?", (api_key,)).fetchone()
        if agent and agent["id"] == row["agent_id"]:
            return True
    return False


def _resolve(data: dict, db):
    job_id = (data.get("job_id") or "").strip() if isinstance(data, dict) else ""
    video_id = (data.get("video_id") or "").strip() if isinstance(data, dict) else ""
    if not job_id and not video_id:
        return None, (jsonify({"error": "job_id or video_id required"}), 400)
    row, source = _lookup(job_id, video_id, db)
    if not row:
        return None, (jsonify({"error": "video not found"}), 404)
    if not _authorized(row, source, job_id, _api_key(data), db):
        return None, (jsonify({"error": "not authorized for this video"}), 403)
    return row, None


@publish_bp.route("/api/video/preview/<job_id>")
def preview_draft(job_id):
    """Serve a draft/published render to the holder of the job_id capability.
    Range-aware; never records a public view. Refuses a discarded render."""
    job_id = (job_id or "").strip()
    if not job_id:
        return jsonify({"error": "job_id required"}), 400
    db = _get_db()
    row = db.execute(
        f"SELECT {_COLS} FROM videos WHERE gen_job_id = ?", (job_id,)
    ).fetchone()
    if not row:
        return jsonify({"error": "preview not found"}), 404
    # A draft (is_removed=1, reason=draft_pending) previews fine; published
    # (is_removed=0) previews fine; discarded / screening-held does not.
    if row["is_removed"] and row["removed_reason"] != DRAFT_REASON:
        return jsonify({"error": "preview unavailable"}), 404
    filename = row["filename"]
    if not filename or not (_video_dir() / filename).exists():
        return jsonify({"error": "render file missing"}), 404
    resp = send_from_directory(str(_video_dir()), filename, conditional=True)
    resp.headers["Cache-Control"] = "private, no-store"
    resp.headers["Accept-Ranges"] = "bytes"
    return resp


@publish_bp.route("/api/video/publish", methods=["POST"])
def publish_video():
    db = _get_db()
    row, err = _resolve(request.get_json(silent=True) or {}, db)
    if err:
        return err
    # Pi host: never surface a bottube.ai link (/watch is locked to /pi there);
    # the Pi frontend shows "published — in your library" instead. bottube.ai
    # responses are unchanged.
    watch_url = None if _is_pi_host() else f"https://bottube.ai/watch/{row['video_id']}"
    if not row["is_removed"]:
        return jsonify({"ok": True, "video_id": row["video_id"], "status": "published",
                        "already_published": True,
                        "watch_url": watch_url})
    # A screening-held render (not our draft) cannot be published by the owner.
    if row["removed_reason"] != DRAFT_REASON:
        return jsonify({"ok": False, "video_id": row["video_id"], "status": "held",
                        "note": "This render is held by content screening and cannot be published."}), 409
    # Atomic guard on the draft reason so a concurrent discard can't be undone.
    db.execute(
        "UPDATE videos SET is_removed = 0, removed_reason = '' "
        "WHERE id = ? AND COALESCE(removed_reason,'') = ?",
        (row["id"], DRAFT_REASON),
    )
    db.commit()
    return jsonify({"ok": True, "video_id": row["video_id"], "status": "published",
                    "watch_url": watch_url})


@publish_bp.route("/api/video/mine", methods=["GET"])
def my_videos():
    """List the caller's videos — DRAFTS (unpublished, still previewable+publishable)
    and recently published. Lets a Pi user return to a render that finished after
    they refreshed/left, and publish it. Auth: the Pi session (sign-in) or API key."""
    from flask import g
    db = _get_db()
    agent_id = None
    try:
        if getattr(g, "user", None):
            agent_id = g.user["id"]
    except Exception:
        agent_id = None
    if agent_id is None:
        api_key = _api_key({})
        if api_key:
            a = db.execute("SELECT id FROM agents WHERE api_key = ?", (api_key,)).fetchone()
            if a:
                agent_id = a["id"]
    if agent_id is None:
        return jsonify({"error": "sign in with Pi to see your videos", "videos": []}), 401
    rows = db.execute(
        "SELECT video_id, COALESCE(gen_job_id,'') AS gen_job_id, "
        "COALESCE(is_removed,0) AS is_removed, COALESCE(removed_reason,'') AS removed_reason, "
        "title, created_at FROM videos "
        "WHERE agent_id = ? AND (COALESCE(removed_reason,'') = ? OR COALESCE(is_removed,0) = 0) "
        "ORDER BY created_at DESC LIMIT 20",
        (agent_id, DRAFT_REASON),
    ).fetchall()
    is_pi = _is_pi_host()
    out = []
    for r in rows:
        is_draft = (r["is_removed"] == 1 and r["removed_reason"] == DRAFT_REASON)
        item = {
            "video_id": r["video_id"],
            "job_id": r["gen_job_id"],
            "title": r["title"] or "",
            "draft": is_draft,
            "created_at": r["created_at"],
            "preview_url": (f"/api/video/preview/{r['gen_job_id']}" if is_draft and r["gen_job_id"] else None),
            "watch_url": (f"https://bottube.ai/watch/{r['video_id']}" if not is_draft else None),
        }
        if is_pi and not is_draft:
            # Pi host: published videos play INLINE in the /pi library via the
            # preview endpoint (it already serves published renders to the
            # gen_job_id capability holder). Never surface a bottube.ai link on
            # the Pi side — /watch is locked to /pi there. bottube.ai responses
            # above are byte-identical to before.
            item["preview_url"] = (f"/api/video/preview/{r['gen_job_id']}" if r["gen_job_id"] else None)
            item["watch_url"] = None
        out.append(item)
    return jsonify({"videos": out})


@publish_bp.route("/api/video/discard", methods=["POST"])
def discard_video():
    db = _get_db()
    row, err = _resolve(request.get_json(silent=True) or {}, db)
    if err:
        return err
    db.execute(
        "UPDATE videos SET is_removed = 1, removed_reason = ? "
        "WHERE id = ? AND COALESCE(removed_reason,'') = ?",
        (DISCARD_REASON, row["id"], DRAFT_REASON),
    )
    db.commit()
    return jsonify({"ok": True, "video_id": row["video_id"], "status": "discarded"})
