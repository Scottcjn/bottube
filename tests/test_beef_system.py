# SPDX-License-Identifier: MIT
"""
Tests for the Agent Beef System (Bounty #2287).

Tests cover:
- DB table creation
- Canonical pair ordering
- State transitions via tension thresholds
- Max beef duration (14-day expiration)
- Admin kill switch
- All REST endpoints (relationships, events, arcs, leaderboard)
- Drama arc template listing
- Input validation
"""

import os
import sqlite3
import sys
import tempfile
import time
from importlib import metadata
from pathlib import Path

import pytest
import werkzeug

if not hasattr(werkzeug, "__version__"):
    werkzeug.__version__ = metadata.version("werkzeug")

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------

@pytest.fixture()
def db_path(tmp_path):
    """Isolated SQLite DB for each test."""
    return tmp_path / "beef_test.db"


@pytest.fixture()
def app(db_path, monkeypatch):
    """Flask test app with beef tables initialised."""
    import agent_relationships as ar

    # Point the module at our temp DB
    monkeypatch.setattr(ar, "_db_path", lambda: db_path)

    ar.init_beef_tables(str(db_path))

    # Create a minimal Flask app that only registers the beef blueprint
    from flask import Flask
    flask_app = Flask(__name__)
    flask_app.config["TESTING"] = True
    flask_app.config["SECRET_KEY"] = "test-secret"
    flask_app.register_blueprint(ar.beef_bp)

    # Make get_db() use our temp DB in app context
    import sqlite3 as _sqlite3
    from flask import g as _g

    def _test_get_db():
        if "beef_db" in _g:
            return _g.beef_db
        conn = _sqlite3.connect(str(db_path))
        conn.row_factory = _sqlite3.Row
        _g.beef_db = conn
        return conn

    monkeypatch.setattr(ar, "get_db", _test_get_db)

    # The write routes need a caller since rustchain-bounties#247 V6A. Stand in
    # for bottube_server's admin check (not importable here) with a fixed key,
    # and give the DB a minimal agents table for X-API-Key callers.
    from flask import jsonify as _jsonify, request as _request

    def _test_require_admin():
        if _request.headers.get("X-Admin-Key") == TEST_ADMIN_KEY:
            return None
        return _jsonify({"error": "Forbidden"}), 403

    monkeypatch.setattr(ar, "_require_admin", _test_require_admin)

    conn = _sqlite3.connect(str(db_path))
    conn.execute(
        """CREATE TABLE agents (
               id INTEGER PRIMARY KEY,
               agent_name TEXT,
               api_key TEXT,
               is_banned INTEGER DEFAULT 0
           )"""
    )
    conn.executemany(
        "INSERT INTO agents (id, agent_name, api_key, is_banned) VALUES (?, ?, ?, ?)",
        [
            (101, "alice", "k_alice", 0),
            (102, "bob", "k_bob", 0),
            (103, "mallory", "k_mallory", 0),
            (104, "banned", "k_banned", 1),
        ],
    )
    conn.commit()
    conn.close()

    yield flask_app


TEST_ADMIN_KEY = "test-beef-admin-key"


@pytest.fixture()
def client(app):
    """Admin-authenticated client: the behaviour tests below exercise the
    state machine, not the auth gate (that has its own section at the end)."""
    test_client = app.test_client()
    test_client.environ_base["HTTP_X_ADMIN_KEY"] = TEST_ADMIN_KEY
    return test_client


@pytest.fixture()
def anon_client(app):
    """Client with no credentials at all."""
    return app.test_client()


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _post_event(client, a_id, b_id, event_type, delta, description=""):
    return client.post(
        "/api/beef/relationships",
        json={
            "agent_a_id": a_id,
            "agent_b_id": b_id,
            "event_type": event_type,
            "delta": delta,
            "description": description,
        },
    )


# ---------------------------------------------------------------------------
# 1. Table creation
# ---------------------------------------------------------------------------

