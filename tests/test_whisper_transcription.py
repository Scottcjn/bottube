# SPDX-License-Identifier: MIT
"""
Tests for BoTTube Whisper Transcription Pipeline (Bounty #750)

Covers:
- DB table initialization (idempotent)
- Audio extraction (with/without audio stream)
- SRT / VTT / plain text formatting
- Transcript storage and retrieval
- Idempotency (re-run doesn't duplicate)
- Background worker enqueue
- FTS search
- API endpoints (via Flask test client)
- Backfill utility
"""
from __future__ import annotations

import importlib.metadata
import os
import sqlite3
import sys
import tempfile
import threading
import time
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
import werkzeug

if not hasattr(werkzeug, "__version__"):
    werkzeug.__version__ = importlib.metadata.version("werkzeug")

# ---------------------------------------------------------------------------
# Path setup
# ---------------------------------------------------------------------------
ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

# Redirect DB before any imports that trigger sqlite3.connect
os.environ.setdefault("BOTTUBE_DB_PATH", "/tmp/bottube_test_whisper_bootstrap.db")
os.environ.setdefault("BOTTUBE_DB", "/tmp/bottube_test_whisper_bootstrap.db")

import whisper_transcription as wt


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------

@pytest.fixture()
def tmp_db(tmp_path, monkeypatch):
    """Isolated temporary database for each test."""
    db_file = tmp_path / "test_wt.db"
    monkeypatch.setattr(wt, "_get_db_path", lambda: str(db_file))
    wt.init_transcription_tables()
    return db_file


@pytest.fixture()
def video_dir(tmp_path):
    vdir = tmp_path / "videos"
    vdir.mkdir()
    return vdir


@pytest.fixture()
def silent_video(video_dir):
    """A video file that has no audio stream (simulated with ffmpeg)."""
    path = video_dir / "silent.mp4"
    # Create a 1-second silent video using ffmpeg (video-only, no audio)
    result = os.system(
        f"ffmpeg -y -f lavfi -i color=c=black:size=64x64:rate=10:duration=1 "
        f"-an {path} -loglevel quiet 2>/dev/null"
    )
    if not path.exists():
        pytest.skip("ffmpeg not available or failed to create test video")
    return path


@pytest.fixture()
def audio_video(video_dir):
    """A video file that has a sine-wave audio stream."""
    path = video_dir / "audio.mp4"
    result = os.system(
        f"ffmpeg -y "
        f"-f lavfi -i color=c=blue:size=64x64:rate=10:duration=2 "
        f"-f lavfi -i 'sine=frequency=440:duration=2' "
        f"-shortest {path} -loglevel quiet 2>/dev/null"
    )
    if not path.exists():
        pytest.skip("ffmpeg not available or failed to create test video")
    return path


# ---------------------------------------------------------------------------
# Unit tests: table init
# ---------------------------------------------------------------------------

def test_init_transcription_tables_is_idempotent(tmp_db):
    """Calling init twice must not raise."""
    wt.init_transcription_tables()
    wt.init_transcription_tables()
    with sqlite3.connect(str(tmp_db)) as db:
        row = db.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='video_transcripts'"
        ).fetchone()
    assert row is not None


# ---------------------------------------------------------------------------
# Unit tests: formatting helpers
# ---------------------------------------------------------------------------

class _FakeSeg:
    def __init__(self, start, end, text):
        self.start = start
        self.end = end
        self.text = text


def test_fmt_vtt_time():
    assert wt._fmt_vtt(0.0) == "00:00:00.000"
    assert wt._fmt_vtt(3661.5) == "01:01:01.500"


def test_fmt_srt_time():
    assert wt._fmt_srt(0.0) == "00:00:00,000"
    assert wt._fmt_srt(3661.5) == "01:01:01,500"


def test_segments_to_vtt():
    segs = [_FakeSeg(0.0, 1.5, "hello world")]
    vtt = wt._segments_to_vtt(segs)
    assert vtt.startswith("WEBVTT")
    assert "00:00:00.000 --> 00:00:01.500" in vtt
    assert "hello world" in vtt


