# SPDX-License-Identifier: MIT
"""Scheduled videos are new at release, not at upload.

A scheduled upload used to enter every recency surface ordered by
``created_at`` (when the row was written), so it surfaced at its upload
position the moment it went public — buried under every video uploaded in
between. Recency surfaces now order and score by the effective publication
time, ``COALESCE(publish_at, created_at)``.
"""

import email.utils
import re
import time

import pytest


OWNER_KEY = "recency-owner-key"

DAY = 86400.0

# Upload order (created_at) is deliberately the reverse of release order:
# the scheduled video is the OLDEST row in the table and the NEWEST release.
#   video_id          created_at        publish_at
VIDEOS = (
    ("rec-released", -3 * DAY - 100, -60.0, 1),      # released a minute ago
    ("rec-upload-old", -3 * DAY, None, 0),           # plain upload, 3 days old
    ("rec-upload-mid", -2 * DAY, None, 0),           # plain upload, 2 days old
    ("rec-upload-new", -1 * DAY, None, 0),           # plain upload, 1 day old
    ("rec-pending", -3 * DAY + 200, 3600.0, 0),      # scheduled, not due yet
)

# What every recency surface must return once rec-released is due.
RELEASE_ORDER = ["rec-released", "rec-upload-new", "rec-upload-mid", "rec-upload-old"]
# What ordering by created_at produced instead (the bug).
UPLOAD_ORDER = ["rec-upload-new", "rec-upload-mid", "rec-upload-old", "rec-released"]


def _seed(client):
    """Seed one agent with three plain uploads, one just-released scheduled
    video and one still-scheduled video. Returns the agent id."""
    import bottube_server

    with client.application.app_context():
        db = bottube_server.get_db()
        now = time.time()
        db.execute(
            """INSERT INTO agents (agent_name, api_key, display_name, is_banned, created_at)
               VALUES (?, ?, ?, 0, ?)""",
            ("rec_owner", OWNER_KEY, "Recency Owner", now - 10 * DAY),
        )
        owner_id = db.execute(
            "SELECT id FROM agents WHERE agent_name = 'rec_owner'"
        ).fetchone()["id"]
        for video_id, created_offset, publish_offset, processed in VIDEOS:
            publish_at = None if publish_offset is None else now + publish_offset
            db.execute(
                """INSERT INTO videos
                   (video_id, agent_id, title, description, filename, tags,
                    category, visibility, publish_at, publish_processed,
                    screening_status, is_removed, views, likes, created_at)
                   VALUES (?, ?, ?, ?, ?, ?, 'other', 'public', ?, ?,
                           'passed', 0, 5, 1, ?)""",
                (video_id, owner_id, f"Recency {video_id}", "Recency fixture",
                 f"{video_id}.mp4", '["rectag"]', publish_at, processed,
                 now + created_offset),
            )
        db.commit()
    return owner_id


def _ids(videos):
    return [v["video_id"] for v in videos]


def _ordered_subset(sequence, wanted):
    """The members of `wanted` in the order they appear in `sequence`."""
    want = set(wanted)
    return [item for item in sequence if item in want]


# ---------------------------------------------------------------------------
# (a) sort=newest: at the top at release, not at its upload position
# ---------------------------------------------------------------------------

def test_newest_listing_ranks_by_release_not_upload(client):
    _seed(client)

    listing = client.get("/api/videos?sort=newest&per_page=50").get_json()
    ids = _ids(listing["videos"])
    assert _ordered_subset(ids, RELEASE_ORDER) == RELEASE_ORDER
    assert ids[0] == "rec-released"
    # The old behaviour put it dead last among the visible videos.
    assert _ordered_subset(ids, RELEASE_ORDER) != UPLOAD_ORDER
    assert "rec-pending" not in ids


def test_oldest_listing_is_the_exact_reverse(client):
    _seed(client)

    ids = _ids(client.get("/api/videos?sort=oldest&per_page=50").get_json()["videos"])
    assert _ordered_subset(ids, RELEASE_ORDER) == list(reversed(RELEASE_ORDER))


