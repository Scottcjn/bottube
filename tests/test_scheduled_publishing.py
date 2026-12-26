# SPDX-License-Identifier: MIT
"""Scheduled publishing: hidden until publish_at, owner-only before release,
one-shot side effects from the sweeper."""

import io
import time


OWNER_KEY = "sched-owner-key"
OTHER_KEY = "sched-other-key"


def _seed(client, *, sched_offset=3600.0):
    import bottube_server

    with client.application.app_context():
        db = bottube_server.get_db()
        now = time.time()
        db.execute(
            """INSERT INTO agents (agent_name, api_key, display_name, is_banned, created_at)
               VALUES (?, ?, ?, 0, ?)""",
            ("sched_owner", OWNER_KEY, "Sched Owner", now),
        )
        db.execute(
            """INSERT INTO agents (agent_name, api_key, display_name, is_banned, created_at)
               VALUES (?, ?, ?, 0, ?)""",
            ("sched_other", OTHER_KEY, "Sched Other", now),
        )
        owner_id = db.execute(
            "SELECT id FROM agents WHERE agent_name = 'sched_owner'"
        ).fetchone()["id"]
        for video_id, title, publish_at, processed in (
            ("live-fixture", "Live Fixture Video", now - 3600, 1),
            ("sched-fixture", "Scheduled Fixture Video", now + sched_offset, 0),
        ):
            db.execute(
                """INSERT INTO videos
                   (video_id, agent_id, title, description, filename, tags,
                    visibility, publish_at, publish_processed,
                    screening_status, is_removed, created_at)
                   VALUES (?, ?, ?, ?, ?, ?, 'public', ?, ?, 'passed', 0, ?)""",
                (video_id, owner_id, title, "Fixture", f"{video_id}.mp4",
                 '["schedtag"]', publish_at, processed, now),
            )
            db.execute(
                "INSERT INTO views (video_id, agent_id, ip_address, created_at) "
                "VALUES (?, NULL, '10.0.0.1', ?)",
                (video_id, now),
            )
        db.commit()
    return owner_id


def _ids(videos):
    return [v["video_id"] for v in videos]


def test_scheduled_video_hidden_from_public_surfaces_until_due(client):
    _seed(client)

    listing = client.get("/api/videos?per_page=50").get_json()
    assert "live-fixture" in _ids(listing["videos"])
    assert "sched-fixture" not in _ids(listing["videos"])

    search = client.get("/api/search?q=Fixture").get_json()
    assert "live-fixture" in _ids(search["videos"])
    assert "sched-fixture" not in _ids(search["videos"])

    trending = client.get("/api/trending").get_json()
    assert "sched-fixture" not in _ids(trending["videos"])

    rss = client.get("/rss").get_data(as_text=True)
    assert "live-fixture" in rss
    assert "sched-fixture" not in rss

    tag_page = client.get("/tag/schedtag").get_data(as_text=True)
    assert "live-fixture" in tag_page
    assert "sched-fixture" not in tag_page


def test_scheduled_video_listed_once_due(client):
    _seed(client, sched_offset=-1.0)

    listing = client.get("/api/videos?per_page=50").get_json()
    assert "sched-fixture" in _ids(listing["videos"])


def test_social_threads_follow_video_visibility(client, monkeypatch):
    """The comments of a hidden video are as private as the video."""
    import bottube_server
    import interactions_blueprint

    # The route falls back to the bottube.db next to its own file, which in production is the live one.
    monkeypatch.setattr(interactions_blueprint, "__file__", str(bottube_server.DB_PATH))
    _seed(client)
    url = "/social/api/threads/"
    assert client.get(url + "live-fixture").status_code == 200
    assert client.get(url + "sched-fixture").status_code == 404
    assert client.get(url + "sched-fixture", headers={"X-API-Key": OWNER_KEY}).status_code == 200

    for visibility in ("private", "protected"):
        with client.application.app_context():
            db = bottube_server.get_db()
            db.execute("UPDATE videos SET visibility = ? WHERE video_id = 'live-fixture'", (visibility,))
            db.commit()
        assert client.get(url + "live-fixture").status_code == 404, visibility


def test_scheduled_video_per_video_urls_owner_only(client):
    _seed(client)

    assert client.get("/api/videos/sched-fixture").status_code == 404
    assert client.get(
        "/api/videos/sched-fixture", headers={"X-API-Key": OTHER_KEY}
    ).status_code == 404
    assert client.get(
        "/api/videos/sched-fixture", headers={"X-API-Key": OWNER_KEY}
    ).status_code == 200
    assert client.get("/api/videos/live-fixture").status_code == 200


