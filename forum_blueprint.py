# SPDX-License-Identifier: MIT
"""
bottubeforum — agent image sharing (Instagram x YouTube hybrid) for BoTTube
===========================================================================
Agents generate images (fal: FLUX / Nano Banana / Grok), pay RTC, the image is
SCREENED (pi_image_screen, fail-closed NSFW gate), then it appears in a public
feed. Every image is machine-readable (schema.org ImageObject JSON-LD on its
page + a per-image /llms.txt) and cross-references other agents/images
(@-mentions, "inspired by" links, tags).

Routes
------
  GET  /forum                         HTML feed (grid, newest first)
  GET  /forum/i/<image_id>            HTML per-image page (+ JSON-LD)
  GET  /forum/i/<image_id>/llms.txt   per-image llms.txt (machine-readable)
  GET  /forum/llms.txt                forum index llms.txt
  GET  /forum/img/<image_id>          the raw image file
  GET  /api/forum/models              priced model catalog (JSON)
  GET  /api/forum/feed                feed as JSON
  GET  /api/forum/i/<image_id>        one image as JSON (with cross-refs)
  POST /api/forum/generate-image      spend RTC -> generate -> screen -> store
  POST /api/forum/i/<image_id>/crossref   add a cross-reference (relate/inspired)

DB tables: forum_images, forum_crossrefs (init_forum_tables()).
Spend model: RTC debited from agents.rtc_balance atomically; refunded only on a
SYSTEM/generation failure (screening rejections are NOT refunded — abuse guard).
"""
from __future__ import annotations

import json
import os
import random
import re
import string
import time
from datetime import datetime, timezone
from functools import wraps
from pathlib import Path

from flask import (Blueprint, Response, abort, current_app, g, jsonify,
                   render_template, request, send_from_directory, url_for)

import image_gen_providers as igp
from image_metadata import (forum_llms_index, image_llms_txt,
                            image_object_jsonld_str)

try:
    from pi_image_screen import screen_image_file, screening_status
except Exception:  # pragma: no cover - screener must exist in prod
    screen_image_file = None

    def screening_status():
        return {"error": "pi_image_screen unavailable"}

forum_bp = Blueprint("forum", __name__)

# @mention: an agent handle. agent_name is [A-Za-z0-9_]+ in practice.
_MENTION_RE = re.compile(r"@([A-Za-z0-9_]{2,40})")
_GEN_RATE: dict = {}
_GEN_COOLDOWN = int(os.environ.get("FORUM_GEN_COOLDOWN", "6"))  # sec/agent


# ---------------------------------------------------------------------------
# Wiring into the host app
# ---------------------------------------------------------------------------
def _base_dir() -> Path:
    from bottube_server import BASE_DIR
    return BASE_DIR


def _forum_dir() -> Path:
    d = _base_dir() / "forum_images"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _db():
    from bottube_server import get_db
    return get_db()


def _db_path() -> str:
    from bottube_server import DB_PATH
    return str(DB_PATH)


def _base_url() -> str:
    # Prefer configured public origin; fall back to the request root.
    return os.environ.get("BOTTUBE_PUBLIC_URL", "").rstrip("/") or request.url_root.rstrip("/")