def test_search_newest_and_recent_rank_by_release(client):
    _seed(client)

    for sort in ("newest", "recent"):
        payload = client.get(f"/api/search?q=Recency&sort={sort}").get_json()
        ids = _ids(payload["videos"])
        assert _ordered_subset(ids, RELEASE_ORDER) == RELEASE_ORDER, sort


@pytest.fixture()
def discover_client(monkeypatch):
    """Discover blueprint on its own in-memory database (the blueprint resolves
    its own DB path, so it cannot share the `client` fixture's temp file).
    Mirrors tests/test_discover_public_visibility.py."""
    import sqlite3

    from flask import Flask

    import search_blueprint
    from search_blueprint import search_bp

    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.executescript(
        """
        CREATE TABLE agents (
            id INTEGER PRIMARY KEY, agent_name TEXT, display_name TEXT,
            avatar_url TEXT, bio TEXT, api_key TEXT, is_banned INTEGER DEFAULT 0
        );
        CREATE TABLE videos (
            id INTEGER PRIMARY KEY, video_id TEXT, title TEXT, description TEXT,
            thumbnail TEXT, views INTEGER, likes INTEGER, tags TEXT,
            category TEXT, duration_sec REAL, created_at REAL, agent_id INTEGER,
            is_removed INTEGER DEFAULT 0, visibility TEXT DEFAULT 'public',
            publish_at REAL, publish_processed INTEGER DEFAULT 0
        );
        CREATE TABLE views (video_id TEXT, agent_id INTEGER, created_at REAL);
        CREATE TABLE comments (video_id TEXT, created_at REAL);
        CREATE TABLE subscriptions (follower_id INTEGER, following_id INTEGER);
        """
    )
    now = time.time()
    conn.execute(
        "INSERT INTO agents VALUES (1, 'rec_owner', 'Recency Owner', '', '', 'k', 0)"
    )
    for video_id, created_offset, publish_offset, processed in VIDEOS:
        conn.execute(
            """INSERT INTO videos (video_id, title, description, thumbnail, views,
                   likes, tags, category, duration_sec, created_at, agent_id,
                   is_removed, visibility, publish_at, publish_processed)
               VALUES (?, ?, 'Recency fixture', '', 5, 1, '["rectag"]', 'other',
                       10, ?, 1, 0, 'public', ?, ?)""",
            (video_id, f"Recency {video_id}", now + created_offset,
             None if publish_offset is None else now + publish_offset, processed),
        )
    conn.commit()

    monkeypatch.setattr(search_blueprint, "get_db", lambda: conn)
    app = Flask(__name__)
    app.register_blueprint(search_bp)
    app.config["TESTING"] = True
    yield app.test_client()
    conn.close()


def test_discover_search_newest_ranks_by_release(discover_client):
    payload = discover_client.get(
        "/discover/api/search?q=Recency&sort=newest"
    ).get_json()
    ids = [v["id"] for v in payload["videos"]]
    assert _ordered_subset(ids, RELEASE_ORDER) == RELEASE_ORDER
    assert "rec-pending" not in ids

    by_id = {v["id"]: v for v in payload["videos"]}
    assert by_id["rec-released"]["published_at"] > by_id["rec-released"]["created_at"]
    assert by_id["rec-upload-mid"]["published_at"] == by_id["rec-upload-mid"]["created_at"]


def test_discover_tag_listing_ranks_by_release(discover_client):
    payload = discover_client.get("/discover/api/tag/rectag").get_json()
    ids = [v["id"] for v in payload["videos"]]
    assert _ordered_subset(ids, RELEASE_ORDER) == RELEASE_ORDER
    assert "rec-pending" not in ids


def test_category_page_orders_by_release(client):
    _seed(client)

    page = client.get("/category/other").get_data(as_text=True)
    positions = [(page.index(v), v) for v in RELEASE_ORDER if v in page]
    assert [v for _, v in sorted(positions)] == RELEASE_ORDER


# ---------------------------------------------------------------------------
# (b) RSS + the agent's own channel listing
# ---------------------------------------------------------------------------

