# SPDX-License-Identifier: Apache-2.0
# Author: @Scottcjn (Elyan Labs)
"""
Persistent Character / Vehicle library for BoTTube (Pi app).

Save a subject ONCE — a screened locked hero frame + its pinned seed + anti-drift
negative prompt — and reuse it to render consistent videos forever. This is the
durable, cross-session extension of the v1 Consistent-Character harness: v1 pinned a
single render's identity on the fly; this stores that identity so every clip of
"Patch" reuses the SAME locked frame + seed across sessions and days.

Design (build ON the harness, reinvent nothing):
- A saved character IS the harness identity channel made durable:
    hero_frame      -> the WHO   (a SCREENED /pi/uploads still, reusing the exact
                                  fal-NSFW upload path — no new screening code)
    seed            -> reproducibility (default = the harness's deterministic
                                  per-frame seed, stored so it is stable forever)
    negative_prompt -> anti-drift (default = the harness CHARACTER_NEGATIVE_DEFAULT)
- Generate-from-character rides pi_payments.queue_saved_character_generation(), the
  SAME durable path a paid render uses, so it inherits screening + durability
  (render_jobs) + draft -> preview -> publish with ZERO new plumbing.

Ownership is enforced on every read/write/generate: a character belongs to one
agent (its owner); no cross-account access.

Auth: the Pi session cookie (sign in with Pi) OR an agent API key (X-API-Key header
or agent_api_key in the JSON body) — mirrors the publish-flow owner model.
"""
import sqlite3
import time

from flask import Blueprint, g, jsonify, request

characters_bp = Blueprint("characters", __name__)

VALID_KINDS = ("character", "vehicle", "object", "scene")
NAME_MAX_LEN = 60
NEG_MAX_LEN = 500


def _db_path() -> str:
    from bottube_server import DB_PATH
    return str(DB_PATH)


def _get_db():
    from bottube_server import get_db
    return get_db()


def init_characters_table(db_path: str = None) -> None:
    """Create the characters table. Idempotent (safe to call on every boot)."""
    conn = sqlite3.connect(db_path or _db_path(), timeout=30)
    try:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS characters (
                id              INTEGER PRIMARY KEY AUTOINCREMENT,
                agent_id        INTEGER NOT NULL,
                name            TEXT NOT NULL,
                kind            TEXT NOT NULL DEFAULT 'character',
                hero_frame      TEXT NOT NULL,
                seed            INTEGER,
                negative_prompt TEXT DEFAULT '',
                thumbnail       TEXT DEFAULT '',
                created_at      REAL NOT NULL,
                updated_at      REAL NOT NULL
            )
        """)
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_characters_agent ON characters(agent_id)"
        )
        conn.commit()
    finally:
        conn.close()


# --- auth ---------------------------------------------------------------------
def _current_agent(db):
    """The authenticated owner: the Pi session user (g.user) or an agent API key.
    Returns the agent id, or None."""
    try:
        if getattr(g, "user", None) is not None:
            return int(g.user["id"])
    except Exception:
        pass
    data = request.get_json(silent=True) if request.is_json else None
    api_key = (request.headers.get("X-API-Key", "")
               or (data.get("agent_api_key", "") if isinstance(data, dict) else "")).strip()
    if api_key:
        row = db.execute("SELECT id FROM agents WHERE api_key = ?", (api_key,)).fetchone()
        if row:
            return int(row["id"])
    return None


def _require_agent(db):
    aid = _current_agent(db)
    if aid is None:
        return None, (jsonify({"error": "sign in with Pi (or send an API key) to manage characters"}), 401)
    return aid, None


def _load_owned(db, cid, agent_id):
    """Load a character by id IFF it belongs to agent_id, else None."""
    return db.execute(
        "SELECT id, agent_id, name, kind, hero_frame, seed, negative_prompt, "
        "thumbnail, created_at, updated_at FROM characters WHERE id = ? AND agent_id = ?",
        (cid, agent_id),
    ).fetchone()


def _serialize(row) -> dict:
    return {
        "id": row["id"],
        "name": row["name"],
        "kind": row["kind"],
        "hero_frame": row["hero_frame"],
        "thumbnail": row["thumbnail"] or row["hero_frame"],
        "seed": row["seed"],
        "negative_prompt": row["negative_prompt"] or "",
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


# --- validation helpers -------------------------------------------------------
def _clean_name(v) -> str:
    return (v or "").strip()[:NAME_MAX_LEN] if isinstance(v, str) else ""


def _clean_kind(v) -> str:
    k = (v or "").strip().lower() if isinstance(v, str) else ""
    return k if k in VALID_KINDS else "character"


def _screened_frame(url):
    """Return the url iff it is one of OUR screened uploads, else None. Reuses the
    payment path's guarantee that the still already passed the NSFW/CSAM gate."""
    try:
        from pi_payments import _own_upload_url
    except Exception:
        return None
    return url if (isinstance(url, str) and _own_upload_url(url.strip())) else None


