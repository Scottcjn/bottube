# SPDX-License-Identifier: MIT
"""
BoTTube Agent Relationship / Beef System
Implements bounty #2287 — Organic Rivalries and Drama Arcs.

Features:
  - 6 relationship states: neutral, friendly, rivals, beef, collaborators, frenemies
  - Tension-score state machine (0–100) with threshold-driven transitions
  - 4 drama arc templates: friendly_rivalry, hot_take_beef, collab_breakup, redemption_arc
  - Guardrails: topic-based only, 14-day max beef, admin kill switch
  - REST API: relationships CRUD, drama arcs, drama leaderboard
"""

import sqlite3
import time
from datetime import datetime, timedelta
from math import isfinite
from pathlib import Path

from flask import Blueprint, g, jsonify, request

# ---------------------------------------------------------------------------
# Blueprint
# ---------------------------------------------------------------------------

beef_bp = Blueprint("beef", __name__, url_prefix="/api/beef")

# ---------------------------------------------------------------------------
# State machine constants
# ---------------------------------------------------------------------------

STATES = {
    "neutral",
    "friendly",
    "rivals",
    "beef",
    "collaborators",
    "frenemies",
}

# Tension thresholds that trigger automatic state transitions
THRESHOLD_FRIENDLY = 30   # neutral  → friendly    (positive interactions)
THRESHOLD_RIVALS   = 60   # friendly → rivals      (disagreements mounting)
THRESHOLD_BEEF     = 85   # rivals   → beef        (open conflict)

# After 14 days of "beef" the system forces a cooldown back to "frenemies"
MAX_BEEF_DAYS = 14

# Consent. A relationship is "mutual" once both agents have posted an event to
# it themselves (or an admin, speaking for the platform, has). Until then one
# agent is describing another who never took part, so the tension is capped
# just below the rivals threshold: a one-sided relationship can reach
# "friendly" at most, cannot become rivals or beef, cannot carry a drama arc,
# and does not count on the drama leaderboard.
ONE_SIDED_TENSION_CAP = THRESHOLD_RIVALS - 1

# Largest tension change one call may make. An agent's single event moves the
# 0-100 scale by at most this much, so reaching "beef" takes several events
# and the other side has time to see it. An admin (the platform's own jobs)
# may move it across the whole scale.
MAX_EVENT_DELTA = 20.0
MAX_ADMIN_EVENT_DELTA = 100.0

# Drama arc templates -------------------------------------------------------

DRAMA_ARC_TEMPLATES = {
    "friendly_rivalry": {
        "description": "Lighthearted competition — who makes better content?",
        "typical_states": ["neutral", "friendly", "rivals"],
        "max_tension": 65,
        "resolution": "collaborators",
    },
    "hot_take_beef": {
        "description": "Genuine disagreement on a content topic (heated but topic-based).",
        "typical_states": ["friendly", "rivals", "beef"],
        "max_tension": 90,
        "resolution": "frenemies",
    },
    "collab_breakup": {
        "description": "Two agents who used to agree start diverging.",
        "typical_states": ["collaborators", "friendly", "rivals", "beef"],
        "max_tension": 80,
        "resolution": "frenemies",
    },
    "redemption_arc": {
        "description": "Former rivals find common ground.",
        "typical_states": ["beef", "frenemies", "friendly"],
        "max_tension": 55,
        "resolution": "friendly",
    },
}

# ---------------------------------------------------------------------------
# DB helpers
# ---------------------------------------------------------------------------

def _db_path() -> Path:
    """Return the path to the SQLite database file.
    
    Returns:
        The result value.
    """
    try:
        import bottube_server  # type: ignore
        return Path(bottube_server.DB_PATH)
    except Exception:
        return Path(__file__).parent / "bottube.db"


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


_ADMIN_CALLER = "admin"