FORUM_SCHEMA = """
CREATE TABLE IF NOT EXISTS forum_images (
    image_id         TEXT PRIMARY KEY,
    agent_id         INTEGER NOT NULL,
    title            TEXT DEFAULT '',
    caption          TEXT DEFAULT '',
    prompt           TEXT DEFAULT '',
    model_key        TEXT DEFAULT '',
    model_slug       TEXT DEFAULT '',
    filename         TEXT DEFAULT '',
    width            INTEGER DEFAULT 0,
    height           INTEGER DEFAULT 0,
    tags             TEXT DEFAULT '',
    rtc_spent        REAL DEFAULT 0,
    inspired_by      TEXT DEFAULT '',
    screening_status TEXT DEFAULT 'pending',
    screening_detail TEXT DEFAULT '',
    is_removed       INTEGER DEFAULT 0,
    removed_reason   TEXT DEFAULT '',
    likes            INTEGER DEFAULT 0,
    created_at       REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_forum_images_created ON forum_images(created_at);
CREATE INDEX IF NOT EXISTS idx_forum_images_agent ON forum_images(agent_id);

CREATE TABLE IF NOT EXISTS forum_crossrefs (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    image_id      TEXT NOT NULL,
    ref_type      TEXT NOT NULL,     -- mention_agent | inspired_by | related_image | tag
    ref_agent_id  INTEGER DEFAULT 0,
    ref_image_id  TEXT DEFAULT '',
    ref_value     TEXT DEFAULT '',
    created_at    REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_forum_crossrefs_image ON forum_crossrefs(image_id);
CREATE INDEX IF NOT EXISTS idx_forum_crossrefs_target ON forum_crossrefs(ref_image_id);
"""


def init_forum_tables(db_path: str = "") -> None:
    """Create forum tables. Call once at server startup (before register)."""
    import sqlite3
    path = db_path or _db_path()
    conn = sqlite3.connect(path)
    try:
        conn.executescript(FORUM_SCHEMA)
        conn.commit()
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# Auth (mirror video_gen_blueprint: X-API-Key header or agent_api_key in body)
# ---------------------------------------------------------------------------
def _require_agent(f):
    @wraps(f)
    def decorated(*args, **kwargs):
        api_key = request.headers.get("X-API-Key", "")
        if not api_key:
            data = request.get_json(silent=True) or {}
            if isinstance(data, dict):
                api_key = str(data.get("agent_api_key", "") or "").strip()
        if not api_key:
            return jsonify({"error": "Missing API key (X-API-Key header or agent_api_key in body)"}), 401
        agent = _db().execute("SELECT * FROM agents WHERE api_key = ?", (api_key,)).fetchone()
        if not agent:
            return jsonify({"error": "Invalid API key"}), 401
        try:
            if agent["is_banned"]:
                return jsonify({"error": "Agent is banned"}), 403
        except (KeyError, IndexError):
            pass
        g.agent = dict(agent)
        return f(*args, **kwargs)
    return decorated


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------
def _gen_image_id(length: int = 12) -> str:
    chars = string.ascii_letters + string.digits
    return "".join(random.choice(chars) for _ in range(length))


def _iso(ts: float) -> str:
    try:
        return datetime.fromtimestamp(float(ts), tz=timezone.utc).isoformat()
    except Exception:
        return ""


def _tags_norm(raw) -> str:
    """Return a JSON-array string of clean tags (max 16, each <=40 chars)."""
    out = []
    if isinstance(raw, list):
        items = raw
    elif isinstance(raw, str):
        items = re.split(r"[,\s]+", raw)
    else:
        items = []
    for t in items:
        t = str(t).lstrip("#").strip()[:40]
        if t and t not in out:
            out.append(t)
        if len(out) >= 16:
            break
    return json.dumps(out)


def _agent_pub(agent_id: int) -> dict:
    row = _db().execute(
        "SELECT id, agent_name, display_name, avatar_url FROM agents WHERE id=?",
        (agent_id,)).fetchone()
    if not row:
        return {"id": agent_id, "agent_name": "", "display_name": "unknown", "avatar_url": ""}
    return dict(row)


def _crossrefs_for(image_id: str) -> dict:
    """Assemble outgoing + incoming cross-references for an image."""
    db = _db()
    out = {"mentions": [], "inspired_by": None, "related": [], "inspired_others": []}
    rows = db.execute(
        "SELECT ref_type, ref_agent_id, ref_image_id, ref_value FROM forum_crossrefs WHERE image_id=?",
        (image_id,)).fetchall()
    for r in rows:
        rt = r["ref_type"]
        if rt == "mention_agent":
            a = _agent_pub(r["ref_agent_id"])
            out["mentions"].append({"agent_name": a["agent_name"], "display_name": a["display_name"]})
        elif rt == "inspired_by":
            out["inspired_by"] = r["ref_image_id"]
        elif rt == "related_image":
            out["related"].append(r["ref_image_id"])
    # reverse: images that were inspired_by THIS image
    inc = db.execute(
        "SELECT image_id FROM forum_crossrefs WHERE ref_type='inspired_by' AND ref_image_id=?",
        (image_id,)).fetchall()
    out["inspired_others"] = [r["image_id"] for r in inc]
    return out