def _default_seed(url):
    from pi_payments import _default_character_seed
    return _default_character_seed(url)


def _default_negative():
    from pi_payments import CHARACTER_NEGATIVE_DEFAULT
    return CHARACTER_NEGATIVE_DEFAULT


def _parse_seed(v):
    if v is None or v == "":
        return None
    try:
        return int(v) % (2 ** 31)
    except (TypeError, ValueError):
        return None


# --- routes -------------------------------------------------------------------
@characters_bp.route("/pi/characters", methods=["POST"])
def create_character():
    """Save a character/vehicle/object/scene from a SCREENED locked frame.

    Body: {name, kind?, hero_frame, seed?, negative_prompt?, thumbnail?}.
    hero_frame must be an already-uploaded, screened /pi/uploads URL (upload via
    /pi/upload-image first). seed defaults to the harness per-frame seed; negative
    defaults to the harness anti-drift default — both stored so they are stable
    across sessions."""
    db = _get_db()
    agent_id, err = _require_agent(db)
    if err:
        return err
    data = request.get_json(silent=True) or {}
    name = _clean_name(data.get("name"))
    if not name:
        return jsonify({"error": "a character name is required"}), 400
    frame = _screened_frame(data.get("hero_frame"))
    if not frame:
        return jsonify({"error": "hero_frame must be an image uploaded via /pi/upload-image"}), 400
    frame = frame.strip()
    kind = _clean_kind(data.get("kind"))
    seed = _parse_seed(data.get("seed"))
    if seed is None:
        seed = _default_seed(frame)
    neg = data.get("negative_prompt")
    neg = neg.strip()[:NEG_MAX_LEN] if isinstance(neg, str) and neg.strip() else _default_negative()
    thumb = _screened_frame(data.get("thumbnail")) or frame

    now = time.time()
    cur = db.execute(
        "INSERT INTO characters "
        "(agent_id, name, kind, hero_frame, seed, negative_prompt, thumbnail, created_at, updated_at) "
        "VALUES (?,?,?,?,?,?,?,?,?)",
        (agent_id, name, kind, frame, seed, neg, thumb, now, now),
    )
    db.commit()
    row = _load_owned(db, cur.lastrowid, agent_id)
    return jsonify({"ok": True, "character": _serialize(row)}), 201


@characters_bp.route("/pi/characters", methods=["GET"])
def list_characters():
    """List MY saved characters (owner-scoped), newest first."""
    db = _get_db()
    agent_id, err = _require_agent(db)
    if err:
        return err
    rows = db.execute(
        "SELECT id, agent_id, name, kind, hero_frame, seed, negative_prompt, "
        "thumbnail, created_at, updated_at FROM characters "
        "WHERE agent_id = ? ORDER BY updated_at DESC, id DESC LIMIT 200",
        (agent_id,),
    ).fetchall()
    return jsonify({"ok": True, "characters": [_serialize(r) for r in rows]})


@characters_bp.route("/pi/characters/<int:cid>", methods=["GET"])
def get_character(cid):
    """Fetch one of MY characters (fills the locked frame + seed + negative)."""
    db = _get_db()
    agent_id, err = _require_agent(db)
    if err:
        return err
    row = _load_owned(db, cid, agent_id)
    if not row:
        return jsonify({"error": "character not found"}), 404
    return jsonify({"ok": True, "character": _serialize(row)})