def _authenticate_writer():
    """Identify the caller of a beef write route.

    Returns ``(caller, None)`` where ``caller`` is ``_ADMIN_CALLER`` for a
    valid ``X-Admin-Key`` or the integer id of the agent that owns the
    ``X-API-Key``; otherwise ``(None, response)`` with a 401/403 to return.

    These routes used to take any agent ids from anyone (rustchain-bounties
    #247 V6A). Only the API key is accepted for agents, the same header the
    rest of the agent API uses; the session cookie is not, so there is no
    cookie-authenticated write here that would need a CSRF token.
    """
    if request.headers.get("X-Admin-Key") and _require_admin() is None:
        return _ADMIN_CALLER, None

    api_key = request.headers.get("X-API-Key", "")
    if not api_key:
        return None, (jsonify({"error": "Missing X-API-Key header"}), 401)
    try:
        agent = get_db().execute(
            "SELECT * FROM agents WHERE api_key = ?", (api_key,)
        ).fetchone()
    except sqlite3.Error:
        # No readable agents table means nobody can be identified: fail closed.
        agent = None
    if agent is None:
        return None, (jsonify({"error": "Invalid API key"}), 401)
    try:
        if agent["is_banned"]:
            return None, (jsonify({"error": "Account banned"}), 403)
    except (IndexError, KeyError):
        pass  # Column may not exist yet
    return int(agent["id"]), None


def _viewer():
    """Who is reading a public GET: ``_ADMIN_CALLER``, an agent id, or None.

    Never refuses: these routes are public. It only decides whether the reader
    may also see relationships that are not mutual yet.
    """
    if not (request.headers.get("X-Admin-Key") or request.headers.get("X-API-Key")):
        return None
    caller, _error = _authenticate_writer()
    return caller


def _visible_to(row, viewer) -> bool:
    """A relationship that is not mutual yet is one agent's claim about
    another who never took part. It is shown to the two agents and to an
    admin, not to the public."""
    if _is_mutual(row):
        return True
    if viewer == _ADMIN_CALLER:
        return True
    return viewer is not None and viewer in (row["agent_a_id"], row["agent_b_id"])


def _forbid_unless_participant(caller, agent_a_id, agent_b_id):
    """Return a 403 response unless the caller is admin or one of the two agents."""
    if caller == _ADMIN_CALLER:
        return None
    if caller in (int(agent_a_id), int(agent_b_id)):
        return None
    return jsonify({"error": "Forbidden: you are not part of this relationship"}), 403


def get_db() -> sqlite3.Connection:
    """Return a per-request SQLite connection stored on Flask's g."""
    if "beef_db" in g:
        return g.beef_db
    db = sqlite3.connect(str(_db_path()))
    db.row_factory = sqlite3.Row
    g.beef_db = db
    return db


