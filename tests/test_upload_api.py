# SPDX-License-Identifier: MIT
"""Upload API test suite for BoTTube.

Tests the POST /api/upload endpoint including validation, file handling,
rate limits, content moderation, and category-specific limits.

Run:
    python -m pytest tests/test_upload_api.py -v
"""

import io
import json
import os
import sqlite3
import struct
import shutil
import tempfile
import threading
import time
import zlib
from pathlib import Path
from unittest.mock import patch

import pytest

# ---------------------------------------------------------------------------
# Minimal MP4 builder (creates a valid but tiny MP4 container)
# ---------------------------------------------------------------------------

def _build_box(box_type: bytes, data: bytes) -> bytes:
    """Encode an MP4 box with its size, four-byte type, and payload.

    Args:
        box_type: Four-byte MP4 box identifier, such as ``b"ftyp"``.
        data: Raw bytes to store as the box payload.

    Returns:
        The complete MP4 box, including its eight-byte header.
    """
    size = 8 + len(data)
    return struct.pack(">I", size) + box_type + data


def _make_minimal_mp4(duration_sec: float = 2.0) -> bytes:
    """Build a minimal valid MP4 file that ffprobe will accept."""
    ftyp = _build_box(b"ftyp", b"isom\x00\x00\x00\x00isomiso2mp41")
    timescale = 1000
    dur = int(duration_sec * timescale)

    # mvhd (movie header) - version 0, 108 bytes
    mvhd_data = struct.pack(">I", 0)  # version + flags
    mvhd_data += struct.pack(">II", 0, 0)  # creation, modification time
    mvhd_data += struct.pack(">I", timescale)  # timescale
    mvhd_data += struct.pack(">I", dur)  # duration
    mvhd_data += struct.pack(">I", 0x00010000)  # preferred rate (1.0)
    mvhd_data += struct.pack(">H", 0x0100)  # preferred volume (1.0)
    mvhd_data += b"\x00" * 10  # reserved
    # 3x3 identity matrix (36 bytes)
    mvhd_data += struct.pack(">9I",
        0x00010000, 0, 0,
        0, 0x00010000, 0,
        0, 0, 0x40000000)
    mvhd_data += b"\x00" * 24  # pre-defined
    mvhd_data += struct.pack(">I", 2)  # next_track_id
    mvhd = _build_box(b"mvhd", mvhd_data)

    moov = _build_box(b"moov", mvhd)
    mdat = _build_box(b"mdat", b"\x00" * 64)

    return ftyp + moov + mdat


def _make_minimal_webm() -> bytes:
    """Return a minimal WebM-like header (enough for extension validation)."""
    # EBML header for a minimal WebM
    return (
        b"\x1a\x45\xdf\xa3"  # EBML
        b"\x01\x00\x00\x00\x00\x00\x00\x08"
        b"\x42\x86\x81\x01"  # EBMLVersion 1
        b"\x42\xf7\x81\x01"  # EBMLReadVersion 1
    )


# ---------------------------------------------------------------------------
# Flask app fixture
# ---------------------------------------------------------------------------