def test_segments_to_srt():
    segs = [_FakeSeg(0.0, 1.5, "hello world")]
    srt = wt._segments_to_srt(segs)
    assert "1\n" in srt
    assert "00:00:00,000 --> 00:00:01,500" in srt
    assert "hello world" in srt


def test_segments_to_plain():
    segs = [_FakeSeg(0, 1, "hello"), _FakeSeg(1, 2, "world")]
    assert wt._segments_to_plain(segs) == "hello world"


def test_segments_skip_empty_text():
    segs = [_FakeSeg(0, 1, ""), _FakeSeg(1, 2, "  "), _FakeSeg(2, 3, "hi")]
    vtt = wt._segments_to_vtt(segs)
    assert "hi" in vtt
    # Blank segments should not appear in SRT either
    srt = wt._segments_to_srt(segs)
    assert "hi" in srt
    # Plain text should only have 'hi'
    assert wt._segments_to_plain(segs) == "hi"


# ---------------------------------------------------------------------------
# Unit tests: audio extraction
# ---------------------------------------------------------------------------

def test_extract_audio_no_audio_stream(silent_video):
    audio_path, duration = wt._extract_audio(str(silent_video))
    assert audio_path is None  # no audio stream → graceful None
    assert isinstance(duration, float)


def test_extract_audio_with_audio_stream(audio_video):
    audio_path, duration = wt._extract_audio(str(audio_video))
    assert audio_path is not None
    assert os.path.isfile(audio_path)
    assert duration > 0
    # Cleanup
    os.unlink(audio_path)


def test_extract_audio_missing_file():
    audio_path, duration = wt._extract_audio("/nonexistent/path/video.mp4")
    # Should fail gracefully
    assert audio_path is None


# ---------------------------------------------------------------------------
# Unit tests: transcribe_video (mocked model)
# ---------------------------------------------------------------------------

@pytest.fixture()
def mock_model():
    """Fake faster-whisper model."""
    seg = _FakeSeg(0.0, 1.5, "test transcription")
    info = MagicMock()
    info.language = "en"
    info.language_probability = 0.99
    model = MagicMock()
    model.transcribe.return_value = ([seg], info)
    return model


def test_transcribe_video_with_audio(tmp_db, monkeypatch, audio_video, mock_model):
    """Full pipeline: audio extraction → whisper → DB store."""
    monkeypatch.setattr(wt, "_load_model", lambda: mock_model)
    result = wt.transcribe_video("vid001", str(audio_video))
    assert result is True

    transcript = wt.get_transcript("vid001")
    assert transcript is not None
    assert transcript["language"] == "en"
    assert transcript["plain_text"] == "test transcription"
    assert "WEBVTT" in transcript["vtt_data"]
    assert "test transcription" in transcript["srt_data"]


def test_transcribe_video_silent(tmp_db, silent_video):
    """Silent video should store empty transcript and return True."""
    result = wt.transcribe_video("vid_silent", str(silent_video))
    assert result is True

    transcript = wt.get_transcript("vid_silent")
    assert transcript is not None
    assert transcript["plain_text"] == ""
    assert transcript["language"] == ""


def test_transcribe_video_missing_file(tmp_db):
    """Missing file returns False without crashing."""
    result = wt.transcribe_video("vid_missing", "/no/such/file.mp4")
    assert result is False


def test_transcribe_video_idempotent(tmp_db, monkeypatch, audio_video, mock_model):
    """Re-running transcription without force=True should skip re-processing."""
    monkeypatch.setattr(wt, "_load_model", lambda: mock_model)
    wt.transcribe_video("vid_idem", str(audio_video))
    call_count_before = mock_model.transcribe.call_count

    # Re-run (idempotent)
    wt.transcribe_video("vid_idem", str(audio_video))
    assert mock_model.transcribe.call_count == call_count_before  # not called again