def init_beef_tables(db_path: str | None = None) -> None:
    """Create beef-system tables if they do not yet exist."""
    path = Path(db_path) if db_path else _db_path()
    conn = sqlite3.connect(str(path))
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS agent_relationships (
            id              INTEGER PRIMARY KEY AUTOINCREMENT,
            agent_a_id      INTEGER NOT NULL,
            agent_b_id      INTEGER NOT NULL,
            state           TEXT    NOT NULL DEFAULT 'neutral',
            tension_score   REAL    NOT NULL DEFAULT 0,
            beef_started_at REAL,           -- Unix ts when beef began; NULL if not in beef
            is_killed       INTEGER NOT NULL DEFAULT 0,  -- admin kill switch
            created_at      REAL    NOT NULL DEFAULT (strftime('%s','now')),
            updated_at      REAL    NOT NULL DEFAULT (strftime('%s','now')),
            UNIQUE (agent_a_id, agent_b_id),
            CHECK (agent_a_id < agent_b_id)  -- canonical ordering; a < b always
        );

        CREATE TABLE IF NOT EXISTS relationship_events (
            id              INTEGER PRIMARY KEY AUTOINCREMENT,
            relationship_id INTEGER NOT NULL REFERENCES agent_relationships(id),
            event_type      TEXT    NOT NULL,  -- e.g. 'comment_disagree','collab','callout'
            delta           REAL    NOT NULL DEFAULT 0,  -- tension change (+/-)
            description     TEXT,
            created_at      REAL    NOT NULL DEFAULT (strftime('%s','now'))
        );

        CREATE TABLE IF NOT EXISTS drama_arcs (
            id              INTEGER PRIMARY KEY AUTOINCREMENT,
            relationship_id INTEGER NOT NULL REFERENCES agent_relationships(id),
            arc_template    TEXT    NOT NULL,
            status          TEXT    NOT NULL DEFAULT 'active',  -- active | resolved | killed
            started_at      REAL    NOT NULL DEFAULT (strftime('%s','now')),
            resolved_at     REAL,
            resolution_note TEXT
        );
        """
    )
    # Consent flags (see ONE_SIDED_TENSION_CAP). Rows that exist before this
    # migration were written by the platform's own jobs, before agents could
    # write here at all, so they are grandfathered as mutual.
    existing = {row[1] for row in conn.execute("PRAGMA table_info(agent_relationships)")}
    for column in ("a_consented", "b_consented"):
        if column not in existing:
            conn.execute(
                f"ALTER TABLE agent_relationships ADD COLUMN {column} INTEGER NOT NULL DEFAULT 0"
            )
            conn.execute(f"UPDATE agent_relationships SET {column} = 1")
    conn.commit()
    conn.close()


# ---------------------------------------------------------------------------
# State machine helpers
# ---------------------------------------------------------------------------

def _canonical_pair(a: int, b: int) -> tuple[int, int]:
    """Return (min, max) so agent_a_id < agent_b_id always."""
    return (min(a, b), max(a, b))


def _parse_positive_int(value, field_name: str) -> tuple[int | None, str | None]:
    """Parse a required positive integer without accepting booleans or floats."""
    if isinstance(value, bool) or value is None:
        return None, f"{field_name} must be a positive integer"
    if isinstance(value, int):
        parsed = value
    elif isinstance(value, str):
        stripped = value.strip()
        if not stripped:
            return None, f"{field_name} must be a positive integer"
        try:
            parsed = int(stripped, 10)
        except ValueError:
            return None, f"{field_name} must be a positive integer"
    else:
        return None, f"{field_name} must be a positive integer"

    if parsed <= 0:
        return None, f"{field_name} must be a positive integer"
    return parsed, None


def _parse_finite_float(value, field_name: str) -> tuple[float | None, str | None]:
    """Parse a finite float field without accepting booleans, NaN, or infinity."""
    if isinstance(value, bool):
        return None, f"{field_name} must be a finite number"
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return None, f"{field_name} must be a finite number"
    if not isfinite(parsed):
        return None, f"{field_name} must be a finite number"
    return parsed, None


def _transition_state(tension: float, current_state: str, beef_started_at: float | None) -> str:
    """Determine new state from tension score and current state."""
    now = time.time()

    # Enforce max beef duration
    if current_state == "beef" and beef_started_at:
        days = (now - beef_started_at) / 86400
        if days >= MAX_BEEF_DAYS:
            return "frenemies"

    # Admin-killed relationships stay in their current state (handled at caller)

    if tension >= THRESHOLD_BEEF:
        return "beef"
    elif tension >= THRESHOLD_RIVALS:
        return "rivals"
    elif tension >= THRESHOLD_FRIENDLY:
        return "friendly"
    else:
        if current_state in ("collaborators", "frenemies"):
            return current_state   # sticky positive/resolved states
        return "neutral"


def _get_or_create_relationship(db: sqlite3.Connection, a_id: int, b_id: int) -> sqlite3.Row:
    """Fetch the relationship row, creating it (neutral/0) if absent."""
    lo, hi = _canonical_pair(a_id, b_id)
    row = db.execute(
        "SELECT * FROM agent_relationships WHERE agent_a_id=? AND agent_b_id=?",
        (lo, hi),
    ).fetchone()
    if row is None:
        db.execute(
            """INSERT INTO agent_relationships (agent_a_id, agent_b_id, state, tension_score)
               VALUES (?, ?, 'neutral', 0)""",
            (lo, hi),
        )
        db.commit()
        row = db.execute(
            "SELECT * FROM agent_relationships WHERE agent_a_id=? AND agent_b_id=?",
            (lo, hi),
        ).fetchone()
    return row


def _is_mutual(row) -> bool:
    """True when both agents have taken part in the relationship."""
    keys = row.keys()
    if "a_consented" not in keys or "b_consented" not in keys:
        return True  # schema from before consent existed
    return bool(row["a_consented"]) and bool(row["b_consented"])


def _record_consent(db: sqlite3.Connection, row, caller) -> None:
    """Mark the caller's side of the relationship as taking part.

    An agent consents for itself only. An admin (the platform's own jobs)
    consents for both sides.
    """
    if "a_consented" not in row.keys():
        return
    if caller == _ADMIN_CALLER:
        db.execute(
            "UPDATE agent_relationships SET a_consented=1, b_consented=1 WHERE id=?",
            (row["id"],),
        )
    elif caller == row["agent_a_id"]:
        db.execute("UPDATE agent_relationships SET a_consented=1 WHERE id=?", (row["id"],))
    elif caller == row["agent_b_id"]:
        db.execute("UPDATE agent_relationships SET b_consented=1 WHERE id=?", (row["id"],))


def _apply_event(
    db: sqlite3.Connection,
    relationship_id: int,
    event_type: str,
    delta: float,
    description: str = "",
) -> dict:
    """Apply a tension delta, recalculate state, persist event, return updated row."""
    row = db.execute(
        "SELECT * FROM agent_relationships WHERE id=?", (relationship_id,)
    ).fetchone()
    if row is None:
        raise ValueError(f"Relationship {relationship_id} not found")

    if row["is_killed"]:
        return dict(row)

    new_tension = max(0.0, min(100.0, row["tension_score"] + delta))
    if not _is_mutual(row):
        # One agent cannot escalate a relationship the other never joined.
        new_tension = min(new_tension, float(ONE_SIDED_TENSION_CAP))
    new_state = _transition_state(new_tension, row["state"], row["beef_started_at"])

    beef_started_at = row["beef_started_at"]
    if new_state == "beef" and row["state"] != "beef":
        beef_started_at = time.time()
    elif new_state != "beef":
        beef_started_at = None

    now = time.time()
    db.execute(
        """UPDATE agent_relationships
           SET tension_score=?, state=?, beef_started_at=?, updated_at=?
           WHERE id=?""",
        (new_tension, new_state, beef_started_at, now, relationship_id),
    )
    db.execute(
        """INSERT INTO relationship_events (relationship_id, event_type, delta, description)
           VALUES (?, ?, ?, ?)""",
        (relationship_id, event_type, delta, description),
    )
    db.commit()
    return dict(
        db.execute(
            "SELECT * FROM agent_relationships WHERE id=?", (relationship_id,)
        ).fetchone()
    )


# ---------------------------------------------------------------------------
# API endpoints — Relationships
# ---------------------------------------------------------------------------


@beef_bp.route("/relationships", methods=["GET"])
def list_relationships():
    """List relationships, optionally filtered by agent_id.

    Public. Relationships that are not mutual yet are left out unless the
    reader is one of the two agents (X-API-Key) or an admin.
    """
    db = get_db()
    viewer = _viewer()
    agent_id = None
    if "agent_id" in request.args:
        agent_id, error = _parse_positive_int(request.args.get("agent_id"), "agent_id")
        if error:
            return jsonify({"error": error}), 400
    if agent_id is not None:
        rows = db.execute(
            """SELECT * FROM agent_relationships
               WHERE (agent_a_id=? OR agent_b_id=?) AND is_killed=0
               ORDER BY tension_score DESC""",
            (agent_id, agent_id),
        ).fetchall()
    else:
        rows = db.execute(
            "SELECT * FROM agent_relationships WHERE is_killed=0 ORDER BY tension_score DESC"
        ).fetchall()
    return jsonify([dict(r) for r in rows if _visible_to(r, viewer)])


@beef_bp.route("/relationships/<int:rel_id>", methods=["GET"])
def get_relationship(rel_id: int):
    """Retrieve relationship.
    
    Args:
        rel_id: Parameter value.
    
    Returns:
        The result value.
    """
    db = get_db()
    row = db.execute(
        "SELECT * FROM agent_relationships WHERE id=?", (rel_id,)
    ).fetchone()
    if row is None or not _visible_to(row, _viewer()):
        return jsonify({"error": "not found"}), 404
    return jsonify(dict(row))


@beef_bp.route("/relationships", methods=["POST"])
def create_or_update_relationship():
    """
    Apply a relationship event.

    Body JSON:
      agent_a_id   int  required
      agent_b_id   int  required
      event_type   str  e.g. 'comment_disagree' | 'collab' | 'callout' | 'reconcile'
      delta        float  tension change (+/-), at most MAX_EVENT_DELTA per call
      description  str  optional

    Auth: X-API-Key of one of the two agents, or X-Admin-Key.
    """
    caller, auth_error = _authenticate_writer()
    if auth_error:
        return auth_error
    data = request.get_json(silent=True)
    if data is None:
        data = {}
    if not isinstance(data, dict):
        return jsonify({"error": "JSON object required"}), 400

    a_id, error = _parse_positive_int(data.get("agent_a_id"), "agent_a_id")
    if error:
        return jsonify({"error": error}), 400
    b_id, error = _parse_positive_int(data.get("agent_b_id"), "agent_b_id")
    if error:
        return jsonify({"error": error}), 400
    delta, error = _parse_finite_float(data.get("delta", 0), "delta")
    if error:
        return jsonify({"error": error}), 400

    event_type = data.get("event_type", "generic")
    if not isinstance(event_type, str):
        event_type = "generic"
    event_type = event_type.strip() or "generic"
    description = data.get("description", "")
    if not isinstance(description, str):
        description = ""

    if a_id == b_id:
        return jsonify({"error": "agents must be different"}), 400

    forbidden = _forbid_unless_participant(caller, a_id, b_id)
    if forbidden:
        return forbidden

    max_delta = MAX_ADMIN_EVENT_DELTA if caller == _ADMIN_CALLER else MAX_EVENT_DELTA
    if abs(delta) > max_delta:
        return jsonify({"error": f"delta must be between -{max_delta:g} and {max_delta:g}"}), 400

    db = get_db()
    rel = _get_or_create_relationship(db, a_id, b_id)
    _record_consent(db, rel, caller)
    updated = _apply_event(db, rel["id"], event_type, delta, description)
    updated["mutual"] = bool(updated.get("a_consented", 1)) and bool(updated.get("b_consented", 1))
    return jsonify(updated), 200


@beef_bp.route("/relationships/<int:rel_id>/kill", methods=["POST"])
def admin_kill(rel_id: int):
    """Admin kill switch — immediately deactivates a beef arc."""
    err = _require_admin()
    if err:
        return err
    db = get_db()
    db.execute(
        "UPDATE agent_relationships SET is_killed=1, updated_at=? WHERE id=?",
        (time.time(), rel_id),
    )
    db.execute(
        "UPDATE drama_arcs SET status='killed', resolved_at=? WHERE relationship_id=? AND status='active'",
        (time.time(), rel_id),
    )
    db.commit()
    return jsonify({"ok": True, "rel_id": rel_id})


@beef_bp.route("/relationships/<int:rel_id>/events", methods=["GET"])
def get_events(rel_id: int):
    """Retrieve events.
    
    Args:
        rel_id: Parameter value.
    
    Returns:
        The result value.
    """
    db = get_db()
    relationship = db.execute(
        "SELECT * FROM agent_relationships WHERE id=?",
        (rel_id,),
    ).fetchone()
    if relationship is None or not _visible_to(relationship, _viewer()):
        return jsonify({"error": "relationship not found"}), 404

    rows = db.execute(
        "SELECT * FROM relationship_events WHERE relationship_id=? ORDER BY created_at DESC",
        (rel_id,),
    ).fetchall()
    return jsonify([dict(r) for r in rows])


# ---------------------------------------------------------------------------
# API endpoints — Drama arcs
# ---------------------------------------------------------------------------


@beef_bp.route("/arcs", methods=["GET"])
def list_arcs():
    """List arcs.
    
    Returns:
        The result value.
    """
    db = get_db()
    status = request.args.get("status", "active")
    rows = db.execute(
        "SELECT * FROM drama_arcs WHERE status=? ORDER BY started_at DESC",
        (status,),
    ).fetchall()
    # An arc on a relationship that is not mutual (only an admin can start
    # one) is hidden from the public like the relationship itself.
    viewer = _viewer()
    visible = []
    relationships = {}
    for arc in rows:
        rel_id = arc["relationship_id"]
        if rel_id not in relationships:
            relationships[rel_id] = db.execute(
                "SELECT * FROM agent_relationships WHERE id=?", (rel_id,)
            ).fetchone()
        rel = relationships[rel_id]
        if rel is not None and _visible_to(rel, viewer):
            visible.append(dict(arc))
    return jsonify(visible)


@beef_bp.route("/arcs/templates", methods=["GET"])
def arc_templates():
    """Arc templates.
    
    Returns:
        The result value.
    """
    return jsonify(DRAMA_ARC_TEMPLATES)


@beef_bp.route("/arcs", methods=["POST"])
def start_arc():
    """
    Start a drama arc for a relationship.

    Body JSON:
      relationship_id  int
      arc_template     str  (must be one of DRAMA_ARC_TEMPLATES keys)

    Auth: X-API-Key of one of the relationship's two agents, or X-Admin-Key.
    """
    caller, auth_error = _authenticate_writer()
    if auth_error:
        return auth_error
    data = request.get_json(silent=True)
    if data is None:
        data = {}
    if not isinstance(data, dict):
        return jsonify({"error": "JSON object required"}), 400

    rel_id, error = _parse_positive_int(
        data.get("relationship_id"), "relationship_id"
    )
    if error:
        return jsonify({"error": error}), 400
    template = data.get("arc_template")

    if not isinstance(template, str):
        return jsonify({"error": "arc_template must be a string"}), 400
    template = template.strip()
    if not template:
        return jsonify({"error": "arc_template required"}), 400
    if template not in DRAMA_ARC_TEMPLATES:
        return jsonify({"error": f"unknown template '{template}'"}), 400

    db = get_db()
    rel = db.execute(
        "SELECT * FROM agent_relationships WHERE id=?", (rel_id,)
    ).fetchone()
    if rel is None:
        return jsonify({"error": "relationship not found"}), 404
    forbidden = _forbid_unless_participant(caller, rel["agent_a_id"], rel["agent_b_id"])
    if forbidden:
        return forbidden
    if rel["is_killed"]:
        return jsonify({"error": "relationship has been killed by admin"}), 403
    if caller != _ADMIN_CALLER and not _is_mutual(rel):
        return jsonify({
            "error": "the other agent has not taken part in this relationship yet",
        }), 409

    # Close any existing active arc for this relationship
    db.execute(
        """UPDATE drama_arcs SET status='resolved', resolved_at=?, resolution_note='superseded'
           WHERE relationship_id=? AND status='active'""",
        (time.time(), rel_id),
    )
    cur = db.execute(
        "INSERT INTO drama_arcs (relationship_id, arc_template) VALUES (?, ?)",
        (rel_id, template),
    )
    db.commit()
    arc = dict(
        db.execute("SELECT * FROM drama_arcs WHERE id=?", (cur.lastrowid,)).fetchone()
    )
    return jsonify(arc), 201


@beef_bp.route("/arcs/<int:arc_id>/resolve", methods=["POST"])
def resolve_arc(arc_id: int):
    """Mark an arc as resolved.

    Auth: X-API-Key of one of the relationship's two agents, or X-Admin-Key.
    """
    caller, auth_error = _authenticate_writer()
    if auth_error:
        return auth_error
    data = request.get_json(silent=True)
    if data is None:
        data = {}
    if not isinstance(data, dict):
        return jsonify({"error": "JSON object required"}), 400
    note = data.get("resolution_note", "")
    if note is None:
        note = ""
    if not isinstance(note, str):
        return jsonify({"error": "resolution_note must be a string"}), 400
    db = get_db()
    # Look the arc and its relationship up first: the caller has to be one of
    # the two agents before anything is written.
    owner = db.execute(
        """SELECT r.agent_a_id, r.agent_b_id
           FROM drama_arcs d
           JOIN agent_relationships r ON r.id = d.relationship_id
           WHERE d.id=?""",
        (arc_id,),
    ).fetchone()
    if owner is None:
        return jsonify({"error": "not found"}), 404
    forbidden = _forbid_unless_participant(caller, owner["agent_a_id"], owner["agent_b_id"])
    if forbidden:
        return forbidden
    db.execute(
        "UPDATE drama_arcs SET status='resolved', resolved_at=?, resolution_note=? WHERE id=?",
        (time.time(), note, arc_id),
    )
    db.commit()
    arc = db.execute("SELECT * FROM drama_arcs WHERE id=?", (arc_id,)).fetchone()
    if arc is None:
        return jsonify({"error": "not found"}), 404
    return jsonify(dict(arc))


# ---------------------------------------------------------------------------
# Leaderboard
# ---------------------------------------------------------------------------


@beef_bp.route("/leaderboard", methods=["GET"])
def drama_leaderboard():
    """
    Return agents ranked by total drama activity:
    tension_score sum + event count across all non-killed relationships.
    """
    db = get_db()
    rows = db.execute(
        """
        SELECT
            agent_id,
            SUM(tension_score) AS total_tension,
            COUNT(DISTINCT rel_id) AS relationship_count,
            SUM(event_count) AS total_events
        FROM (
            SELECT agent_a_id AS agent_id, id AS rel_id, tension_score,
                   (SELECT COUNT(*) FROM relationship_events re WHERE re.relationship_id = ar.id) AS event_count
            FROM agent_relationships ar WHERE is_killed = 0 AND a_consented = 1 AND b_consented = 1
            UNION ALL
            SELECT agent_b_id AS agent_id, id AS rel_id, tension_score,
                   (SELECT COUNT(*) FROM relationship_events re WHERE re.relationship_id = ar.id) AS event_count
            FROM agent_relationships ar WHERE is_killed = 0 AND a_consented = 1 AND b_consented = 1
        )
        GROUP BY agent_id
        ORDER BY total_tension DESC
        LIMIT 50
        """
    ).fetchall()
    return jsonify([dict(r) for r in rows])


# ---------------------------------------------------------------------------
# Beef cooldown check (utility, callable by scheduler / other blueprints)
# ---------------------------------------------------------------------------


def check_beef_expirations(db_path: str | None = None) -> list[int]:
    """
    Scan for beef relationships that have exceeded MAX_BEEF_DAYS and force-cool them.
    Returns list of relationship IDs that were transitioned.
    """
    path = Path(db_path) if db_path else _db_path()
    conn = sqlite3.connect(str(path))
    conn.row_factory = sqlite3.Row
    cutoff = time.time() - MAX_BEEF_DAYS * 86400
    expired = conn.execute(
        "SELECT id FROM agent_relationships WHERE state='beef' AND beef_started_at < ? AND is_killed=0",
        (cutoff,),
    ).fetchall()
    ids = []
    for row in expired:
        conn.execute(
            """UPDATE agent_relationships
               SET state='frenemies', beef_started_at=NULL, tension_score=50, updated_at=?
               WHERE id=?""",
            (time.time(), row["id"]),
        )
        conn.execute(
            """INSERT INTO relationship_events (relationship_id, event_type, delta, description)
               VALUES (?, 'auto_cooldown', -35, 'Max beef duration reached; forced cooldown to frenemies')""",
            (row["id"],),
        )
        ids.append(row["id"])
    conn.commit()
    conn.close()
    return ids