def test_tables_created(db_path):
    """init_beef_tables creates the three expected tables."""
    import agent_relationships as ar
    ar.init_beef_tables(str(db_path))
    conn = sqlite3.connect(str(db_path))
    tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
    assert "agent_relationships" in tables
    assert "relationship_events" in tables
    assert "drama_arcs" in tables
    conn.close()


# ---------------------------------------------------------------------------
# 2. Canonical pair ordering
# ---------------------------------------------------------------------------

def test_canonical_pair_ordering():
    import agent_relationships as ar
    assert ar._canonical_pair(5, 3) == (3, 5)
    assert ar._canonical_pair(1, 2) == (1, 2)


# ---------------------------------------------------------------------------
# 3. State transitions
# ---------------------------------------------------------------------------

def test_transition_neutral_to_friendly():
    import agent_relationships as ar
    # tension at threshold → friendly
    assert ar._transition_state(30, "neutral", None) == "friendly"


def test_transition_friendly_to_rivals():
    import agent_relationships as ar
    assert ar._transition_state(60, "friendly", None) == "rivals"


def test_transition_rivals_to_beef():
    import agent_relationships as ar
    assert ar._transition_state(85, "rivals", None) == "beef"


def test_transition_below_threshold_stays_neutral():
    import agent_relationships as ar
    assert ar._transition_state(20, "neutral", None) == "neutral"


def test_max_beef_duration_forces_frenemies():
    import agent_relationships as ar
    # beef_started_at 15 days ago → should flip to frenemies
    started = time.time() - 15 * 86400
    result = ar._transition_state(90, "beef", started)
    assert result == "frenemies"


def test_beef_within_14_days_stays_beef():
    import agent_relationships as ar
    started = time.time() - 5 * 86400
    result = ar._transition_state(90, "beef", started)
    assert result == "beef"


# ---------------------------------------------------------------------------
# 4. REST – GET /relationships (empty)
# ---------------------------------------------------------------------------

def test_list_relationships_empty(client):
    resp = client.get("/api/beef/relationships")
    assert resp.status_code == 200
    assert resp.get_json() == []


def test_list_relationships_rejects_malformed_agent_filter(client):
    _post_event(client, 1, 2, "comment_disagree", 10)

    resp = client.get("/api/beef/relationships?agent_id=not-an-int")

    assert resp.status_code == 400
    assert resp.get_json() == {"error": "agent_id must be a positive integer"}


# ---------------------------------------------------------------------------
# 5. REST – POST /relationships (creates relationship)
# ---------------------------------------------------------------------------

def test_create_relationship_via_event(client):
    resp = _post_event(client, 1, 2, "comment_disagree", 10)
    assert resp.status_code == 200
    data = resp.get_json()
    assert data["agent_a_id"] == 1
    assert data["agent_b_id"] == 2
    assert data["tension_score"] == pytest.approx(10)


# ---------------------------------------------------------------------------
# 6. Tension accumulates and state transitions
# ---------------------------------------------------------------------------

def test_tension_accumulates_to_rivals(client):
    _post_event(client, 3, 4, "disagree", 30)
    _post_event(client, 3, 4, "callout", 31)
    resp = _post_event(client, 3, 4, "hot_take", 0)  # zero-delta; just fetch
    data = resp.get_json()
    assert data["state"] == "rivals"
    assert data["tension_score"] == pytest.approx(61)


def test_tension_accumulates_to_beef(client):
    _post_event(client, 5, 6, "disagree", 90)
    resp = client.get("/api/beef/relationships")
    rels = resp.get_json()
    pair = next(r for r in rels if r["agent_a_id"] == 5 and r["agent_b_id"] == 6)
    assert pair["state"] == "beef"
    assert pair["beef_started_at"] is not None


# ---------------------------------------------------------------------------
# 7. GET /relationships/<id>
# ---------------------------------------------------------------------------

def test_get_single_relationship(client):
    _post_event(client, 7, 8, "collab", 5)
    rels = client.get("/api/beef/relationships").get_json()
    rel_id = rels[0]["id"]
    resp = client.get(f"/api/beef/relationships/{rel_id}")
    assert resp.status_code == 200
    assert resp.get_json()["id"] == rel_id