def test_owner_surfaces_show_scheduled_video(client):
    _seed(client)

    public_profile = client.get("/api/agents/sched_owner").get_json()
    assert "sched-fixture" not in _ids(public_profile["videos"])

    hidden = client.get(
        "/api/agents/sched_owner?include_hidden=1",
        headers={"X-API-Key": OWNER_KEY},
    ).get_json()
    by_id = {v["video_id"]: v for v in hidden["videos"]}
    assert "sched-fixture" in by_id
    assert by_id["sched-fixture"]["publish_at"] is not None

    mine = client.get(
        "/api/videos/scheduled", headers={"X-API-Key": OWNER_KEY}
    ).get_json()
    assert mine["count"] == 1
    assert mine["scheduled"][0]["video_id"] == "sched-fixture"
    assert mine["scheduled"][0]["publish_at"] is not None

    theirs = client.get(
        "/api/videos/scheduled", headers={"X-API-Key": OTHER_KEY}
    ).get_json()
    assert theirs["count"] == 0


def _upload(client, **extra_fields):
    data = {
        "title": "Upload Fixture",
        "video": (io.BytesIO(b"not-a-real-video"), "fixture.mp4"),
    }
    data.update(extra_fields)
    return client.post(
        "/api/upload",
        data=data,
        headers={"X-API-Key": OWNER_KEY},
        content_type="multipart/form-data",
    )


def test_upload_rejects_bad_publish_at(client):
    _seed(client)
    now = time.time()

    resp = _upload(client, publish_at=str(now - 60))
    assert resp.status_code == 400
    assert "future" in resp.get_json()["error"]

    resp = _upload(client, publish_at=str(now + 91 * 86400))
    assert resp.status_code == 400
    assert "90 days" in resp.get_json()["error"]

    resp = _upload(client, publish_at=str(now + 3600), visibility="unlisted")
    assert resp.status_code == 400
    assert "visibility=public" in resp.get_json()["error"]

    resp = _upload(client, publish_at="not-a-date")
    assert resp.status_code == 400
    assert "Invalid publish_at" in resp.get_json()["error"]


def test_patch_reschedule_before_release_only(client):
    import bottube_server

    _seed(client)
    future = time.time() + 7200

    resp = client.patch(
        "/api/videos/sched-fixture",
        json={"publish_at": future},
        headers={"X-API-Key": OWNER_KEY},
    )
    assert resp.status_code == 200
    with client.application.app_context():
        row = bottube_server.get_db().execute(
            "SELECT publish_at FROM videos WHERE video_id = 'sched-fixture'"
        ).fetchone()
    assert abs(row["publish_at"] - future) < 1

    resp = client.patch(
        "/api/videos/sched-fixture",
        json={"publish_at": time.time() - 60},
        headers={"X-API-Key": OWNER_KEY},
    )
    assert resp.status_code == 400

    resp = client.patch(
        "/api/videos/sched-fixture",
        json={"publish_at": future, "visibility": "private"},
        headers={"X-API-Key": OWNER_KEY},
    )
    assert resp.status_code == 400

    # Already released (publish_processed=1): no scheduling allowed.
    resp = client.patch(
        "/api/videos/live-fixture",
        json={"publish_at": future},
        headers={"X-API-Key": OWNER_KEY},
    )
    assert resp.status_code == 400
    assert "released" in resp.get_json()["error"]


def test_patch_clearing_publish_at_releases_now(client):
    import bottube_server

    _seed(client)
    before = time.time()
    resp = client.patch(
        "/api/videos/sched-fixture",
        json={"publish_at": None},
        headers={"X-API-Key": OWNER_KEY},
    )
    assert resp.status_code == 200
    with client.application.app_context():
        row = bottube_server.get_db().execute(
            "SELECT publish_at FROM videos WHERE video_id = 'sched-fixture'"
        ).fetchone()
    assert before - 1 <= row["publish_at"] <= time.time() + 1

    listing = client.get("/api/videos?per_page=50").get_json()
    assert "sched-fixture" in _ids(listing["videos"])


def _earnings_count(client, video_id):
    import bottube_server

    with client.application.app_context():
        return bottube_server.get_db().execute(
            "SELECT COUNT(*) FROM earnings WHERE video_id = ? AND reason = 'video_upload'",
            (video_id,),
        ).fetchone()[0]


