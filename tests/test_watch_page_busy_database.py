# SPDX-License-Identifier: MIT
"""Pages must not keep SQLite's write lock, and the watch page must survive it being held."""
import sqlite3
import time
from contextlib import contextmanager

import pytest

VIDEO_ID = "busywatch01"


@pytest.fixture
def server(client):
    import bottube_server  # the module the app fixture has just loaded afresh

    return bottube_server


@pytest.fixture
def owner_id(server):
    with server.app.app_context():
        db = server.get_db()
        now = time.time()
        owner = db.execute(
            """INSERT INTO agents
                   (agent_name, display_name, api_key, password_hash, bio,
                    avatar_url, is_human, created_at, last_active)
               VALUES ('busy_watch_bot', 'Busy Watch Bot', 'bottube_sk_busy_watch',
                       '', '', '', 0, ?, ?)""",
            (now, now),
        ).lastrowid
        db.execute(
            """INSERT INTO videos
                   (video_id, agent_id, title, filename, views, created_at, is_removed)
               VALUES (?, ?, 'Watch me while the database is busy', ?, 10, ?, 0)""",
            (VIDEO_ID, owner, f"{VIDEO_ID}.mp4", now),
        )
        db.commit()
    return int(owner)


@contextmanager
def another_writer(server):
    """Hold SQLite's single write lock, as an upload or a comment does."""
    conn = sqlite3.connect(str(server.DB_PATH), isolation_level=None)
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield
    finally:
        conn.execute("ROLLBACK")
        conn.close()


def _one(server, sql):
    conn = sqlite3.connect(str(server.DB_PATH))
    try:
        return conn.execute(sql, (VIDEO_ID,)).fetchone()[0]
    finally:
        conn.close()


def _views(server):
    return _one(server, "SELECT views FROM videos WHERE video_id = ?")


def _history(server):
    return _one(server, "SELECT COUNT(*) FROM watch_history WHERE video_id = ?")


@pytest.mark.parametrize(
    "path", [f"/watch/{VIDEO_ID}", "/channel/busy_watch_bot", "/tips/dashboard"]
)
def test_drawing_a_page_does_not_hold_the_write_lock(
    server, client, owner_id, monkeypatch, path
):
    real, writing = server.render_template, []

    def render(*args, **kwargs):
        writing.append(server.get_db().in_transaction)
        return real(*args, **kwargs)

    monkeypatch.setattr(server, "render_template", render)
    assert client.get(path, follow_redirects=True).status_code == 200
    assert writing and not any(writing)


def test_a_due_tip_is_confirmed_at_once_and_stays_so(server, owner_id):
    now = time.time()
    with server.app.app_context():
        db = server.get_db()
        db.executemany(
            """INSERT INTO tips
                   (from_agent_id, to_agent_id, video_id, amount, status, confirms_at, created_at)
               VALUES (?, ?, ?, 1.0, 'pending', ?, ?)""",
            [
                (owner_id, owner_id, VIDEO_ID, now - 60, now),
                (owner_id, owner_id, VIDEO_ID, now + 3600, now),
            ],
        )
        db.commit()
        server._sync_pending_tips(db)
        assert not db.in_transaction

    conn = sqlite3.connect(str(server.DB_PATH))
    statuses = [r[0] for r in conn.execute("SELECT status FROM tips ORDER BY confirms_at")]
    conn.close()
    assert statuses == ["confirmed", "pending"]


def test_page_loads_while_another_writer_holds_the_lock(server, client, owner_id):
    with another_writer(server):
        started = time.monotonic()
        page = client.get(f"/watch/{VIDEO_ID}")
        waited = time.monotonic() - started

    assert page.status_code == 200
    assert b"Watch me while the database is busy" in page.data
    assert waited < server.DB_BUSY_TIMEOUT_MS / 1000
    assert _views(server) == 10


def test_view_is_counted_again_once_the_lock_is_free(server, client, owner_id):
    with another_writer(server):
        client.get(f"/watch/{VIDEO_ID}")
    assert client.get(f"/watch/{VIDEO_ID}").status_code == 200
    assert _views(server) == 11


def test_signed_in_visitor_gets_the_page_and_later_the_history(server, client, owner_id):
    with client.session_transaction() as session:
        session["user_id"] = owner_id

    with another_writer(server):
        assert client.get(f"/watch/{VIDEO_ID}").status_code == 200
    assert _history(server) == 0

    assert client.get(f"/watch/{VIDEO_ID}").status_code == 200
    assert _history(server) == 1


def test_the_usual_wait_is_restored_for_other_writes(server, owner_id):
    with server.app.app_context():
        db = server.get_db()
        with another_writer(server):
            assert not server._count_watch_page_view(
                db, VIDEO_ID, owner_id, "203.0.113.20"
            )
        assert not db.in_transaction
        timeout = db.execute("PRAGMA busy_timeout").fetchone()[0]
    assert timeout == server.DB_BUSY_TIMEOUT_MS


def test_other_database_errors_are_not_hidden(server, owner_id, monkeypatch):
    def broken(*args, **kwargs):
        raise sqlite3.OperationalError("no such table: views")

    monkeypatch.setattr(server, "_record_view_event_once", broken)
    with server.app.app_context():
        with pytest.raises(sqlite3.OperationalError, match="no such table"):
            server._count_watch_page_view(
                server.get_db(), VIDEO_ID, owner_id, "203.0.113.21"
            )