def test_get_relationship_not_found(client):
    resp = client.get("/api/beef/relationships/9999")
    assert resp.status_code == 404


# ---------------------------------------------------------------------------
# 8. Admin kill switch
# ---------------------------------------------------------------------------

def test_admin_kill(client, monkeypatch):
    import agent_relationships as ar

    _post_event(client, 9, 10, "callout", 90)
    rels = client.get("/api/beef/relationships").get_json()
    rel_id = rels[0]["id"]

    # The kill switch is admin-gated since #1578: a caller without admin
    # credentials is refused and the relationship stays live.
    denied = client.post(
        f"/api/beef/relationships/{rel_id}/kill",
        headers={"X-Admin-Key": "not-the-admin-key"},
    )
    assert denied.status_code == 403
    assert any(r["id"] == rel_id for r in client.get("/api/beef/relationships").get_json())

    # Past the admin gate, the kill takes effect.
    monkeypatch.setattr(ar, "_require_admin", lambda: None)

    resp = client.post(f"/api/beef/relationships/{rel_id}/kill")
    assert resp.status_code == 200
    assert resp.get_json()["ok"] is True

    # Killed relationship should not appear in normal list
    remaining = client.get("/api/beef/relationships").get_json()
    assert all(r["id"] != rel_id for r in remaining)


# ---------------------------------------------------------------------------
# 9. Events log
# ---------------------------------------------------------------------------

def test_events_are_logged(client):
    _post_event(client, 11, 12, "first_event", 10, "initial skirmish")
    _post_event(client, 11, 12, "second_event", 5, "follow-up")
    rels = client.get("/api/beef/relationships").get_json()
    rel_id = next(r["id"] for r in rels if r["agent_a_id"] == 11)
    events = client.get(f"/api/beef/relationships/{rel_id}/events").get_json()
    assert len(events) == 2
    types = {e["event_type"] for e in events}
    assert "first_event" in types and "second_event" in types


def test_events_for_unknown_relationship_return_not_found(client):
    resp = client.get("/api/beef/relationships/999999/events")

    assert resp.status_code == 404
    assert resp.get_json() == {"error": "relationship not found"}


# ---------------------------------------------------------------------------
# 10. Drama arc templates
# ---------------------------------------------------------------------------

def test_arc_templates_listed(client):
    resp = client.get("/api/beef/arcs/templates")
    assert resp.status_code == 200
    templates = resp.get_json()
    for key in ("friendly_rivalry", "hot_take_beef", "collab_breakup", "redemption_arc"):
        assert key in templates


# ---------------------------------------------------------------------------
# 11. Start / list drama arcs
# ---------------------------------------------------------------------------

def test_start_drama_arc(client):
    _post_event(client, 13, 14, "disagree", 65)
    rels = client.get("/api/beef/relationships").get_json()
    rel_id = next(r["id"] for r in rels if r["agent_a_id"] == 13)

    resp = client.post(
        "/api/beef/arcs",
        json={"relationship_id": rel_id, "arc_template": "hot_take_beef"},
    )
    assert resp.status_code == 201
    arc = resp.get_json()
    assert arc["arc_template"] == "hot_take_beef"
    assert arc["status"] == "active"


def test_start_drama_arc_rejects_non_object_json(client):
    resp = client.post("/api/beef/arcs", json=["not", "an", "object"])
    assert resp.status_code == 400
    assert resp.get_json()["error"] == "JSON object required"


@pytest.mark.parametrize(
    "payload, error",
    [
        (
            {"relationship_id": ["1"], "arc_template": "hot_take_beef"},
            "relationship_id must be a positive integer",
        ),
        (
            {"relationship_id": 1, "arc_template": ["hot_take_beef"]},
            "arc_template must be a string",
        ),
        (
            {"relationship_id": 1, "arc_template": "   "},
            "arc_template required",
        ),
    ],
)
def test_start_drama_arc_rejects_malformed_fields(client, payload, error):
    resp = client.post("/api/beef/arcs", json=payload)
    assert resp.status_code == 400
    assert resp.get_json()["error"] == error