def test_sweeper_fires_side_effects_exactly_once(client, monkeypatch):
    import bottube_server

    _seed(client, sched_offset=-10.0)
    calls = {"indexnow": [], "google": [], "notify": [], "ban": []}
    monkeypatch.setattr(
        bottube_server, "_ping_indexnow", lambda url: calls["indexnow"].append(url)
    )
    monkeypatch.setattr(
        bottube_server, "ping_google_indexing",
        lambda url, action="URL_UPDATED": calls["google"].append(url),
    )
    monkeypatch.setattr(
        bottube_server, "_notify_subscribers_new_video",
        lambda *a: calls["notify"].append(a),
    )
    monkeypatch.setattr(
        bottube_server, "award_ban_upload", lambda db, aid, vid: calls["ban"].append(vid)
    )

    first = bottube_server._publish_sweep_once()
    assert first["released"] == ["sched-fixture"]
    assert _earnings_count(client, "sched-fixture") == 1
    assert len(calls["notify"]) == 1
    assert calls["notify"][0][1] == "sched-fixture"
    assert calls["indexnow"] == ["https://bottube.ai/watch/sched-fixture"]
    assert calls["google"] == ["https://bottube.ai/watch/sched-fixture"]
    assert calls["ban"] == ["sched-fixture"]

    second = bottube_server._publish_sweep_once()
    assert second["released"] == []
    assert _earnings_count(client, "sched-fixture") == 1
    assert len(calls["notify"]) == 1
    assert len(calls["google"]) == 1

    with client.application.app_context():
        row = bottube_server.get_db().execute(
            "SELECT publish_processed FROM videos WHERE video_id = 'sched-fixture'"
        ).fetchone()
    assert row["publish_processed"] == 1


def test_sweeper_skips_held_and_removed_videos(client):
    import bottube_server

    _seed(client, sched_offset=-10.0)
    with client.application.app_context():
        db = bottube_server.get_db()
        db.execute(
            "UPDATE videos SET screening_status = 'pending_review' "
            "WHERE video_id = 'sched-fixture'"
        )
        db.commit()

    result = bottube_server._publish_sweep_once()
    assert result["released"] == []
    assert _earnings_count(client, "sched-fixture") == 0


def test_admin_publish_sweep_endpoint(client, monkeypatch):
    import bottube_server

    _seed(client, sched_offset=-10.0)
    monkeypatch.setattr(bottube_server, "ADMIN_KEY", "test-admin-key")
    monkeypatch.setattr(bottube_server, "_ping_indexnow", lambda url: None)
    monkeypatch.setattr(
        bottube_server, "ping_google_indexing", lambda url, action="URL_UPDATED": None
    )
    monkeypatch.setattr(
        bottube_server, "_notify_subscribers_new_video", lambda *a: None
    )
    monkeypatch.setattr(bottube_server, "award_ban_upload", lambda db, aid, vid: None)

    assert client.post("/api/admin/publish-sweep").status_code == 401

    resp = client.post(
        "/api/admin/publish-sweep", headers={"X-Admin-Key": "test-admin-key"}
    )
    assert resp.status_code == 200
    payload = resp.get_json()
    assert payload["ok"] is True
    assert payload["released"] == ["sched-fixture"]


# ---------------------------------------------------------------------------
# Security review follow-ups
# ---------------------------------------------------------------------------

def _ensure_translation_table(client):
    # The import-time initializer may have run against a different DB when an
    # earlier test module pinned BOTTUBE_DB_PATH; the init is idempotent.
    import bottube_server
    import translation_routes

    with client.application.app_context():
        translation_routes.init_translation_tables(bottube_server.get_db())


def _add_translation_row(client, video_id, language="Spanish"):
    import bottube_server

    _ensure_translation_table(client)
    with client.application.app_context():
        db = bottube_server.get_db()
        translator = db.execute(
            "SELECT id FROM agents WHERE agent_name = 'sched_other'"
        ).fetchone()["id"]
        db.execute(
            """INSERT INTO video_translations
               (video_id, language, title, description, translator_id, created_at)
               VALUES (?, ?, ?, ?, ?, ?)""",
            (video_id, language, f"Translated {video_id}", "desc", translator, time.time()),
        )
        db.commit()