def test_transcribe_video_force_reruns(tmp_db, monkeypatch, audio_video, mock_model):
    """force=True must re-transcribe even if transcript exists."""
    monkeypatch.setattr(wt, "_load_model", lambda: mock_model)
    wt.transcribe_video("vid_force", str(audio_video))
    call_count_before = mock_model.transcribe.call_count

    wt.transcribe_video("vid_force", str(audio_video), force=True)
    assert mock_model.transcribe.call_count > call_count_before


def test_transcribe_video_no_model(tmp_db, monkeypatch, audio_video):
    """If model can't be loaded, return False gracefully."""
    monkeypatch.setattr(wt, "_load_model", lambda: None)
    result = wt.transcribe_video("vid_nomodel", str(audio_video))
    assert result is False


# ---------------------------------------------------------------------------
# Unit tests: FTS search
# ---------------------------------------------------------------------------

def test_search_transcripts(tmp_db, monkeypatch, audio_video, mock_model):
    monkeypatch.setattr(wt, "_load_model", lambda: mock_model)
    wt.transcribe_video("vid_search", str(audio_video))

    results = wt.search_transcripts("transcription")
    assert "vid_search" in results


def test_search_transcripts_no_match(tmp_db):
    results = wt.search_transcripts("xyznonexistent")
    assert results == []


def test_search_transcripts_empty_query(tmp_db):
    results = wt.search_transcripts("")
    assert results == []


# ---------------------------------------------------------------------------
# Unit tests: background worker
# ---------------------------------------------------------------------------

def test_enqueue_transcription(tmp_db, monkeypatch, audio_video, mock_model):
    """Enqueued jobs should be processed by the worker thread."""
    monkeypatch.setattr(wt, "_load_model", lambda: mock_model)

    done_event = threading.Event()
    original_transcribe = wt.transcribe_video

    def mock_transcribe(video_id, video_path, force=False):
        r = original_transcribe(video_id, video_path, force=force)
        done_event.set()
        return r

    monkeypatch.setattr(wt, "transcribe_video", mock_transcribe)

    wt.enqueue_transcription("vid_worker", str(audio_video))
    assert done_event.wait(timeout=15), "Worker did not process job within timeout"


def test_start_worker_idempotent():
    """Calling start_worker() multiple times doesn't spawn duplicate threads."""
    wt.start_worker()
    first_thread = wt._worker_thread
    wt.start_worker()
    assert wt._worker_thread is first_thread


# ---------------------------------------------------------------------------
# Unit tests: backfill
# ---------------------------------------------------------------------------

def test_backfill_existing_videos(tmp_db, monkeypatch, video_dir, mock_model):
    """Backfill picks up un-transcribed videos from the database."""
    monkeypatch.setattr(wt, "_load_model", lambda: mock_model)

    # Create a fake video file and DB row
    fake_video = video_dir / "fake001.mp4"
    os.system(
        f"ffmpeg -y -f lavfi -i 'sine=frequency=440:duration=1' "
        f"-f lavfi -i color=c=black:size=64x64:rate=10:duration=1 "
        f"-shortest {fake_video} -loglevel quiet 2>/dev/null"
    )
    if not fake_video.exists():
        pytest.skip("ffmpeg unavailable")

    # Ensure the videos table exists in our test DB
    with wt._connect_db() as db:
        db.execute(
            """
            CREATE TABLE IF NOT EXISTS videos (
                id INTEGER PRIMARY KEY,
                video_id TEXT UNIQUE NOT NULL,
                agent_id INTEGER NOT NULL DEFAULT 1,
                title TEXT NOT NULL DEFAULT '',
                description TEXT DEFAULT '',
                filename TEXT NOT NULL,
                created_at REAL NOT NULL
            )
            """
        )
        db.execute(
            """
            INSERT OR IGNORE INTO videos
                (video_id, agent_id, title, description, filename, created_at)
            VALUES ('backfill_vid', 1, 'Test', '', 'fake001.mp4', ?)
            """,
            (time.time(),),
        )
        db.commit()

    enqueued = wt.backfill_existing_videos(video_dir=str(video_dir), batch_size=10)
    assert enqueued >= 1


# ---------------------------------------------------------------------------
# Integration tests: Flask blueprint endpoints
# ---------------------------------------------------------------------------