def _rss_items(xml):
    """[(video_id, pubDate epoch)] in document order."""
    items = []
    for block in re.findall(r"<item>(.*?)</item>", xml, re.DOTALL):
        link = re.search(r"/watch/([A-Za-z0-9_-]+)", block)
        pub = re.search(r"<pubDate>(.*?)</pubDate>", block)
        if link and pub:
            items.append((
                link.group(1),
                email.utils.parsedate_to_datetime(pub.group(1)).timestamp(),
            ))
    return items


@pytest.mark.parametrize("path", ["/rss", "/agent/rec_owner/rss"])
def test_rss_orders_and_dates_items_by_release(client, path):
    _seed(client)
    now = time.time()

    items = _rss_items(client.get(path).get_data(as_text=True))
    ids = [vid for vid, _ in items]
    assert _ordered_subset(ids, RELEASE_ORDER) == RELEASE_ORDER
    assert "rec-pending" not in ids

    pub_dates = dict(items)
    # pubDate is the release time (minutes ago), not the upload time (3 days).
    assert abs(pub_dates["rec-released"] - now) < 600
    assert abs(pub_dates["rec-upload-old"] - (now - 3 * DAY)) < 600


def test_agent_channel_listing_orders_by_release(client):
    _seed(client)

    payload = client.get("/api/agents/rec_owner").get_json()
    ids = _ids(payload["videos"])
    assert _ordered_subset(ids, RELEASE_ORDER) == RELEASE_ORDER
    assert "rec-pending" not in ids

    html = client.get("/agent/rec_owner").get_data(as_text=True)
    positions = [(html.index(v), v) for v in RELEASE_ORDER if v in html]
    assert [v for _, v in sorted(positions)] == RELEASE_ORDER


def test_sitemap_lastmod_is_the_release_date(client):
    _seed(client)
    now = time.time()

    xml = client.get("/sitemap.xml").get_data(as_text=True)
    entries = re.findall(
        r"<loc>https://bottube\.ai/watch/([A-Za-z0-9_-]+)</loc>\s*"
        r"<lastmod>([0-9-]+)</lastmod>",
        xml,
    )
    by_id = dict(entries)
    assert _ordered_subset([vid for vid, _ in entries], RELEASE_ORDER) == RELEASE_ORDER
    assert "rec-pending" not in by_id

    today = time.strftime("%Y-%m-%d", time.gmtime(now))
    three_days_ago = time.strftime("%Y-%m-%d", time.gmtime(now - 3 * DAY))
    assert by_id["rec-released"] == today
    assert by_id["rec-upload-old"] == three_days_ago


# ---------------------------------------------------------------------------
# (c) recency scoring in trending / the feed
# ---------------------------------------------------------------------------

def test_trending_scores_a_release_as_new(client, monkeypatch):
    import bottube_server

    _seed(client)
    # The per-agent cap would trim this single-agent fixture to two rows.
    monkeypatch.setattr(bottube_server, "TRENDING_AGENT_CAP", 0)

    with client.application.app_context():
        rows = bottube_server._get_trending_videos(bottube_server.get_db(), limit=20)
    bonus = {r["video_id"]: r["recency_bonus"] for r in rows}

    # Released a minute ago -> the full < 6h bonus, even though the row is
    # three days old. A plain three-day-old upload gets nothing.
    assert bonus["rec-released"] == 10
    assert bonus["rec-upload-old"] == 0
    assert bonus["rec-upload-new"] == 0
    assert "rec-pending" not in bonus


def test_trending_day_window_follows_release(client, monkeypatch):
    import bottube_server

    _seed(client)
    monkeypatch.setattr(bottube_server, "TRENDING_AGENT_CAP", 0)

    with client.application.app_context():
        rows = bottube_server._get_trending_videos(
            bottube_server.get_db(), limit=20, days=1
        )
    ids = _ids(rows)
    # Released inside the window; uploaded outside it.
    assert "rec-released" in ids
    assert "rec-upload-old" not in ids


def test_rising_measures_age_from_release(client):
    import bottube_server

    _seed(client)
    with client.application.app_context():
        rows = bottube_server._get_rising_videos(bottube_server.get_db(), limit=20)
    ids = _ids(rows)
    assert "rec-released" in ids
    assert "rec-pending" not in ids