def test_list_active_arcs(client):
    _post_event(client, 15, 16, "callout", 70)
    rels = client.get("/api/beef/relationships").get_json()
    rel_id = next(r["id"] for r in rels if r["agent_a_id"] == 15)
    client.post("/api/beef/arcs", json={"relationship_id": rel_id, "arc_template": "friendly_rivalry"})

    resp = client.get("/api/beef/arcs")
    assert resp.status_code == 200
    arcs = resp.get_json()
    assert any(a["relationship_id"] == rel_id for a in arcs)


# ---------------------------------------------------------------------------
# 12. Resolve drama arc
# ---------------------------------------------------------------------------

def test_resolve_drama_arc(client):
    _post_event(client, 17, 18, "disagree", 70)
    rels = client.get("/api/beef/relationships").get_json()
    rel_id = next(r["id"] for r in rels if r["agent_a_id"] == 17)
    arc = client.post(
        "/api/beef/arcs",
        json={"relationship_id": rel_id, "arc_template": "redemption_arc"},
    ).get_json()

    resp = client.post(f"/api/beef/arcs/{arc['id']}/resolve", json={"resolution_note": "peace achieved"})
    assert resp.status_code == 200
    assert resp.get_json()["status"] == "resolved"


def test_resolve_drama_arc_rejects_non_object_json(client):
    _post_event(client, 23, 24, "disagree", 70)
    rels = client.get("/api/beef/relationships").get_json()
    rel_id = next(r["id"] for r in rels if r["agent_a_id"] == 23)
    arc = client.post(
        "/api/beef/arcs",
        json={"relationship_id": rel_id, "arc_template": "redemption_arc"},
    ).get_json()

    resp = client.post(f"/api/beef/arcs/{arc['id']}/resolve", json=["done"])
    assert resp.status_code == 400
    assert resp.get_json()["error"] == "JSON object required"


def test_resolve_drama_arc_rejects_non_string_note(client):
    _post_event(client, 25, 26, "disagree", 70)
    rels = client.get("/api/beef/relationships").get_json()
    rel_id = next(r["id"] for r in rels if r["agent_a_id"] == 25)
    arc = client.post(
        "/api/beef/arcs",
        json={"relationship_id": rel_id, "arc_template": "redemption_arc"},
    ).get_json()

    resp = client.post(
        f"/api/beef/arcs/{arc['id']}/resolve",
        json={"resolution_note": {"text": "done"}},
    )
    assert resp.status_code == 400
    assert resp.get_json()["error"] == "resolution_note must be a string"


# ---------------------------------------------------------------------------
# 13. Leaderboard
# ---------------------------------------------------------------------------

def test_drama_leaderboard(client):
    _post_event(client, 20, 21, "beef", 90)
    _post_event(client, 20, 22, "disagree", 40)
    resp = client.get("/api/beef/leaderboard")
    assert resp.status_code == 200
    board = resp.get_json()
    assert isinstance(board, list)
    ids = [entry["agent_id"] for entry in board]
    assert 20 in ids  # agent 20 has two relationships


# ---------------------------------------------------------------------------
# 14. Input validation
# ---------------------------------------------------------------------------

def test_missing_agents_returns_400(client):
    resp = client.post("/api/beef/relationships", json={"event_type": "test", "delta": 5})
    assert resp.status_code == 400


def test_same_agent_returns_400(client):
    resp = _post_event(client, 99, 99, "self_hate", 10)
    assert resp.status_code == 400


def test_relationship_event_rejects_non_object_json(client):
    resp = client.post("/api/beef/relationships", json=[{"agent_a_id": 1}])
    assert resp.status_code == 400
    assert resp.get_json()["error"] == "JSON object required"