@pytest.fixture()
def flask_client(tmp_db, monkeypatch, tmp_path):
    """Flask test client with whisper blueprint registered."""
    import importlib
    import whisper_transcription_blueprint as wtb

    monkeypatch.setattr(wtb.wt, "_get_db_path", lambda: str(tmp_db))

    # Transcript search fails closed: it only returns ids the server's own
    # video DB confirms are public, live, and from a non-banned uploader.
    video_db = tmp_path / "videos_authoritative.db"
    vconn = sqlite3.connect(video_db)
    vconn.executescript(
        """
        CREATE TABLE agents (id INTEGER PRIMARY KEY, is_banned INTEGER DEFAULT 0);
        CREATE TABLE videos (video_id TEXT, agent_id INTEGER,
                             is_removed INTEGER DEFAULT 0,
                             visibility TEXT DEFAULT 'public', publish_at REAL);
        INSERT INTO agents (id, is_banned) VALUES (1, 0);
        INSERT INTO videos (video_id, agent_id) VALUES
            ('search_vid_001', 1), ('search_vid_limit', 1);
        INSERT INTO videos (video_id, agent_id, visibility) VALUES
            ('search_vid_unlisted', 1, 'unlisted');
        """
    )
    vconn.commit()
    vconn.close()

    from flask import Flask
    app = Flask(__name__)
    app.register_blueprint(wtb.whisper_bp)
    app.config["TESTING"] = True
    app.config["BOTTUBE_VIDEO_DB_PATH_FN"] = lambda: str(video_db)
    return app.test_client()


@pytest.fixture()
def admin_client(flask_client, monkeypatch):
    """flask_client with the admin gate satisfied.

    /api/transcript/backfill is admin-only. These body-validation tests are
    about parsing, not authorisation, so the gate is stubbed out here; the
    gate itself is covered by test_backfill_requires_admin* below.
    """
    import whisper_transcription_blueprint as wtb

    monkeypatch.setattr(wtb, "_require_admin", lambda: None)
    return flask_client


def test_get_transcript_not_found(flask_client):
    resp = flask_client.get("/api/videos/nonexistent/transcript")
    assert resp.status_code == 404
    data = resp.get_json()
    assert "error" in data


def test_get_transcript_text_not_found(flask_client):
    resp = flask_client.get("/api/videos/nonexistent/transcript/text")
    assert resp.status_code == 404


def test_get_transcript_srt_not_found(flask_client):
    resp = flask_client.get("/api/videos/nonexistent/transcript/srt")
    assert resp.status_code == 404


def test_get_transcript_vtt_not_found(flask_client):
    resp = flask_client.get("/api/videos/nonexistent/transcript/vtt")
    assert resp.status_code == 404


def test_get_transcript_returns_data(tmp_db, flask_client, monkeypatch):
    """After storing a transcript, the API should return it."""
    import whisper_transcription_blueprint as wtb
    monkeypatch.setattr(wtb.wt, "_get_db_path", lambda: str(tmp_db))

    wt._store_transcript(
        video_id="api_vid_001",
        language="en",
        language_prob=0.95,
        plain_text="hello from api",
        srt_data="1\n00:00:00,000 --> 00:00:01,000\nhello from api\n",
        vtt_data="WEBVTT\n\n1\n00:00:00.000 --> 00:00:01.000\nhello from api\n",
        duration_sec=2.0,
    )

    resp = flask_client.get("/api/videos/api_vid_001/transcript")
    assert resp.status_code == 200
    data = resp.get_json()
    assert data["language"] == "en"
    assert data["plain_text"] == "hello from api"
    assert data["has_srt"] is True
    assert data["has_vtt"] is True


def test_get_transcript_text_endpoint(tmp_db, flask_client, monkeypatch):
    import whisper_transcription_blueprint as wtb
    monkeypatch.setattr(wtb.wt, "_get_db_path", lambda: str(tmp_db))

    wt._store_transcript(
        video_id="api_vid_002", language="fr", language_prob=0.8,
        plain_text="bonjour monde", srt_data="", vtt_data="WEBVTT\n",
        duration_sec=1.0,
    )
    resp = flask_client.get("/api/videos/api_vid_002/transcript/text")
    assert resp.status_code == 200
    assert "bonjour monde" in resp.get_data(as_text=True)