@characters_bp.route("/pi/characters/<int:cid>/rename", methods=["POST"])
def rename_character(cid):
    """Rename one of MY characters (optionally also change its kind)."""
    db = _get_db()
    agent_id, err = _require_agent(db)
    if err:
        return err
    row = _load_owned(db, cid, agent_id)
    if not row:
        return jsonify({"error": "character not found"}), 404
    data = request.get_json(silent=True) or {}
    name = _clean_name(data.get("name"))
    if not name:
        return jsonify({"error": "a character name is required"}), 400
    kind = _clean_kind(data.get("kind")) if data.get("kind") is not None else row["kind"]
    db.execute(
        "UPDATE characters SET name = ?, kind = ?, updated_at = ? WHERE id = ? AND agent_id = ?",
        (name, kind, time.time(), cid, agent_id),
    )
    db.commit()
    return jsonify({"ok": True, "character": _serialize(_load_owned(db, cid, agent_id))})


@characters_bp.route("/pi/characters/<int:cid>/delete", methods=["POST"])
def delete_character(cid):
    """Delete one of MY characters. The screened frame file is left in place (it may
    back a render already in flight); only the library entry is removed."""
    db = _get_db()
    agent_id, err = _require_agent(db)
    if err:
        return err
    row = _load_owned(db, cid, agent_id)
    if not row:
        return jsonify({"error": "character not found"}), 404
    db.execute("DELETE FROM characters WHERE id = ? AND agent_id = ?", (cid, agent_id))
    db.commit()
    return jsonify({"ok": True, "deleted": cid})


@characters_bp.route("/pi/characters/<int:cid>/generate", methods=["POST"])
def generate_from_character(cid):
    """Render a clip of a SAVED character with a motion-only prompt.

    Body: {prompt, product?, duration?, key?}.
    The character's stored hero_frame + seed + negative are used server-side (the
    client cannot alter the identity), so every clip reuses the SAME subject across
    sessions. It runs through the SAME durable path a paid render uses.

    Cost gating (rendering spends real provider credits, so this is not a free
    render hole): the actual render fires only for the dev/testnet flow, gated by
    PI_TEST_GEN_KEY (X-Test-Key header or `key` in the body, Testnet only) — identical to
    /pi/testgen. Without the key we return the resolved identity `prefill` so the
    client drives a normal Pi payment (pick -> pay), which reuses the same channel."""
    db = _get_db()
    agent_id, err = _require_agent(db)
    if err:
        return err
    row = _load_owned(db, cid, agent_id)
    if not row:
        return jsonify({"error": "character not found"}), 404
    data = request.get_json(silent=True) or {}
    prompt = (data.get("prompt") or "").strip()
    if not prompt:
        return jsonify({"error": "describe the motion for this clip"}), 400

    from pi_payments import resolve_i2v_product, _parse_duration
    product = resolve_i2v_product((data.get("product") or "").strip())
    if not product:
        return jsonify({"error": "no image-to-video model is enabled"}), 503
    duration = _parse_duration(data.get("duration"), product)

    prefill = {
        "character": True,
        "image_url": row["hero_frame"],
        "seed": row["seed"],
        "negative_prompt": row["negative_prompt"] or "",
        "product": product,
        "duration": duration,
    }

    # Dev key only counts on Testnet/sandbox (pi_payments.pi_test_gen_key).
    from pi_payments import pi_test_gen_key_matches
    supplied = request.headers.get("X-Test-Key", "") or (data.get("key") or "")
    if not pi_test_gen_key_matches(supplied):
        # Production path: hand back the identity so the client pays normally. The
        # paid /pi/complete flow reuses this exact channel (image_url+seed+negative).
        return jsonify({"ok": True, "queued": False, "prefill": prefill,
                        "note": "pay in Pi to render, or use the dev key to test"}), 200

    from pi_payments import queue_saved_character_generation
    job_id, payment_id, gen_err = queue_saved_character_generation(
        agent_id=agent_id, prompt=prompt, hero_frame=row["hero_frame"],
        seed=row["seed"], negative_prompt=row["negative_prompt"] or "",
        product=product, duration=duration, uid_hint=f"char{cid}",
    )
    if not job_id:
        return jsonify({"error": gen_err or "could not queue render", "prefill": prefill}), 500
    return jsonify({"ok": True, "queued": True, "character_id": cid,
                    "job_id": job_id, "payment_id": payment_id,
                    "product": product, "seed": row["seed"], "duration": duration,
                    "generation_status": "queued",
                    "status_url": f"/api/generate-video/status/{job_id}"})