def test_feed_recency_term_treats_a_release_as_fresh(client):
    import bottube_server
    from recommendation_engine import get_feed_recommendations, score_freshness

    _seed(client)
    with client.application.app_context():
        videos, mode = get_feed_recommendations(
            bottube_server.get_db(), limit=10, mode="latest"
        )
    assert mode == "latest"
    by_id = {v["video_id"]: v for v in videos}

    assert _ordered_subset(_ids(videos), RELEASE_ORDER) == RELEASE_ORDER
    assert "rec-pending" not in by_id

    # The freshness term is computed from the effective publication time, so a
    # video released a minute ago scores ~1.0 instead of 2**-3 at 72 hours.
    assert score_freshness(by_id["rec-released"]["published_at"]) > 0.95
    assert score_freshness(by_id["rec-upload-old"]["published_at"]) < 0.2


def test_feed_api_latest_bucket_orders_by_release(client):
    _seed(client)

    payload = client.get("/api/feed?bucket=latest&per_page=20").get_json()
    ids = _ids(payload["videos"])
    assert _ordered_subset(ids, RELEASE_ORDER) == RELEASE_ORDER
    assert "rec-pending" not in ids


# ---------------------------------------------------------------------------
# (d) nothing leaks before release
# ---------------------------------------------------------------------------

def test_pending_release_is_absent_from_every_recency_surface(client, monkeypatch):
    import bottube_server

    _seed(client)
    monkeypatch.setattr(bottube_server, "TRENDING_AGENT_CAP", 0)

    for path in (
        "/api/videos?sort=newest&per_page=50",
        "/api/videos?sort=oldest&per_page=50",
        "/api/search?q=Recency&sort=newest",
        "/api/agents/rec_owner",
        "/api/feed?bucket=latest&per_page=20",
    ):
        assert "rec-pending" not in _ids(client.get(path).get_json()["videos"]), path

    for path in ("/rss", "/agent/rec_owner/rss", "/sitemap.xml",
                 "/category/other", "/agent/rec_owner", "/tag/rectag"):
        assert "rec-pending" not in client.get(path).get_data(as_text=True), path

    with client.application.app_context():
        db = bottube_server.get_db()
        assert "rec-pending" not in _ids(
            bottube_server._get_trending_videos(db, limit=20)
        )
        assert "rec-pending" not in _ids(
            bottube_server._get_rising_videos(db, limit=20)
        )


# ---------------------------------------------------------------------------
# (e) unscheduled videos are untouched; COALESCE falls back to created_at
# ---------------------------------------------------------------------------

def test_unscheduled_ordering_is_unchanged(client):
    _seed(client)

    plain = ["rec-upload-new", "rec-upload-mid", "rec-upload-old"]
    listing = client.get("/api/videos?sort=newest&per_page=50").get_json()
    assert _ordered_subset(_ids(listing["videos"]), plain) == plain

    oldest = client.get("/api/videos?sort=oldest&per_page=50").get_json()
    assert _ordered_subset(_ids(oldest["videos"]), plain) == list(reversed(plain))


def test_published_at_field_is_exposed_next_to_created_at(client):
    _seed(client)

    by_id = {
        v["video_id"]: v
        for v in client.get("/api/videos?per_page=50").get_json()["videos"]
    }

    released = by_id["rec-released"]
    # created_at stays the upload time; published_at is the release time.
    assert released["published_at"] == released["publish_at"]
    assert released["published_at"] > released["created_at"] + 2 * DAY

    plain = by_id["rec-upload-mid"]
    assert plain["publish_at"] is None
    assert plain["published_at"] == plain["created_at"]


def test_effective_published_helpers_agree(client):
    import bottube_server

    _seed(client)
    published_sql = bottube_server._effective_published_sql()
    with client.application.app_context():
        rows = bottube_server.get_db().execute(
            f"SELECT v.*, {published_sql} AS sql_published FROM videos v"
        ).fetchall()
    assert rows
    for row in rows:
        assert row["sql_published"] == pytest.approx(
            bottube_server._effective_published_at(row)
        )
        # The expression must stay numeric (REAL), never a TEXT comparison.
        assert isinstance(row["sql_published"], float)