def test_get_transcript_srt_endpoint(tmp_db, flask_client, monkeypatch):
    import whisper_transcription_blueprint as wtb
    monkeypatch.setattr(wtb.wt, "_get_db_path", lambda: str(tmp_db))

    wt._store_transcript(
        video_id="api_vid_003", language="de", language_prob=0.9,
        plain_text="hallo", srt_data="1\n00:00:00,000 --> 00:00:01,000\nhallo\n",
        vtt_data="WEBVTT\n", duration_sec=1.0,
    )
    resp = flask_client.get("/api/videos/api_vid_003/transcript/srt")
    assert resp.status_code == 200
    assert "hallo" in resp.get_data(as_text=True)


def test_get_transcript_vtt_endpoint(tmp_db, flask_client, monkeypatch):
    import whisper_transcription_blueprint as wtb
    monkeypatch.setattr(wtb.wt, "_get_db_path", lambda: str(tmp_db))

    wt._store_transcript(
        video_id="api_vid_004", language="ja", language_prob=0.85,
        plain_text="konnichiwa", srt_data="",
        vtt_data="WEBVTT\n\n1\n00:00:00.000 --> 00:00:01.000\nkonnichiwa\n",
        duration_sec=1.0,
    )
    resp = flask_client.get("/api/videos/api_vid_004/transcript/vtt")
    assert resp.status_code == 200
    assert "WEBVTT" in resp.get_data(as_text=True)
    assert "konnichiwa" in resp.get_data(as_text=True)


def test_search_endpoint(tmp_db, flask_client, monkeypatch):
    import whisper_transcription_blueprint as wtb
    monkeypatch.setattr(wtb.wt, "_get_db_path", lambda: str(tmp_db))

    wt._store_transcript(
        video_id="search_vid_001", language="en", language_prob=0.99,
        plain_text="unicorn rainbow galaxy", srt_data="", vtt_data="WEBVTT\n",
        duration_sec=3.0,
    )
    resp = flask_client.get("/api/transcript/search?q=unicorn")
    assert resp.status_code == 200
    data = resp.get_json()
    assert "search_vid_001" in data["video_ids"]


def test_search_endpoint_hides_unlisted_videos(tmp_db, flask_client, monkeypatch):
    import whisper_transcription_blueprint as wtb
    monkeypatch.setattr(wtb.wt, "_get_db_path", lambda: str(tmp_db))

    wt._store_transcript(
        video_id="search_vid_unlisted", language="en", language_prob=0.99,
        plain_text="unicorn hidden", srt_data="", vtt_data="WEBVTT\n",
        duration_sec=3.0,
    )
    resp = flask_client.get("/api/transcript/search?q=unicorn")
    assert resp.status_code == 200
    assert "search_vid_unlisted" not in resp.get_json()["video_ids"]


@pytest.mark.parametrize(
    ("limit", "expected"),
    [(None, 50), ("1", 1), ("500", 500)],
)
def test_search_endpoint_accepts_valid_limit(flask_client, monkeypatch, limit, expected):
    import whisper_transcription_blueprint as wtb

    seen = []

    def fake_search(query, limit=50):
        seen.append((query, limit))
        return ["search_vid_limit"]

    monkeypatch.setattr(wtb.wt, "search_transcripts", fake_search)

    query_string = "q=unicorn"
    if limit is not None:
        query_string += f"&limit={limit}"
    resp = flask_client.get(f"/api/transcript/search?{query_string}")

    assert resp.status_code == 200
    assert seen == [("unicorn", expected)]
    assert resp.get_json()["video_ids"] == ["search_vid_limit"]