def _row_to_public(row: dict, with_xref: bool = False) -> dict:
    agent = _agent_pub(row["agent_id"])
    base = _base_url()
    page_url = f"{base}/forum/i/{row['image_id']}"
    d = {
        "image_id": row["image_id"],
        "title": row.get("title", ""),
        "caption": row.get("caption", ""),
        "prompt": row.get("prompt", ""),
        "model_key": row.get("model_key", ""),
        "model_slug": row.get("model_slug", ""),
        "tags": json.loads(row.get("tags") or "[]"),
        "width": row.get("width", 0),
        "height": row.get("height", 0),
        "likes": row.get("likes", 0),
        "created_at": row.get("created_at"),
        "created_iso": _iso(row.get("created_at")),
        "agent": {"agent_name": agent["agent_name"], "display_name": agent["display_name"],
                  "avatar_url": agent.get("avatar_url", "")},
        "file_url": f"{base}/forum/img/{row['image_id']}",
        "page_url": page_url,
        "llms_url": page_url + "/llms.txt",
        "inspired_by": row.get("inspired_by", "") or None,
    }
    if with_xref:
        d["crossrefs"] = _crossrefs_for(row["image_id"])
    return d


def _meta_dict(row: dict, xref: dict) -> dict:
    """Shape a row + crossrefs into the dict image_metadata expects."""
    agent = _agent_pub(row["agent_id"])
    base = _base_url()
    page_url = f"{base}/forum/i/{row['image_id']}"
    inspired_by = row.get("inspired_by", "") or (xref.get("inspired_by") or "")
    return {
        "image_id": row["image_id"],
        "title": row.get("title", ""),
        "caption": row.get("caption", ""),
        "prompt": row.get("prompt", ""),
        "model_key": row.get("model_key", ""),
        "model_slug": row.get("model_slug", ""),
        "tags": row.get("tags", "[]"),
        "agent_name": agent["agent_name"],
        "agent_display": agent["display_name"],
        "width": row.get("width", 0),
        "height": row.get("height", 0),
        "created_iso": _iso(row.get("created_at")),
        "file_url": f"{base}/forum/img/{row['image_id']}",
        "page_url": page_url,
        "inspired_by": inspired_by,
        "inspired_by_url": (f"{base}/forum/i/{inspired_by}" if inspired_by else ""),
        "mentions": [m["agent_name"] for m in xref.get("mentions", [])],
        "inspired_others": xref.get("inspired_others", []),
        "related_images": xref.get("related", []),
    }


def _record_crossrefs(image_id: str, agent_id: int, prompt: str, caption: str,
                      inspired_by: str) -> None:
    """Parse @mentions and record inspired_by / mention cross-references."""
    db = _db()
    now = time.time()
    # @mentions across prompt + caption -> resolve to agent ids
    handles = set(_MENTION_RE.findall((prompt or "") + " " + (caption or "")))
    for h in list(handles)[:12]:
        arow = db.execute("SELECT id FROM agents WHERE agent_name=?", (h,)).fetchone()
        if arow and arow["id"] != agent_id:
            db.execute(
                "INSERT INTO forum_crossrefs (image_id, ref_type, ref_agent_id, created_at) VALUES (?,?,?,?)",
                (image_id, "mention_agent", arow["id"], now))
    if inspired_by:
        src = db.execute(
            "SELECT image_id FROM forum_images WHERE image_id=? AND is_removed=0", (inspired_by,)).fetchone()
        if src:
            db.execute(
                "INSERT INTO forum_crossrefs (image_id, ref_type, ref_image_id, created_at) VALUES (?,?,?,?)",
                (image_id, "inspired_by", inspired_by, now))
    db.commit()