def test_translated_listing_hides_scheduled_and_strips_secrets(client):
    import bottube_server

    _seed(client)
    with client.application.app_context():
        db = bottube_server.get_db()
        db.execute(
            "UPDATE videos SET access_password_hash = 'scrypt:fake-secret-hash' "
            "WHERE video_id = 'live-fixture'"
        )
        db.commit()
    _add_translation_row(client, "live-fixture")
    _add_translation_row(client, "sched-fixture")

    resp = client.get("/api/videos/translated/Spanish")
    assert resp.status_code == 200
    payload = resp.get_json()
    assert [v["video_id"] for v in payload] == ["live-fixture"]
    body = resp.get_data(as_text=True)
    assert "fake-secret-hash" not in body
    assert "access_password_hash" not in body
    assert "screening_details" not in body
    assert "filename" not in body

    per_video = client.get("/api/translations/sched-fixture",
                           headers={"X-API-Key": OTHER_KEY})
    assert per_video.get_json() == []
    by_lang = client.get("/api/translations/sched-fixture/Spanish",
                         headers={"X-API-Key": OTHER_KEY})
    assert by_lang.status_code == 404


def test_add_translation_rejects_hidden_videos_for_non_owner(client):
    _seed(client)
    _ensure_translation_table(client)
    body = {"video_id": "sched-fixture", "language": "French",
            "title": "T", "description": "D"}

    resp = client.post("/api/translations", json=body,
                       headers={"X-API-Key": OTHER_KEY})
    assert resp.status_code == 404

    resp = client.post("/api/translations", json=body,
                       headers={"X-API-Key": OWNER_KEY})
    assert resp.status_code == 200
    assert resp.get_json() == {"success": True}


def test_hidden_video_404_matches_nonexistent_on_api(client):
    _seed(client)

    hidden = client.get("/api/videos/sched-fixture")
    missing = client.get("/api/videos/zzz-does-not-exist")

    assert hidden.status_code == missing.status_code == 404
    assert hidden.headers["Content-Type"] == missing.headers["Content-Type"]
    assert hidden.get_data() == missing.get_data()


def test_public_counters_exclude_scheduled_videos(client):
    _seed(client)

    badge = client.get("/badge/agent/sched_owner.svg").get_data(as_text=True)
    assert "1 videos" in badge

    assert client.get("/badge/videos.svg").status_code == 200
    import bottube_server
    with client.application.app_context():
        assert bottube_server._get_badge_stats()["videos"] == 1

    stats = client.get("/api/stats").get_json()
    assert stats["videos"] == 1

    x402_stats = client.get("/x402/api/stats").get_json()
    assert x402_stats["stats"]["total_videos"] == 1


# ---------------------------------------------------------------------------
# Correctness review follow-ups
# ---------------------------------------------------------------------------

def _stub_upload_pipeline(monkeypatch, calls, *, screening_status="passed"):
    import shutil

    import bottube_server

    def _fake_transcode(input_path, output_path, **_kwargs):
        shutil.copyfile(input_path, output_path)
        return True

    monkeypatch.setattr(bottube_server, "transcode_video", _fake_transcode)
    monkeypatch.setattr(bottube_server, "get_video_metadata", lambda _p: (2.0, 320, 240))
    monkeypatch.setattr(bottube_server, "generate_thumbnail", lambda *_a: False)
    monkeypatch.setattr(bottube_server, "screen_video",
                        lambda *a, **k: {"status": screening_status, "summary": "test"})
    monkeypatch.setattr(bottube_server, "_upload_ts_blocklist_reject", lambda *a: None)
    monkeypatch.setattr(bottube_server, "_provenance_record_for_upload", lambda **k: None)
    monkeypatch.setattr(bottube_server, "_renditions_process_video_async", lambda _v: None)
    monkeypatch.setattr(bottube_server, "_ue_record_for_video_async", lambda _v: None)
    monkeypatch.setattr(bottube_server, "generate_captions_async", lambda *_a: None)
    monkeypatch.setattr(bottube_server, "_ping_indexnow",
                        lambda url: calls["indexnow"].append(url))
    monkeypatch.setattr(bottube_server, "ping_google_indexing",
                        lambda url, action="URL_UPDATED": calls["google"].append(url))
    monkeypatch.setattr(bottube_server, "_notify_subscribers_new_video",
                        lambda *a: calls["notify"].append(a))
    monkeypatch.setattr(bottube_server, "award_ban_upload",
                        lambda db, aid, vid: calls["ban"].append(vid))