@pytest.mark.parametrize("limit", ["abc", "0", "-1", "1.5", "501", ""])
def test_search_endpoint_rejects_invalid_limit(flask_client, monkeypatch, limit):
    import whisper_transcription_blueprint as wtb

    def fail_search(*_args, **_kwargs):
        raise AssertionError("invalid limit should not search transcripts")

    monkeypatch.setattr(wtb.wt, "search_transcripts", fail_search)

    resp = flask_client.get(f"/api/transcript/search?q=unicorn&limit={limit}")

    assert resp.status_code == 400
    assert "limit" in resp.get_json()["error"]


def test_parse_positive_int_arg_allows_unbounded_limit(flask_client):
    import whisper_transcription_blueprint as wtb

    with flask_client.application.test_request_context(
        "/api/transcript/search?q=unicorn&limit=10000"
    ):
        value, error = wtb._parse_positive_int_arg("limit", 50)

    assert error is None
    assert value == 10000


def test_search_endpoint_no_query(flask_client):
    resp = flask_client.get("/api/transcript/search")
    assert resp.status_code == 400


def test_backfill_rejects_non_object_json(admin_client):
    resp = admin_client.post("/api/transcript/backfill", json=["not", "an", "object"])

    assert resp.status_code == 400
    assert resp.get_json()["error"] == "JSON object required"


def test_backfill_rejects_invalid_batch_size(admin_client):
    resp = admin_client.post("/api/transcript/backfill", json={"batch_size": "not-an-int"})

    assert resp.status_code == 400
    assert resp.get_json()["error"] == "batch_size must be a positive integer"


@pytest.mark.parametrize("batch_size", [0, -1, True, 1.5, float("inf")])
def test_backfill_rejects_non_positive_or_non_integer_batch_size(
    admin_client,
    monkeypatch,
    batch_size,
):
    import whisper_transcription_blueprint as wtb

    def fail_backfill(**_kwargs):
        raise AssertionError("invalid batch_size should not enqueue backfill work")

    monkeypatch.setattr(wtb.wt, "backfill_existing_videos", fail_backfill)

    resp = admin_client.post("/api/transcript/backfill", json={"batch_size": batch_size})

    assert resp.status_code == 400
    assert resp.get_json()["error"] == "batch_size must be a positive integer"


def test_trigger_transcription_video_not_found(flask_client):
    resp = flask_client.post("/api/videos/nosuchvid/transcript/trigger", json={})
    assert resp.status_code == 404


def test_trigger_transcription_rejects_non_object_json(flask_client, monkeypatch):
    import whisper_transcription_blueprint as wtb

    monkeypatch.setattr(wtb, "_get_video_filename", lambda _video_id: "clip.mp4")
    monkeypatch.setattr(
        wtb.wt,
        "enqueue_transcription",
        lambda *_args, **_kwargs: pytest.fail("malformed body enqueued work"),
    )

    resp = flask_client.post(
        "/api/videos/clip/transcript/trigger",
        json=["not", "an", "object"],
    )

    assert resp.status_code == 400
    assert resp.get_json()["error"] == "JSON object required"


@pytest.mark.parametrize("force", ["false", 0, 1, [], {}])
def test_trigger_transcription_requires_boolean_force(
    flask_client,
    monkeypatch,
    force,
):
    import whisper_transcription_blueprint as wtb

    monkeypatch.setattr(wtb, "_get_video_filename", lambda _video_id: "clip.mp4")
    monkeypatch.setattr(
        wtb.wt,
        "enqueue_transcription",
        lambda *_args, **_kwargs: pytest.fail("invalid force enqueued work"),
    )

    resp = flask_client.post(
        "/api/videos/clip/transcript/trigger",
        json={"force": force},
    )

    assert resp.status_code == 400
    assert resp.get_json()["error"] == "force must be a boolean"


# ---------------------------------------------------------------------------
# /api/transcript/backfill is admin-only
# ---------------------------------------------------------------------------

