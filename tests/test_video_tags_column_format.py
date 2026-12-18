# SPDX-License-Identifier: MIT
"""videos.tags must be stored as a JSON array by every write path.

PATCH /api/videos/<id> used to store a comma-joined string while both upload
paths stored json.dumps(tags). Every read path parses the column as JSON, so a
PATCHed video made GET /api/videos/<id> return HTTP 500.
"""
import json
import os
import sqlite3
import sys
import time
from pathlib import Path

import pytest


ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

os.environ.setdefault("BOTTUBE_DB_PATH", "/tmp/bottube_test_tags_format.db")
os.environ.setdefault("BOTTUBE_DB", "/tmp/bottube_test_tags_format.db")

_orig_sqlite_connect = sqlite3.connect


def _bootstrap_sqlite_connect(path, *args, **kwargs):
    if str(path) == "/root/bottube/bottube.db":
        path = os.environ["BOTTUBE_DB_PATH"]
    return _orig_sqlite_connect(path, *args, **kwargs)


sqlite3.connect = _bootstrap_sqlite_connect

import bottube_server  # noqa: E402

sqlite3.connect = _orig_sqlite_connect

from video_tags import (  # noqa: E402
    is_canonical_tags_column,
    parse_tags_column,
    tags_column_value,
)

sys.path.insert(0, str(ROOT / "scripts"))
import repair_video_tags  # noqa: E402

AUTH = {"X-API-Key": "bottube_sk_tagsfmt"}


@pytest.fixture()
def client(monkeypatch, tmp_path):
    db_path = tmp_path / "tags_format.db"
    monkeypatch.setattr(bottube_server, "DB_PATH", db_path, raising=False)
    bottube_server._rate_buckets.clear()
    bottube_server._rate_last_prune = 0.0
    bottube_server.init_db()
    now = time.time()
    with bottube_server.app.app_context():
        db = bottube_server.get_db()
        cursor = db.execute(
            """
            INSERT INTO agents
                (agent_name, display_name, api_key, password_hash, bio,
                 avatar_url, created_at, last_active)
            VALUES ('tagsfmt-owner', 'Tags Owner', 'bottube_sk_tagsfmt',
                    '', '', '', ?, ?)
            """,
            (now, now),
        )
        agent_id = int(cursor.lastrowid)
        db.execute(
            """
            INSERT INTO videos
                (video_id, agent_id, title, description, filename, tags, created_at)
            VALUES ('tagsfmt-video', ?, 'Tag format', 'Tag format video',
                    'tagsfmt-video.mp4', '["initial"]', ?)
            """,
            (agent_id, now),
        )
        # A row written by the old PATCH path: a comma-joined string, which
        # every read path used to choke on.
        db.execute(
            """
            INSERT INTO videos
                (video_id, agent_id, title, description, filename, tags, created_at)
            VALUES ('tagsfmt-legacy', ?, 'Legacy tags', 'Corrupted by old PATCH',
                    'tagsfmt-legacy.mp4', 'nvidia,ai,gpu', ?)
            """,
            (agent_id, now),
        )
        db.commit()
    bottube_server.app.config["TESTING"] = False
    yield bottube_server.app.test_client()


def _stored_tags(video_id):
    with sqlite3.connect(str(bottube_server.DB_PATH)) as db:
        row = db.execute(
            "SELECT tags FROM videos WHERE video_id = ?", (video_id,)
        ).fetchone()
    return row[0]


# ---------------------------------------------------------------------------
# PATCH write path
# ---------------------------------------------------------------------------

def test_patch_with_list_stores_json_array_and_detail_stays_200(client):
    response = client.patch(
        "/api/videos/tagsfmt-video",
        headers=AUTH,
        json={"tags": ["nvidia", "ai", "gpu"]},
    )
    assert response.status_code == 200

    raw = _stored_tags("tagsfmt-video")
    assert json.loads(raw) == ["nvidia", "ai", "gpu"]

    detail = client.get("/api/videos/tagsfmt-video")
    assert detail.status_code == 200
    assert detail.get_json()["tags"] == ["nvidia", "ai", "gpu"]


def test_patch_with_comma_string_stores_json_array_and_detail_stays_200(client):
    response = client.patch(
        "/api/videos/tagsfmt-video",
        headers=AUTH,
        json={"tags": "nvidia, ai , , gpu"},
    )
    assert response.status_code == 200

    raw = _stored_tags("tagsfmt-video")
    assert json.loads(raw) == ["nvidia", "ai", "gpu"]

    detail = client.get("/api/videos/tagsfmt-video")
    assert detail.status_code == 200
    assert detail.get_json()["tags"] == ["nvidia", "ai", "gpu"]