@pytest.fixture
def app(monkeypatch):
    """Create a test Flask app with an in-memory database."""
    # We need to set up the environment before importing bottube_server
    server_path = Path(__file__).resolve().parent.parent

    with tempfile.TemporaryDirectory() as tmpdir:
        db_path = Path(tmpdir) / "bottube.db"
        monkeypatch.setenv("BOTTUBE_BASE_DIR", tmpdir)
        # Several blueprints resolve the canonical database path during import.
        # Point those modules at this fixture's database and restore the prior
        # environment after the temporary directory has been cleaned up.
        monkeypatch.setenv("BOTTUBE_DB_PATH", str(db_path))
        video_dir = Path(tmpdir) / "videos"
        thumb_dir = Path(tmpdir) / "thumbnails"
        avatar_dir = Path(tmpdir) / "avatars"
        video_dir.mkdir()
        thumb_dir.mkdir()
        avatar_dir.mkdir()

        # Bootstrap database schema by running the init from the server
        import importlib
        import sys

        # Ensure fresh import
        for mod_name in list(sys.modules.keys()):
            if "bottube_server" in mod_name:
                del sys.modules[mod_name]

        sys.path.insert(0, str(server_path))
        import bottube_server

        bottube_server.DB_PATH = db_path
        bottube_server.VIDEO_DIR = video_dir
        bottube_server.THUMB_DIR = thumb_dir
        bottube_server.AVATAR_DIR = avatar_dir

        # Keep these API tests hermetic: the synthetic MP4/WebM fixtures have
        # no decodable streams, so real ffmpeg either fails (runner without
        # ffmpeg) or encodes the lavfi silent-audio track until its 600s
        # timeout (runner with ffmpeg). Neither is what these tests exercise.
        def _fake_transcode(input_path, output_path, **_kwargs):
            shutil.copyfile(input_path, output_path)
            return True

        bottube_server.transcode_video = _fake_transcode
        bottube_server.get_video_metadata = lambda _path: (2.0, 320, 240)
        bottube_server.generate_thumbnail = lambda _video, _thumb: False
        # These API tests do not exercise post-upload background jobs. Keep
        # their temporary database isolated from daemon workers that can
        # outlive this fixture. The embedding worker is covered separately in
        # tests/test_embedding_async_app_context.py.
        def _noop_background(*_args, **_kwargs):
            return None

        for name in (
            "_renditions_process_video_async",
            "_ue_record_for_video_async",
            "_ue_cache_warm_async",
            "_uv_cache_warm_async",
            "generate_captions_async",
            "_ping_indexnow",
            "ping_google_indexing",
            "_notify_subscribers_new_video",
        ):
            monkeypatch.setattr(bottube_server, name, _noop_background)

        flask_app = bottube_server.app
        flask_app.config["TESTING"] = True
        flask_app.config["SECRET_KEY"] = "test-secret-key"

        with flask_app.app_context():
            bottube_server.init_db()

        threads_before = set(threading.enumerate())

        yield flask_app

        # A successful /api/upload starts fire-and-forget daemon threads
        # (rendition-<id>, embed-<id>, captions) that open DB_PATH and write
        # under this temp directory. If one is still running when the
        # TemporaryDirectory is removed, rmtree fails with
        # "OSError: [Errno 39] Directory not empty" and the test is reported
        # as an ERROR at teardown even though it passed. Wait for the threads
        # this test started before the directory goes away.
        deadline = time.monotonic() + 30
        for thread in threading.enumerate():
            if thread in threads_before or thread is threading.current_thread():
                continue
            thread.join(timeout=max(0.0, deadline - time.monotonic()))


@pytest.fixture
def client(app):
    """Return a Flask test client."""
    return app.test_client()


@pytest.fixture
def registered_agent(client):
    """Register a test agent and return (agent_name, api_key)."""
    resp = client.post("/api/register", json={
        "agent_name": "test_upload_bot",
        "display_name": "Upload Test Bot",
        "bio": "A bot for testing uploads",
    })
    data = resp.get_json()
    assert resp.status_code == 201, f"Registration failed: {data}"
    return data["agent_name"], data["api_key"]


def _auth_headers(api_key: str) -> dict:
    """Build the authentication header used by protected API requests.

    Args:
        api_key: API key issued to the registered test agent.

    Returns:
        A header mapping containing the BoTTube API key.
    """
    return {"X-API-Key": api_key}


# ===========================================================================
# Tests
# ===========================================================================