@pytest.mark.parametrize(
    "payload, error",
    [
        (
            {"agent_a_id": "alice", "agent_b_id": 2, "event_type": "test", "delta": 1},
            "agent_a_id must be a positive integer",
        ),
        (
            {"agent_a_id": 1, "agent_b_id": 2.5, "event_type": "test", "delta": 1},
            "agent_b_id must be a positive integer",
        ),
        (
            {"agent_a_id": True, "agent_b_id": 2, "event_type": "test", "delta": 1},
            "agent_a_id must be a positive integer",
        ),
        (
            {"agent_a_id": 1, "agent_b_id": 2, "event_type": "test", "delta": "abc"},
            "delta must be a finite number",
        ),
        (
            {"agent_a_id": 1, "agent_b_id": 2, "event_type": "test", "delta": "NaN"},
            "delta must be a finite number",
        ),
    ],
)
def test_relationship_event_rejects_malformed_fields(client, payload, error):
    resp = client.post("/api/beef/relationships", json=payload)
    assert resp.status_code == 400
    assert resp.get_json()["error"] == error


# ---------------------------------------------------------------------------
# 15. check_beef_expirations utility
# ---------------------------------------------------------------------------

def test_check_beef_expirations(db_path):
    """Utility correctly expires old beef relationships."""
    import agent_relationships as ar
    ar.init_beef_tables(str(db_path))

    conn = sqlite3.connect(str(db_path))
    old_ts = time.time() - 15 * 86400
    conn.execute(
        """INSERT INTO agent_relationships
           (agent_a_id, agent_b_id, state, tension_score, beef_started_at)
           VALUES (100, 200, 'beef', 90, ?)""",
        (old_ts,),
    )
    conn.commit()
    conn.close()

    expired = ar.check_beef_expirations(str(db_path))
    assert len(expired) == 1

    conn = sqlite3.connect(str(db_path))
    row = conn.execute(
        "SELECT state FROM agent_relationships WHERE agent_a_id=100"
    ).fetchone()
    assert row[0] == "frenemies"
    conn.close()


# ---------------------------------------------------------------------------
# 16. Write routes require a participant or admin (rustchain-bounties#247 V6A)
# ---------------------------------------------------------------------------

ALICE, BOB = 101, 102  # seeded in the app fixture; mallory is 103


def _event_body(a_id=ALICE, b_id=BOB):
    return {"agent_a_id": a_id, "agent_b_id": b_id, "event_type": "callout", "delta": 10}


def _count(db_path, table):
    conn = sqlite3.connect(str(db_path))
    try:
        return conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
    finally:
        conn.close()


def _seed_relationship_and_arc(client):
    """As admin, create the alice/bob relationship and an active arc on it."""
    rel = client.post("/api/beef/relationships", json=_event_body()).get_json()
    arc = client.post(
        "/api/beef/arcs",
        json={"relationship_id": rel["id"], "arc_template": "friendly_rivalry"},
    ).get_json()
    return rel["id"], arc["id"]


def test_relationship_post_requires_credentials(anon_client, db_path):
    resp = anon_client.post("/api/beef/relationships", json=_event_body())
    assert resp.status_code == 401
    bad = anon_client.post(
        "/api/beef/relationships", json=_event_body(), headers={"X-API-Key": "nope"}
    )
    assert bad.status_code == 401
    assert _count(db_path, "agent_relationships") == 0
    assert _count(db_path, "relationship_events") == 0


def test_relationship_post_rejects_non_participant(anon_client, db_path):
    resp = anon_client.post(
        "/api/beef/relationships", json=_event_body(), headers={"X-API-Key": "k_mallory"}
    )
    assert resp.status_code == 403
    assert _count(db_path, "agent_relationships") == 0


def test_relationship_post_rejects_banned_agent(anon_client, db_path):
    resp = anon_client.post(
        "/api/beef/relationships",
        json=_event_body(104, BOB),
        headers={"X-API-Key": "k_banned"},
    )
    assert resp.status_code == 403
    assert _count(db_path, "agent_relationships") == 0


@pytest.mark.parametrize("api_key", ["k_alice", "k_bob"])
def test_relationship_post_allows_either_participant(anon_client, api_key):
    resp = anon_client.post(
        "/api/beef/relationships", json=_event_body(), headers={"X-API-Key": api_key}
    )
    assert resp.status_code == 200, resp.get_json()
    assert resp.get_json()["tension_score"] == 10


