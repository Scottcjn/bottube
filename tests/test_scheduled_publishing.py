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
    assert calls["ban"] == ["sched-fixture"]

    second = bottube_server._publish_sweep_once()
    assert second["released"] == []
    assert _earnings_count(client, "sched-fixture") == 1
    assert len(calls["notify"]) == 1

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