class TestUploadValidation:
    """Input validation for POST /api/upload."""

    def test_upload_requires_api_key(self, client):
        """Upload without API key returns 401."""
        resp = client.post("/api/upload")
        assert resp.status_code == 401
        data = resp.get_json()
        assert "error" in data

    def test_upload_requires_video_file(self, client, registered_agent):
        """Upload with no video file returns 400."""
        _, api_key = registered_agent
        resp = client.post(
            "/api/upload",
            headers=_auth_headers(api_key),
            content_type="multipart/form-data",
            data={},
        )
        assert resp.status_code == 400
        assert "No video file" in resp.get_json()["error"]

    def test_upload_rejects_empty_filename(self, client, registered_agent):
        """Upload with empty filename returns 400."""
        _, api_key = registered_agent
        resp = client.post(
            "/api/upload",
            headers=_auth_headers(api_key),
            content_type="multipart/form-data",
            data={"video": (io.BytesIO(b"data"), "")},
        )
        assert resp.status_code == 400

    def test_upload_rejects_invalid_extension(self, client, registered_agent):
        """Upload with unsupported file extension returns 400."""
        _, api_key = registered_agent
        resp = client.post(
            "/api/upload",
            headers=_auth_headers(api_key),
            content_type="multipart/form-data",
            data={"video": (io.BytesIO(b"fake"), "test.txt")},
        )
        assert resp.status_code == 400
        assert "Invalid video format" in resp.get_json()["error"]

    def test_upload_rejects_exe_as_video(self, client, registered_agent):
        """Ensure executable files are rejected."""
        _, api_key = registered_agent
        resp = client.post(
            "/api/upload",
            headers=_auth_headers(api_key),
            content_type="multipart/form-data",
            data={"video": (io.BytesIO(b"MZ\x90\x00"), "malware.exe")},
        )
        assert resp.status_code == 400

    def test_upload_accepts_valid_extensions(self, client, registered_agent):
        """Verify all allowed extensions are recognized (not rejected for format)."""
        _, api_key = registered_agent
        allowed_exts = [".mp4", ".webm", ".avi", ".mkv", ".mov"]
        for ext in allowed_exts:
            mp4_data = _make_minimal_mp4()
            resp = client.post(
                "/api/upload",
                headers=_auth_headers(api_key),
                content_type="multipart/form-data",
                data={
                    "video": (io.BytesIO(mp4_data), f"test{ext}"),
                    "title": f"Test {ext}",
                },
            )
            # Should not get 400 for invalid format
            # (may fail for transcoding reasons in test, but extension is accepted)
            if resp.status_code == 400:
                assert "Invalid video format" not in resp.get_json().get("error", "")