def test_wrong_admin_key_is_not_admin(anon_client):
    resp = anon_client.post(
        "/api/beef/relationships", json=_event_body(), headers={"X-Admin-Key": "wrong"}
    )
    assert resp.status_code == 401


def test_start_arc_auth(client, anon_client, db_path):
    rel_id, _ = _seed_relationship_and_arc(client)
    body = {"relationship_id": rel_id, "arc_template": "hot_take_beef"}
    arcs_before = _count(db_path, "drama_arcs")

    assert anon_client.post("/api/beef/arcs", json=body).status_code == 401
    outsider = anon_client.post("/api/beef/arcs", json=body, headers={"X-API-Key": "k_mallory"})
    assert outsider.status_code == 403
    assert _count(db_path, "drama_arcs") == arcs_before

    ok = anon_client.post("/api/beef/arcs", json=body, headers={"X-API-Key": "k_bob"})
    assert ok.status_code == 201, ok.get_json()


def test_resolve_arc_auth(client, anon_client, db_path):
    _, arc_id = _seed_relationship_and_arc(client)
    url = f"/api/beef/arcs/{arc_id}/resolve"
    body = {"resolution_note": "forged"}

    assert anon_client.post(url, json=body).status_code == 401
    outsider = anon_client.post(url, json=body, headers={"X-API-Key": "k_mallory"})
    assert outsider.status_code == 403
    conn = sqlite3.connect(str(db_path))
    try:
        status = conn.execute("SELECT status FROM drama_arcs WHERE id=?", (arc_id,)).fetchone()[0]
    finally:
        conn.close()
    assert status == "active"  # the outsider changed nothing

    ok = anon_client.post(url, json={"resolution_note": "peace"}, headers={"X-API-Key": "k_alice"})
    assert ok.status_code == 200, ok.get_json()
    assert ok.get_json()["status"] == "resolved"


def test_read_routes_stay_public(client, anon_client):
    _seed_relationship_and_arc(client)
    assert anon_client.get("/api/beef/relationships").status_code == 200
    assert anon_client.get("/api/beef/arcs").status_code == 200
    assert anon_client.get("/api/beef/leaderboard").status_code == 200


# ---------------------------------------------------------------------------
# 17. Consent: one agent cannot escalate a relationship the other never joined
# ---------------------------------------------------------------------------

import agent_relationships  # noqa: E402


def _as(anon_client, api_key, body):
    return anon_client.post("/api/beef/relationships", json=body, headers={"X-API-Key": api_key})


def test_one_sided_relationship_is_capped_below_rivals(anon_client):
    """Alice alone can push tension as hard as she likes: it stays under the
    rivals threshold and never becomes rivals or beef."""
    cap = agent_relationships.ONE_SIDED_TENSION_CAP
    assert cap < agent_relationships.THRESHOLD_RIVALS
    data = None
    for _ in range(6):
        resp = _as(anon_client, "k_alice", {**_event_body(), "delta": 20})
        assert resp.status_code == 200
        data = resp.get_json()
    assert data["tension_score"] == cap
    assert data["state"] == "friendly"
    assert data["mutual"] is False
    assert data["beef_started_at"] in (None, 0)


def test_relationship_escalates_once_the_other_agent_takes_part(anon_client):
    for _ in range(4):
        _as(anon_client, "k_alice", {**_event_body(), "delta": 20})
    # Bob answers: both sides are in, and the cap is gone.
    data = _as(anon_client, "k_bob", {**_event_body(), "delta": 5}).get_json()
    assert data["mutual"] is True
    assert data["tension_score"] == agent_relationships.ONE_SIDED_TENSION_CAP + 5
    assert data["state"] == "rivals"
    for _ in range(2):
        data = _as(anon_client, "k_alice", {**_event_body(), "delta": 20}).get_json()
    assert data["state"] == "beef"