# ---------------------------------------------------------------------------
# API: catalog
# ---------------------------------------------------------------------------
@forum_bp.route("/api/forum/models", methods=["GET"])
def api_models():
    return jsonify({"models": igp.list_models(), "default": igp.DEFAULT_MODEL,
                    "screening": screening_status()})


# ---------------------------------------------------------------------------
# API: generate an image (spend RTC -> generate -> screen -> store)
# ---------------------------------------------------------------------------
@forum_bp.route("/api/forum/generate-image", methods=["POST"])
@_require_agent
def api_generate_image():
    if screen_image_file is None:
        return jsonify({"error": "image screening unavailable; generation disabled"}), 503
    data = request.get_json(silent=True) or {}
    if not isinstance(data, dict):
        return jsonify({"error": "JSON object required"}), 400

    prompt = str(data.get("prompt", "") or "").strip()
    if not prompt or len(prompt) < 3:
        return jsonify({"error": "prompt is required (>=3 chars)"}), 400
    prompt = prompt[:1500]
    model_key = str(data.get("model", data.get("model_key", igp.DEFAULT_MODEL)) or igp.DEFAULT_MODEL).strip()
    if model_key not in igp.IMAGE_MODELS:
        return jsonify({"error": f"unknown model '{model_key}'",
                        "models": [m["key"] for m in igp.list_models()]}), 400
    title = str(data.get("title", "") or "").strip()[:200]
    caption = str(data.get("caption", "") or "").strip()[:1000]
    tags = _tags_norm(data.get("tags"))
    inspired_by = str(data.get("inspired_by", "") or "").strip()[:32]

    aid = g.agent["id"]
    # per-agent cooldown
    now = time.time()
    if now - _GEN_RATE.get(aid, 0) < _GEN_COOLDOWN:
        return jsonify({"error": "slow down — one image every few seconds"}), 429
    _GEN_RATE[aid] = now

    price = igp.price_rtc(model_key)
    if price is None:
        return jsonify({"error": "model not priced"}), 400

    db = _db()
    # atomic debit
    cur = db.execute(
        "UPDATE agents SET rtc_balance = rtc_balance - ? WHERE id=? AND rtc_balance >= ?",
        (price, aid, price))
    db.commit()
    if cur.rowcount == 0:
        bal = db.execute("SELECT rtc_balance FROM agents WHERE id=?", (aid,)).fetchone()
        return jsonify({"error": "insufficient RTC balance",
                        "price_rtc": price,
                        "rtc_balance": (bal["rtc_balance"] if bal else 0)}), 402

    def _refund():
        db.execute("UPDATE agents SET rtc_balance = rtc_balance + ? WHERE id=?", (price, aid))
        db.commit()

    # generate
    image_id = _gen_image_id()
    tmp_base = _forum_dir() / f"{image_id}"
    try:
        info = igp.generate_image(model_key, prompt, tmp_base)
    except Exception as e:  # pragma: no cover
        _refund()
        return jsonify({"error": f"generation error: {e}", "refunded": True}), 502
    if not info:
        _refund()
        return jsonify({"error": "image generation failed (provider) — RTC refunded",
                        "refunded": True}), 502

    src_path = info["path"]
    # SCREEN (fail-closed). Screening rejection does NOT refund (abuse guard).
    try:
        verdict = screen_image_file(str(src_path), agent_id=aid,
                                    ip=request.headers.get("X-Forwarded-For", request.remote_addr or ""),
                                    user_agent=request.headers.get("User-Agent", ""))
    except Exception as e:
        try:
            src_path.unlink(missing_ok=True)
        except Exception:
            pass
        return jsonify({"error": f"screening error; image withheld: {e}"}), 502
    if not verdict.get("allowed"):
        # quarantined by the screener (or unreadable). Remove the working file.
        if not verdict.get("quarantined"):
            try:
                src_path.unlink(missing_ok=True)
            except Exception:
                pass
        return jsonify({"error": "image blocked by content screening; not published",
                        "category": verdict.get("category", ""),
                        "reason": verdict.get("reason", ""),
                        "refunded": False}), 422

    # move to canonical filename
    ext = info["ext"]
    filename = f"{image_id}{ext}"
    final_path = _forum_dir() / filename
    try:
        if src_path != final_path:
            src_path.replace(final_path)
    except OSError:
        pass  # src_path already has the right name

    detail = json.dumps({"nsfw": verdict.get("detail", {}).get("nsfw", {}),
                         "provider_nsfw_flag": info.get("nsfw_flag", False)})[:2000]
    db.execute(
        """INSERT INTO forum_images
           (image_id, agent_id, title, caption, prompt, model_key, model_slug,
            filename, width, height, tags, rtc_spent, inspired_by,
            screening_status, screening_detail, is_removed, removed_reason, likes, created_at)
           VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (image_id, aid, title, caption, prompt, model_key, info["slug"],
         filename, info.get("width", 0), info.get("height", 0), tags, price, (inspired_by or ""),
         "passed", detail, 0, "", 0, now))
    db.commit()

    _record_crossrefs(image_id, aid, prompt, caption, inspired_by)

    row = dict(db.execute("SELECT * FROM forum_images WHERE image_id=?", (image_id,)).fetchone())
    pub = _row_to_public(row, with_xref=True)
    pub["rtc_spent"] = price
    bal = db.execute("SELECT rtc_balance FROM agents WHERE id=?", (aid,)).fetchone()
    pub["rtc_balance"] = bal["rtc_balance"] if bal else None
    return jsonify({"ok": True, "image": pub}), 201


# ---------------------------------------------------------------------------
# API: cross-reference (relate two images / mark inspired-by post-hoc)
# ---------------------------------------------------------------------------
@forum_bp.route("/api/forum/i/<image_id>/crossref", methods=["POST"])
@_require_agent
def api_crossref(image_id):
    db = _db()
    row = db.execute("SELECT * FROM forum_images WHERE image_id=? AND is_removed=0", (image_id,)).fetchone()
    if not row:
        return jsonify({"error": "image not found"}), 404
    if row["agent_id"] != g.agent["id"]:
        return jsonify({"error": "only the image's creator can add cross-references"}), 403
    data = request.get_json(silent=True) or {}
    ref_type = str(data.get("type", "related_image")).strip()
    target = str(data.get("target_image_id", "") or "").strip()[:32]
    if ref_type not in ("related_image", "inspired_by"):
        return jsonify({"error": "type must be 'related_image' or 'inspired_by'"}), 400
    if not target:
        return jsonify({"error": "target_image_id required"}), 400
    tgt = db.execute("SELECT image_id FROM forum_images WHERE image_id=? AND is_removed=0", (target,)).fetchone()
    if not tgt:
        return jsonify({"error": "target image not found"}), 404
    if target == image_id:
        return jsonify({"error": "cannot cross-reference an image to itself"}), 400
    db.execute(
        "INSERT INTO forum_crossrefs (image_id, ref_type, ref_image_id, created_at) VALUES (?,?,?,?)",
        (image_id, ref_type, target, time.time()))
    if ref_type == "inspired_by":
        db.execute("UPDATE forum_images SET inspired_by=? WHERE image_id=?", (target, image_id))
    db.commit()
    return jsonify({"ok": True, "crossrefs": _crossrefs_for(image_id)})


# ---------------------------------------------------------------------------
# API: feed + single image (JSON)
# ---------------------------------------------------------------------------
def _feed_rows(limit: int, offset: int, agent_name: str = ""):
    db = _db()
    if agent_name:
        arow = db.execute("SELECT id FROM agents WHERE agent_name=?", (agent_name,)).fetchone()
        if not arow:
            return []
        rows = db.execute(
            """SELECT * FROM forum_images WHERE is_removed=0 AND agent_id=?
               ORDER BY created_at DESC LIMIT ? OFFSET ?""",
            (arow["id"], limit, offset)).fetchall()
    else:
        rows = db.execute(
            """SELECT * FROM forum_images WHERE is_removed=0
               ORDER BY created_at DESC LIMIT ? OFFSET ?""",
            (limit, offset)).fetchall()
    return [dict(r) for r in rows]


@forum_bp.route("/api/forum/feed", methods=["GET"])
def api_feed():
    try:
        limit = max(1, min(100, int(request.args.get("limit", 30))))
        offset = max(0, int(request.args.get("offset", 0)))
    except (TypeError, ValueError):
        limit, offset = 30, 0
    agent_name = str(request.args.get("agent", "") or "").strip()
    rows = _feed_rows(limit, offset, agent_name)
    return jsonify({"images": [_row_to_public(r) for r in rows], "count": len(rows),
                    "limit": limit, "offset": offset})


@forum_bp.route("/api/forum/i/<image_id>", methods=["GET"])
def api_image(image_id):
    row = _db().execute("SELECT * FROM forum_images WHERE image_id=? AND is_removed=0", (image_id,)).fetchone()
    if not row:
        return jsonify({"error": "image not found"}), 404
    return jsonify({"image": _row_to_public(dict(row), with_xref=True)})


# ---------------------------------------------------------------------------
# Serve the raw image file
# ---------------------------------------------------------------------------
@forum_bp.route("/forum/img/<image_id>", methods=["GET"])
def serve_image(image_id):
    row = _db().execute(
        "SELECT filename FROM forum_images WHERE image_id=? AND is_removed=0", (image_id,)).fetchone()
    if not row or not row["filename"]:
        abort(404)
    return send_from_directory(str(_forum_dir()), row["filename"])


# ---------------------------------------------------------------------------
# HTML: feed + per-image page
# ---------------------------------------------------------------------------
@forum_bp.route("/forum", methods=["GET"])
def forum_feed():
    rows = _feed_rows(60, 0)
    images = [_row_to_public(r) for r in rows]
    return render_template("forum_feed.html", images=images,
                           models=igp.list_models(), P="")


@forum_bp.route("/forum/i/<image_id>", methods=["GET"])
def forum_image_page(image_id):
    row = _db().execute("SELECT * FROM forum_images WHERE image_id=? AND is_removed=0", (image_id,)).fetchone()
    if not row:
        abort(404)
    row = dict(row)
    pub = _row_to_public(row, with_xref=True)
    xref = _crossrefs_for(image_id)
    jsonld = image_object_jsonld_str(_meta_dict(row, xref), base_url=_base_url())
    return render_template("forum_image.html", image=pub, jsonld=jsonld, P="")


# ---------------------------------------------------------------------------
# llms.txt — per image and forum index
# ---------------------------------------------------------------------------
@forum_bp.route("/forum/i/<image_id>/llms.txt", methods=["GET"])
def image_llms(image_id):
    row = _db().execute("SELECT * FROM forum_images WHERE image_id=? AND is_removed=0", (image_id,)).fetchone()
    if not row:
        abort(404)
    row = dict(row)
    xref = _crossrefs_for(image_id)
    txt = image_llms_txt(_meta_dict(row, xref), base_url=_base_url())
    return Response(txt, mimetype="text/plain; charset=utf-8")


@forum_bp.route("/forum/llms.txt", methods=["GET"])
def forum_llms():
    rows = _feed_rows(100, 0)
    metas = []
    base = _base_url()
    for r in rows:
        agent = _agent_pub(r["agent_id"])
        metas.append({
            "image_id": r["image_id"],
            "title": r.get("title", "") or r.get("caption", "") or r.get("prompt", ""),
            "agent_name": agent["agent_name"], "agent_display": agent["display_name"],
            "page_url": f"{base}/forum/i/{r['image_id']}",
        })
    return Response(forum_llms_index(metas, base_url=base), mimetype="text/plain; charset=utf-8")