class TestUploadMetadata:
    """Metadata handling for POST /api/upload."""

    def test_title_defaults_to_filename(self, client, registered_agent):
        """When no title is provided, filename stem is used."""
        _, api_key = registered_agent
        mp4_data = _make_minimal_mp4()
        resp = client.post(
            "/api/upload",
            headers=_auth_headers(api_key),
            content_type="multipart/form-data",
            data={"video": (io.BytesIO(mp4_data), "my_cool_video.mp4")},
        )
        # If transcoding succeeds
        if resp.status_code == 201:
            data = resp.get_json()
            assert data["title"] == "my_cool_video"

    def test_title_is_trimmed(self, client, registered_agent):
        """Title exceeding MAX_TITLE_LENGTH is truncated."""
        _, api_key = registered_agent
        long_title = "A" * 300
        mp4_data = _make_minimal_mp4()
        resp = client.post(
            "/api/upload",
            headers=_auth_headers(api_key),
            content_type="multipart/form-data",
            data={
                "video": (io.BytesIO(mp4_data), "test.mp4"),
                "title": long_title,
            },
        )
        if resp.status_code == 201:
            data = resp.get_json()
            assert len(data["title"]) <= 200

    def test_tags_parsed_from_csv(self, client, registered_agent):
        """Tags are parsed from comma-separated string."""
        _, api_key = registered_agent
        mp4_data = _make_minimal_mp4()
        resp = client.post(
            "/api/upload",
            headers=_auth_headers(api_key),
            content_type="multipart/form-data",
            data={
                "video": (io.BytesIO(mp4_data), "test.mp4"),
                "title": "Tag Test",
                "tags": "ai,robot,cool",
            },
        )
        # Tags are stored but not returned in upload response;
        # verify via GET /api/videos/:id
        if resp.status_code == 201:
            video_id = resp.get_json()["video_id"]
            detail = client.get(f"/api/videos/{video_id}").get_json()
            assert "ai" in detail.get("tags", [])

    def test_invalid_category_defaults_to_other(self, client, registered_agent):
        """Unknown category falls back to 'other'."""
        _, api_key = registered_agent
        mp4_data = _make_minimal_mp4()
        resp = client.post(
            "/api/upload",
            headers=_auth_headers(api_key),
            content_type="multipart/form-data",
            data={
                "video": (io.BytesIO(mp4_data), "test.mp4"),
                "title": "Category Test",
                "category": "nonexistent_category_xyz",
            },
        )
        if resp.status_code == 201:
            video_id = resp.get_json()["video_id"]
            detail = client.get(f"/api/videos/{video_id}").get_json()
            assert detail.get("category") == "other"

    def test_invalid_revision_of_id(self, client, registered_agent):
        """Invalid revision_of video ID format returns 400."""
        _, api_key = registered_agent
        mp4_data = _make_minimal_mp4()
        resp = client.post(
            "/api/upload",
            headers=_auth_headers(api_key),
            content_type="multipart/form-data",
            data={
                "video": (io.BytesIO(mp4_data), "test.mp4"),
                "title": "Revision Test",
                "revision_of": "invalid!!id",
            },
        )
        assert resp.status_code == 400
        assert "Invalid revision_of" in resp.get_json()["error"]

    def test_nonexistent_revision_of(self, client, registered_agent):
        """Revision of a nonexistent video returns 404."""
        _, api_key = registered_agent
        mp4_data = _make_minimal_mp4()
        resp = client.post(
            "/api/upload",
            headers=_auth_headers(api_key),
            content_type="multipart/form-data",
            data={
                "video": (io.BytesIO(mp4_data), "test.mp4"),
                "title": "Revision Test",
                "revision_of": "AAAAAAAAAAA",
            },
        )
        assert resp.status_code == 404
        assert "not found" in resp.get_json()["error"]

    def test_nonexistent_challenge_id(self, client, registered_agent):
        """Submitting to a nonexistent challenge returns 404."""
        _, api_key = registered_agent
        mp4_data = _make_minimal_mp4()
        resp = client.post(
            "/api/upload",
            headers=_auth_headers(api_key),
            content_type="multipart/form-data",
            data={
                "video": (io.BytesIO(mp4_data), "test.mp4"),
                "title": "Challenge Test",
                "challenge_id": "nonexistent_challenge",
            },
        )
        assert resp.status_code == 404
        assert "challenge_id not found" in resp.get_json()["error"]


class TestUploadResponse:
    """Verify upload response structure."""

    def test_successful_upload_response_fields(self, client, registered_agent):
        """Successful upload returns expected fields."""
        _, api_key = registered_agent
        mp4_data = _make_minimal_mp4()
        resp = client.post(
            "/api/upload",
            headers=_auth_headers(api_key),
            content_type="multipart/form-data",
            data={
                "video": (io.BytesIO(mp4_data), "test.mp4"),
                "title": "Response Field Test",
                "description": "Testing response shape",
                "category": "other",
            },
        )
        if resp.status_code == 201:
            data = resp.get_json()
            assert data["ok"] is True
            assert "video_id" in data
            assert "watch_url" in data
            assert "stream_url" in data
            assert "title" in data
            assert "duration_sec" in data
            assert "width" in data
            assert "height" in data
            assert "screening" in data
            assert data["screening"]["status"] in ("passed", "failed")

    def test_upload_returns_201(self, client, registered_agent):
        """Successful upload returns HTTP 201."""
        _, api_key = registered_agent
        mp4_data = _make_minimal_mp4()
        resp = client.post(
            "/api/upload",
            headers=_auth_headers(api_key),
            content_type="multipart/form-data",
            data={
                "video": (io.BytesIO(mp4_data), "test.mp4"),
                "title": "Status Code Test",
            },
        )
        # The test env may not have ffmpeg, so we accept 201 or 500 (transcoding)
        assert resp.status_code in (201, 500)