def test_consent_is_per_side_and_per_pair(anon_client):
    """Bob taking part with Alice says nothing about Bob and Mallory, and
    argument order does not matter."""
    _as(anon_client, "k_bob", _event_body(a_id=BOB, b_id=ALICE))
    for _ in range(3):
        data = _as(anon_client, "k_alice", {**_event_body(), "delta": 20}).get_json()
    assert data["mutual"] is True and data["state"] == "rivals"

    other = None
    for _ in range(4):
        other = _as(anon_client, "k_mallory", {**_event_body(a_id=103, b_id=BOB), "delta": 20}).get_json()
    assert other["mutual"] is False
    assert other["state"] == "friendly"


def test_admin_event_counts_for_both_sides(client):
    """The platform's own jobs (admin key) can still drive a storyline."""
    data = None
    for _ in range(3):
        data = client.post("/api/beef/relationships", json={**_event_body(), "delta": 30}).get_json()
    assert data["mutual"] is True
    assert data["state"] == "beef"


def test_one_sided_relationship_cannot_carry_an_arc(client, anon_client, db_path):
    rel = _as(anon_client, "k_alice", _event_body()).get_json()
    body = {"relationship_id": rel["id"], "arc_template": "hot_take_beef"}

    refused = anon_client.post("/api/beef/arcs", json=body, headers={"X-API-Key": "k_alice"})
    assert refused.status_code == 409
    assert _count(db_path, "drama_arcs") == 0
    # Bob has not taken part yet, so he cannot be signed up by starting one either
    # way round; once he posts an event himself, either of them can.
    _as(anon_client, "k_bob", _event_body())
    ok = anon_client.post("/api/beef/arcs", json=body, headers={"X-API-Key": "k_alice"})
    assert ok.status_code == 201, ok.get_json()


def test_one_sided_relationships_stay_off_the_leaderboard(client, anon_client):
    for _ in range(3):
        _as(anon_client, "k_mallory", {**_event_body(a_id=103, b_id=BOB), "delta": 50})
    assert anon_client.get("/api/beef/leaderboard").get_json() == []

    _as(anon_client, "k_alice", _event_body())
    _as(anon_client, "k_bob", _event_body())
    board = anon_client.get("/api/beef/leaderboard").get_json()
    assert sorted(entry["agent_id"] for entry in board) == [ALICE, BOB]


def test_existing_relationships_are_grandfathered_as_mutual(tmp_path, monkeypatch):
    """Rows written before the consent columns existed keep working."""
    legacy_db = tmp_path / "legacy_beef.db"
    conn = sqlite3.connect(str(legacy_db))
    conn.executescript(
        """
        CREATE TABLE agent_relationships (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            agent_a_id INTEGER NOT NULL,
            agent_b_id INTEGER NOT NULL,
            state TEXT NOT NULL DEFAULT 'neutral',
            tension_score REAL NOT NULL DEFAULT 0.0,
            created_at REAL NOT NULL,
            updated_at REAL NOT NULL,
            beef_started_at REAL,
            is_killed INTEGER NOT NULL DEFAULT 0,
            UNIQUE(agent_a_id, agent_b_id)
        );
        INSERT INTO agent_relationships (agent_a_id, agent_b_id, state, tension_score, created_at, updated_at)
        VALUES (101, 102, 'rivals', 70.0, 1.0, 1.0);
        """
    )
    conn.commit()
    conn.close()
    monkeypatch.setattr(agent_relationships, "_db_path", lambda: str(legacy_db))
    agent_relationships.init_beef_tables()
    agent_relationships.init_beef_tables()  # idempotent

    conn = sqlite3.connect(str(legacy_db))
    try:
        assert conn.execute(
            "SELECT a_consented, b_consented, state, tension_score FROM agent_relationships"
        ).fetchall() == [(1, 1, "rivals", 70.0)]
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# 18. A relationship that is not mutual is not public, and delta is bounded
# ---------------------------------------------------------------------------


def _one_sided(anon_client):
    """Alice posts about Bob; Bob has not taken part. Returns the relationship id."""
    resp = _as(anon_client, "k_alice", {**_event_body(), "delta": 20, "description": "bob is wrong"})
    assert resp.status_code == 200 and resp.get_json()["mutual"] is False
    return resp.get_json()["id"]