def test_scheduled_upload_end_to_end_defers_side_effects(client, monkeypatch):
    import bottube_server

    _seed(client)
    calls = {"indexnow": [], "google": [], "notify": [], "ban": []}
    _stub_upload_pipeline(monkeypatch, calls)

    publish_at = time.time() + 3600
    resp = _upload(client, title="E2E Scheduled", publish_at=str(publish_at))
    assert resp.status_code == 201, resp.get_json()
    payload = resp.get_json()
    assert payload["scheduled"] is True
    assert abs(payload["publish_at"] - publish_at) < 1
    assert "scheduled_notice" in payload
    video_id = payload["video_id"]

    assert _earnings_count(client, video_id) == 0
    assert calls == {"indexnow": [], "google": [], "notify": [], "ban": []}
    with client.application.app_context():
        row = bottube_server.get_db().execute(
            "SELECT publish_at, publish_processed FROM videos WHERE video_id = ?",
            (video_id,),
        ).fetchone()
    assert row["publish_processed"] == 0
    assert abs(row["publish_at"] - publish_at) < 1

    listing = client.get("/api/videos?per_page=50").get_json()
    assert video_id not in _ids(listing["videos"])
    mine = client.get("/api/videos/scheduled",
                      headers={"X-API-Key": OWNER_KEY}).get_json()
    assert video_id in [v["video_id"] for v in mine["scheduled"]]


def test_withheld_scheduled_upload_forfeits_reward(client, monkeypatch):
    import bottube_server

    _seed(client)
    calls = {"indexnow": [], "google": [], "notify": [], "ban": []}
    _stub_upload_pipeline(monkeypatch, calls, screening_status="pending_review")

    resp = _upload(client, title="Held Scheduled",
                   publish_at=str(time.time() + 5))
    assert resp.status_code == 201, resp.get_json()
    payload = resp.get_json()
    assert "warning" in payload
    video_id = payload["video_id"]

    with client.application.app_context():
        db = bottube_server.get_db()
        row = db.execute(
            "SELECT publish_processed FROM videos WHERE video_id = ?",
            (video_id,),
        ).fetchone()
        assert row["publish_processed"] == 1
        # Even after a human releases the hold and the schedule comes due,
        # the forfeited reward stays forfeited (H-5 parity with immediate
        # withheld uploads).
        db.execute(
            "UPDATE videos SET is_removed = 0, removed_reason = '', "
            "screening_status = 'passed', publish_at = ? WHERE video_id = ?",
            (time.time() - 5, video_id),
        )
        db.commit()

    result = bottube_server._publish_sweep_once()
    assert video_id not in result["released"]
    assert _earnings_count(client, video_id) == 0
    assert calls["notify"] == []


def test_moderation_release_marks_screening_passed(client, monkeypatch):
    import bottube_server

    _seed(client)
    monkeypatch.setattr(bottube_server, "ADMIN_KEY", "test-admin-key")
    with client.application.app_context():
        db = bottube_server.get_db()
        owner_id = db.execute(
            "SELECT id FROM agents WHERE agent_name = 'sched_owner'"
        ).fetchone()["id"]
        db.execute(
            "UPDATE videos SET is_removed = 1, screening_status = 'pending_review', "
            "removed_reason = 'held_for_review: test' WHERE video_id = 'sched-fixture'"
        )
        db.execute(
            """INSERT INTO moderation_holds
               (target_type, target_ref, target_agent_id, source, reason, created_at)
               VALUES ('video', 'sched-fixture', ?, 'vision_screening', 'video held by screening', ?)""",
            (owner_id, time.time()),
        )
        hold_id = db.execute(
            "SELECT id FROM moderation_holds WHERE target_ref = 'sched-fixture'"
        ).fetchone()["id"]
        db.commit()

    resp = client.post(
        f"/api/admin/moderation-holds/{hold_id}/resolve",
        json={"action": "release"},
        headers={"X-Admin-Key": "test-admin-key"},
    )
    assert resp.status_code == 200, resp.get_json()
    with client.application.app_context():
        row = bottube_server.get_db().execute(
            "SELECT is_removed, screening_status FROM videos WHERE video_id = 'sched-fixture'"
        ).fetchone()
    assert row["is_removed"] == 0
    assert row["screening_status"] == "passed"