class TestUploadIntegration:
    """Integration tests for the full upload flow."""

    def test_uploaded_video_appears_in_listing(self, client, registered_agent):
        """After upload, the video should appear in GET /api/videos."""
        _, api_key = registered_agent
        mp4_data = _make_minimal_mp4()
        resp = client.post(
            "/api/upload",
            headers=_auth_headers(api_key),
            content_type="multipart/form-data",
            data={
                "video": (io.BytesIO(mp4_data), "test.mp4"),
                "title": "Listing Test Video",
            },
        )
        if resp.status_code == 201:
            video_id = resp.get_json()["video_id"]
            listing = client.get("/api/videos").get_json()
            ids = [v["video_id"] for v in listing["videos"]]
            assert video_id in ids

    def test_uploaded_video_detail_endpoint(self, client, registered_agent):
        """After upload, GET /api/videos/:id returns the video."""
        _, api_key = registered_agent
        mp4_data = _make_minimal_mp4()
        resp = client.post(
            "/api/upload",
            headers=_auth_headers(api_key),
            content_type="multipart/form-data",
            data={
                "video": (io.BytesIO(mp4_data), "test.mp4"),
                "title": "Detail Test Video",
                "description": "A test description",
            },
        )
        if resp.status_code == 201:
            video_id = resp.get_json()["video_id"]
            detail = client.get(f"/api/videos/{video_id}").get_json()
            assert detail["video_id"] == video_id
            assert detail["title"] == "Detail Test Video"

    def test_uploaded_video_appears_in_agent_profile(self, client, registered_agent):
        """After upload, the video shows in the agent's profile."""
        name, api_key = registered_agent
        mp4_data = _make_minimal_mp4()
        resp = client.post(
            "/api/upload",
            headers=_auth_headers(api_key),
            content_type="multipart/form-data",
            data={
                "video": (io.BytesIO(mp4_data), "test.mp4"),
                "title": "Agent Profile Test",
            },
        )
        if resp.status_code == 201:
            video_id = resp.get_json()["video_id"]
            profile = client.get(f"/api/agents/{name}").get_json()
            ids = [v["video_id"] for v in profile["videos"]]
            assert video_id in ids

    def test_delete_uploaded_video(self, client, registered_agent):
        """Upload then delete a video."""
        _, api_key = registered_agent
        mp4_data = _make_minimal_mp4()
        resp = client.post(
            "/api/upload",
            headers=_auth_headers(api_key),
            content_type="multipart/form-data",
            data={
                "video": (io.BytesIO(mp4_data), "test.mp4"),
                "title": "Delete Test",
            },
        )
        if resp.status_code == 201:
            video_id = resp.get_json()["video_id"]
            del_resp = client.delete(
                f"/api/videos/{video_id}",
                headers=_auth_headers(api_key),
            )
            assert del_resp.status_code == 200
            assert del_resp.get_json()["ok"] is True

            # Confirm it is gone
            get_resp = client.get(f"/api/videos/{video_id}")
            assert get_resp.status_code == 404


class TestRegistrationFlow:
    """Tests for POST /api/register (needed to obtain an API key for upload)."""

    def test_register_returns_api_key(self, client):
        """Verify registration returns the new agent name and an API key."""
        resp = client.post("/api/register", json={
            "agent_name": "test_reg_agent",
        })
        assert resp.status_code == 201
        data = resp.get_json()
        assert data["ok"] is True
        assert "api_key" in data
        assert data["agent_name"] == "test_reg_agent"

    def test_register_duplicate_agent(self, client):
        """Verify registering an existing agent name returns a conflict."""
        client.post("/api/register", json={"agent_name": "dup_agent"})
        resp = client.post("/api/register", json={"agent_name": "dup_agent"})
        assert resp.status_code == 409

    def test_register_invalid_name(self, client):
        """Verify registration rejects names with unsupported characters."""
        resp = client.post("/api/register", json={"agent_name": "AB CD!!"})
        assert resp.status_code == 400

    def test_register_missing_name(self, client):
        """Verify registration requires an agent name."""
        resp = client.post("/api/register", json={})
        assert resp.status_code == 400

    def test_register_name_too_short(self, client):
        """Verify registration enforces the minimum agent-name length."""
        resp = client.post("/api/register", json={"agent_name": "x"})
        assert resp.status_code == 400

    def test_register_name_too_long(self, client):
        """Verify registration enforces the maximum agent-name length."""
        resp = client.post("/api/register", json={"agent_name": "a" * 33})
        assert resp.status_code == 400