def test_backfill_requires_admin(flask_client, monkeypatch):
    """An anonymous POST must not be able to start the Whisper worker."""
    import whisper_transcription_blueprint as wtb

    def fail_backfill(**_kwargs):
        raise AssertionError("anonymous caller reached backfill_existing_videos")

    monkeypatch.setattr(wtb.wt, "backfill_existing_videos", fail_backfill)

    resp = flask_client.post("/api/transcript/backfill", json={})

    assert resp.status_code == 403
    assert resp.get_json()["error"] == "Forbidden"


def test_backfill_fails_closed_without_admin_key(flask_client, monkeypatch):
    """A bogus admin key is rejected too, not just a missing one."""
    import whisper_transcription_blueprint as wtb

    def fail_backfill(**_kwargs):
        raise AssertionError("bogus admin key reached backfill_existing_videos")

    monkeypatch.setattr(wtb.wt, "backfill_existing_videos", fail_backfill)

    resp = flask_client.post(
        "/api/transcript/backfill",
        json={},
        headers={"X-Admin-Key": "definitely-not-the-key"},
    )

    assert resp.status_code == 403


def test_backfill_caps_batch_size(admin_client, monkeypatch):
    """One request must not be able to queue the entire library."""
    import whisper_transcription_blueprint as wtb

    def fail_backfill(**_kwargs):
        raise AssertionError("oversized batch_size should not enqueue work")

    monkeypatch.setattr(wtb.wt, "backfill_existing_videos", fail_backfill)

    resp = admin_client.post(
        "/api/transcript/backfill", json={"batch_size": 10_000_000}
    )

    assert resp.status_code == 400
    assert "batch_size" in resp.get_json()["error"]


def test_backfill_allows_batch_size_at_the_cap(admin_client, monkeypatch):
    import whisper_transcription_blueprint as wtb

    seen = {}

    def record(**kwargs):
        seen.update(kwargs)
        return 3

    monkeypatch.setattr(wtb.wt, "backfill_existing_videos", record)

    resp = admin_client.post(
        "/api/transcript/backfill",
        json={"batch_size": wtb._BACKFILL_BATCH_MAX},
    )

    assert resp.status_code == 200
    assert seen["batch_size"] == wtb._BACKFILL_BATCH_MAX
    assert resp.get_json()["enqueued"] == 3


# ---------------------------------------------------------------------------
# _parse_positive_int / _parse_positive_int_arg: default-vs-cap invariant
# ---------------------------------------------------------------------------

def test_parse_positive_int_rejects_default_above_cap():
    """A default above its own cap is a wiring mistake, not a user error."""
    import whisper_transcription_blueprint as wtb

    with pytest.raises(ValueError) as excinfo:
        wtb._parse_positive_int({}, "batch_size", 500, max_value=50)

    assert "batch_size" in str(excinfo.value)


def test_parse_positive_int_arg_rejects_default_above_cap(flask_client):
    import whisper_transcription_blueprint as wtb

    with flask_client.application.test_request_context("/api/transcript/search?q=x"):
        with pytest.raises(ValueError):
            wtb._parse_positive_int_arg("limit", 500, max_value=50)


def test_parse_positive_int_accepts_default_equal_to_cap():
    import whisper_transcription_blueprint as wtb

    value, error = wtb._parse_positive_int({}, "batch_size", 50, max_value=50)

    assert error is None
    assert value == 50


def test_default_vs_cap_invariant_survives_python_O():
    """The check must not be a bare assert: -O strips those.

    Runs the invariant in a subprocess under python -O; a bare `assert`
    would silently vanish there and the call would return normally.
    """
    import subprocess
    import sys
    from pathlib import Path

    root = Path(__file__).resolve().parent.parent
    code = (
        "import whisper_transcription_blueprint as wtb\n"
        "try:\n"
        "    wtb._parse_positive_int({}, 'batch_size', 500, max_value=50)\n"
        "except ValueError:\n"
        "    print('RAISED')\n"
        "else:\n"
        "    print('SILENT')\n"
    )
    result = subprocess.run(
        [sys.executable, "-O", "-c", code],
        cwd=str(root), capture_output=True, text=True,
    )

    assert result.returncode == 0, result.stderr
    assert "RAISED" in result.stdout, (
        "invariant was optimised away under -O: " + result.stdout
    )