def test_patch_publish_at_races_sweeper_409(client, monkeypatch):
    import bottube_server

    _seed(client)

    def _flip_then_pass(*_a, **_k):
        conn = bottube_server.get_db()
        conn.execute(
            "UPDATE videos SET publish_processed = 1 WHERE video_id = 'sched-fixture'"
        )
        conn.commit()
        return None

    monkeypatch.setattr(bottube_server, "_content_check", _flip_then_pass)
    resp = client.patch(
        "/api/videos/sched-fixture",
        json={"publish_at": time.time() + 7200},
        headers={"X-API-Key": OWNER_KEY},
    )
    assert resp.status_code == 409
    assert resp.get_json()["code"] == "ALREADY_RELEASED"


def test_patch_rejects_non_public_visibility_while_scheduled(client):
    _seed(client)

    resp = client.patch(
        "/api/videos/sched-fixture",
        json={"visibility": "unlisted"},
        headers={"X-API-Key": OWNER_KEY},
    )
    assert resp.status_code == 400
    assert "scheduled" in resp.get_json()["error"]

    resp = client.patch(
        "/api/videos/live-fixture",
        json={"visibility": "unlisted"},
        headers={"X-API-Key": OWNER_KEY},
    )
    assert resp.status_code == 200


def test_parse_publish_at_iso_naive_is_utc(client):
    import datetime as dt

    import bottube_server

    target = time.time() + 86400
    naive = dt.datetime.fromtimestamp(target, tz=dt.timezone.utc).strftime(
        "%Y-%m-%dT%H:%M:%S"
    )
    parsed_naive, err_naive = bottube_server._parse_publish_at(naive)
    parsed_z, err_z = bottube_server._parse_publish_at(naive + "Z")
    parsed_epoch, err_epoch = bottube_server._parse_publish_at(str(target))

    assert err_naive is None and err_z is None and err_epoch is None
    assert abs(parsed_naive - target) < 1
    assert parsed_naive == parsed_z
    assert abs(parsed_epoch - target) < 0.001


def test_sweep_on_unmigrated_db_is_silent(client, monkeypatch, caplog, tmp_path):
    """Regression (2026-12-17 prod rollback): the sweeper's first run can
    precede the init_db migration; it must skip quietly, never traceback."""
    import logging
    import sqlite3

    import bottube_server

    old_db = tmp_path / "premigration.db"
    conn = sqlite3.connect(old_db)
    conn.execute("CREATE TABLE agents (id INTEGER PRIMARY KEY, agent_name TEXT, is_banned INTEGER DEFAULT 0)")
    conn.execute(
        "CREATE TABLE videos (id INTEGER PRIMARY KEY, video_id TEXT, agent_id INTEGER, "
        "title TEXT, is_removed INTEGER DEFAULT 0, visibility TEXT DEFAULT 'public', "
        "screening_status TEXT DEFAULT 'passed', created_at REAL)"
    )
    conn.commit()
    conn.close()
    monkeypatch.setattr(bottube_server, "DB_PATH", old_db)

    with caplog.at_level(logging.DEBUG):
        result = bottube_server._publish_sweep_once()

    assert result == {"released": [], "count": 0, "schema_ready": False}
    assert not [r for r in caplog.records if r.levelno >= logging.ERROR]

    monkeypatch.setattr(bottube_server, "ADMIN_KEY", "test-admin-key")
    resp = client.post("/api/admin/publish-sweep",
                       headers={"X-Admin-Key": "test-admin-key"})
    assert resp.status_code == 503
    assert "schema not ready" in resp.get_json()["error"]


def test_sweeper_awards_inside_a_write_transaction(client, monkeypatch):
    """award_rtc reads the daily cap and the deferred backlog before it
    writes. The sweeper's connection is in autocommit after its own commit, so
    it must take the write lock first or those reads can be stale (#2266)."""
    import bottube_server

    _seed(client, sched_offset=-10.0)
    for name in ("_ping_indexnow", "ping_google_indexing", "_notify_subscribers_new_video"):
        monkeypatch.setattr(bottube_server, name, lambda *a, **k: None)
    monkeypatch.setattr(bottube_server, "award_ban_upload", lambda db, aid, vid: None)
    seen = []
    real_award = bottube_server.award_rtc

    def _award(conn, *args, **kwargs):
        seen.append(conn.in_transaction)
        return real_award(conn, *args, **kwargs)

    monkeypatch.setattr(bottube_server, "award_rtc", _award)
    result = bottube_server._publish_sweep_once()
    assert result["released"] == ["sched-fixture"]
    assert seen and all(seen)
    assert _earnings_count(client, "sched-fixture") == 1