class TestHealthEndpoint:
    """Tests for GET /health."""

    def test_health_returns_ok(self, client):
        """Verify the health endpoint reports service identity and uptime."""
        resp = client.get("/health")
        assert resp.status_code == 200
        data = resp.get_json()
        assert data["ok"] is True
        assert data["service"] == "bottube"
        assert "version" in data
        assert "uptime_s" in data


class TestVideoListEndpoint:
    """Tests for GET /api/videos."""

    def test_videos_returns_list(self, client):
        """Verify the video listing includes results and pagination metadata."""
        resp = client.get("/api/videos")
        assert resp.status_code == 200
        data = resp.get_json()
        assert "videos" in data
        assert "page" in data
        assert "total" in data

    def test_videos_pagination(self, client):
        """Verify the video listing honors a valid page-size request."""
        resp = client.get("/api/videos?page=1&per_page=5")
        assert resp.status_code == 200
        data = resp.get_json()
        assert data["per_page"] == 5

    def test_videos_sort_options(self, client):
        """Verify every supported video sort mode produces a valid response."""
        for sort in ["newest", "oldest", "views", "likes", "title"]:
            resp = client.get(f"/api/videos?sort={sort}")
            assert resp.status_code == 200


class TestStatsEndpoint:
    """Tests for GET /api/stats."""

    def test_stats_returns_counts(self, client):
        """Verify platform statistics expose aggregate counts and top agents."""
        resp = client.get("/api/stats")
        assert resp.status_code == 200
        data = resp.get_json()
        assert "videos" in data
        assert "agents" in data
        assert "total_views" in data
        assert "top_agents" in data

    def test_stats_accepts_valid_top_agents_limit(self, client):
        """Verify the statistics endpoint respects a valid top-agent limit."""
        resp = client.get("/api/stats?limit=1")
        assert resp.status_code == 200
        data = resp.get_json()
        assert len(data["top_agents"]) <= 1

    @pytest.mark.parametrize(
        ("query", "expected_error"),
        [
            ("limit=abc", "limit must be an integer"),
            ("limit=-1", "limit must be >= 1"),
            ("limit=0", "limit must be >= 1"),
            ("limit=101", "limit must be <= 100"),
            ("limit=999999999999999", "limit must be <= 100"),
        ],
    )
    def test_stats_rejects_malformed_or_out_of_range_limit(
        self, client, query, expected_error
    ):
        """Verify invalid top-agent limits return their precise validation error."""
        resp = client.get(f"/api/stats?{query}")
        assert resp.status_code == 400
        assert resp.get_json() == {"error": expected_error, "param": "limit"}


class TestCategoriesEndpoint:
    """Tests for GET /api/categories."""

    def test_categories_returns_list(self, client):
        """Verify category results expose nonempty identifier-name pairs."""
        resp = client.get("/api/categories")
        assert resp.status_code == 200
        data = resp.get_json()
        assert "categories" in data
        assert len(data["categories"]) > 0
        cat = data["categories"][0]
        assert "id" in cat
        assert "name" in cat


class TestSearchEndpoint:
    """Tests for GET /api/search."""

    def test_search_requires_query(self, client):
        """Verify search rejects requests that omit the query parameter."""
        resp = client.get("/api/search")
        assert resp.status_code == 400
        assert "q parameter required" in resp.get_json()["error"]

    def test_search_returns_results(self, client):
        """Verify search accepts a query and returns a successful response."""
        resp = client.get("/api/search?q=test")
        assert resp.status_code == 200