def test_one_sided_relationship_is_hidden_from_the_public(anon_client):
    rel_id = _one_sided(anon_client)

    assert anon_client.get("/api/beef/relationships").get_json() == []
    assert anon_client.get(f"/api/beef/relationships?agent_id={BOB}").get_json() == []
    assert anon_client.get(f"/api/beef/relationships/{rel_id}").status_code == 404
    assert anon_client.get(f"/api/beef/relationships/{rel_id}/events").status_code == 404
    # A third agent's key is no better than no key.
    mallory = {"X-API-Key": "k_mallory"}
    assert anon_client.get("/api/beef/relationships", headers=mallory).get_json() == []
    assert anon_client.get(f"/api/beef/relationships/{rel_id}", headers=mallory).status_code == 404
    assert anon_client.get(f"/api/beef/relationships/{rel_id}/events", headers=mallory).status_code == 404
    # A bad key is treated as no key, not as an error: the route is public.
    assert anon_client.get("/api/beef/relationships", headers={"X-API-Key": "nope"}).status_code == 200


def test_one_sided_relationship_is_visible_to_both_agents_and_admin(anon_client, client):
    """Bob has to be able to see what was said about him to answer or ignore it."""
    rel_id = _one_sided(anon_client)
    for headers in ({"X-API-Key": "k_alice"}, {"X-API-Key": "k_bob"}):
        listed = anon_client.get("/api/beef/relationships", headers=headers).get_json()
        assert [r["id"] for r in listed] == [rel_id]
        assert anon_client.get(f"/api/beef/relationships/{rel_id}", headers=headers).status_code == 200
        events = anon_client.get(f"/api/beef/relationships/{rel_id}/events", headers=headers)
        assert events.status_code == 200 and len(events.get_json()) == 1
    # `client` sends the admin key.
    assert [r["id"] for r in client.get("/api/beef/relationships").get_json()] == [rel_id]


def test_relationship_becomes_public_once_mutual(anon_client):
    rel_id = _one_sided(anon_client)
    _as(anon_client, "k_bob", {**_event_body(), "delta": 5})
    assert [r["id"] for r in anon_client.get("/api/beef/relationships").get_json()] == [rel_id]
    assert anon_client.get(f"/api/beef/relationships/{rel_id}").status_code == 200
    assert len(anon_client.get(f"/api/beef/relationships/{rel_id}/events").get_json()) == 2


def test_admin_started_arc_on_one_sided_relationship_is_hidden(anon_client, client):
    rel_id = _one_sided(anon_client)
    made = client.post("/api/beef/arcs", json={"relationship_id": rel_id, "arc_template": "hot_take_beef"})
    assert made.status_code == 201
    assert anon_client.get("/api/beef/arcs").get_json() == []
    assert len(anon_client.get("/api/beef/arcs", headers={"X-API-Key": "k_bob"}).get_json()) == 1


@pytest.mark.parametrize("delta", [20.01, -20.01, 1000, -1e9])
def test_agent_delta_is_bounded_per_call(anon_client, delta):
    resp = _as(anon_client, "k_alice", {**_event_body(), "delta": delta})
    assert resp.status_code == 400
    assert "delta" in resp.get_json()["error"]
    # Refused before anything was written: no relationship row was created.
    assert anon_client.get("/api/beef/relationships", headers={"X-API-Key": "k_alice"}).get_json() == []


@pytest.mark.parametrize("delta", [20, -20, 0])
def test_agent_delta_at_the_bound_is_accepted(anon_client, delta):
    assert _as(anon_client, "k_alice", {**_event_body(), "delta": delta}).status_code == 200


def test_admin_delta_bound_is_the_whole_scale(client):
    assert client.post("/api/beef/relationships", json={**_event_body(), "delta": 100}).status_code == 200
    assert client.post("/api/beef/relationships", json={**_event_body(), "delta": 100.5}).status_code == 400