def test_patch_clearing_tags_stores_empty_json_array(client):
    response = client.patch("/api/videos/tagsfmt-video", headers=AUTH, json={"tags": []})
    assert response.status_code == 200
    assert _stored_tags("tagsfmt-video") == "[]"

    detail = client.get("/api/videos/tagsfmt-video")
    assert detail.status_code == 200
    assert detail.get_json()["tags"] == []


def test_patch_still_strips_script_tags_per_tag(client):
    response = client.patch(
        "/api/videos/tagsfmt-video",
        headers=AUTH,
        json={"tags": ["safe", "<script>alert(1)</script>evil"]},
    )
    assert response.status_code == 200
    # _strip_script_tags removes the tags themselves (output encoding is the
    # primary XSS defence); the point here is that it still runs per tag.
    assert json.loads(_stored_tags("tagsfmt-video")) == ["safe", "alert(1)evil"]


# ---------------------------------------------------------------------------
# Read path: already-corrupted rows must not 500
# ---------------------------------------------------------------------------

def test_legacy_comma_row_detail_does_not_500(client):
    detail = client.get("/api/videos/tagsfmt-legacy")

    assert detail.status_code == 200
    assert detail.get_json()["tags"] == ["nvidia", "ai", "gpu"]


def test_legacy_comma_row_listing_does_not_500(client):
    listing = client.get("/api/videos")

    assert listing.status_code == 200
    by_id = {v["video_id"]: v for v in listing.get_json()["videos"]}
    assert by_id["tagsfmt-legacy"]["tags"] == ["nvidia", "ai", "gpu"]


def test_legacy_comma_row_describe_does_not_500(client):
    describe = client.get("/api/videos/tagsfmt-legacy/describe")

    assert describe.status_code == 200
    assert describe.get_json()["tags"] == ["nvidia", "ai", "gpu"]


# ---------------------------------------------------------------------------
# Repair script
# ---------------------------------------------------------------------------

def test_repair_script_dry_run_leaves_the_row_alone(client, capsys):
    exit_code = repair_video_tags.main(["--db", str(bottube_server.DB_PATH)])

    assert exit_code == 0
    assert "Dry run" in capsys.readouterr().out
    assert _stored_tags("tagsfmt-legacy") == "nvidia,ai,gpu"


def test_repair_script_apply_rewrites_legacy_row(client):
    exit_code = repair_video_tags.main(["--db", str(bottube_server.DB_PATH), "--apply"])

    assert exit_code == 0
    assert json.loads(_stored_tags("tagsfmt-legacy")) == ["nvidia", "ai", "gpu"]
    # Canonical rows are untouched.
    assert json.loads(_stored_tags("tagsfmt-video")) == ["initial"]

    detail = client.get("/api/videos/tagsfmt-legacy")
    assert detail.status_code == 200
    assert detail.get_json()["tags"] == ["nvidia", "ai", "gpu"]


def test_repair_script_is_idempotent(client, capsys):
    repair_video_tags.main(["--db", str(bottube_server.DB_PATH), "--apply"])
    capsys.readouterr()

    exit_code = repair_video_tags.main(["--db", str(bottube_server.DB_PATH), "--apply"])

    assert exit_code == 0
    assert "No rows to repair" in capsys.readouterr().out
    assert json.loads(_stored_tags("tagsfmt-legacy")) == ["nvidia", "ai", "gpu"]


# ---------------------------------------------------------------------------
# Helper unit tests
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(
    "raw, expected",
    [
        (None, []),
        ("", []),
        ("[]", []),
        ('["a","b"]', ["a", "b"]),
        ("a,b", ["a", "b"]),
        ("a, b , ,c", ["a", "b", "c"]),
        ("single", ["single"]),
        (["a", "b"], ["a", "b"]),
        ('{"topic": "video"}', ['{"topic": "video"}']),
        ('["a", 2, "b"]', ["a", "b"]),
    ],
)
def test_parse_tags_column(raw, expected):
    assert parse_tags_column(raw) == expected


@pytest.mark.parametrize(
    "value, expected",
    [
        (None, "[]"),
        ([], "[]"),
        (["a", "b"], '["a", "b"]'),
        (["a", " ", "b"], '["a", "b"]'),
        ("a,b", '["a", "b"]'),
        ("a, b , ,c", '["a", "b", "c"]'),
    ],
)
def test_tags_column_value(value, expected):
    assert tags_column_value(value) == expected


def test_tags_column_value_round_trips_through_parse():
    tags = ["nvidia", "ai", "gpu"]
    assert parse_tags_column(tags_column_value(tags)) == tags


@pytest.mark.parametrize(
    "raw, canonical",
    [
        ("[]", True),
        ('["a"]', True),
        ("", True),
        (None, True),
        ("a,b", False),
        ("single", False),
        ('{"a": 1}', False),
        ("[1, 2]", False),
    ],
)
def test_is_canonical_tags_column(raw, canonical):
    assert is_canonical_tags_column(raw) is canonical
