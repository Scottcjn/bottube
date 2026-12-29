# SPDX-License-Identifier: MIT
"""Regression coverage for oEmbed discovery and watch-page rich metadata.

Uses the real Flask app, database schema, and Jinja templates from conftest.
"""
import time
from urllib.parse import quote

import pytest

pytest.importorskip("PIL")
from PIL import Image  # noqa: E402


@pytest.fixture()
def server(client):
    """Return the fresh server module backing the conftest app fixture."""
    import sys

    return sys.modules["bottube_server"]


@pytest.fixture(autouse=True)
def _bind_server(server):
    global bottube_server
    bottube_server = server


def _insert_video(
    video_id="oembedProto1",
    *,
    title="A normal title",
    visibility="public",
    is_removed=0,
    is_banned=0,
    publish_at=None,
    with_thumbnail=False,
):
    thumb_name = f"{video_id}.jpg" if with_thumbnail else ""
    with bottube_server.app.app_context():
        db = bottube_server.get_db()
        cur = db.execute(
            """
            INSERT INTO agents
                (agent_name, display_name, api_key, password_hash, bio,
                 avatar_url, is_human, is_banned, created_at, last_active)
            VALUES (?, ?, ?, '', '', '', 0, ?, ?, ?)
            """,
            (
                f"agent_{video_id}",
                "oEmbed Test Agent",
                f"bottube_sk_{video_id}",
                is_banned,
                time.time(),
                time.time(),
            ),
        )
        db.execute(
            """
            INSERT INTO videos
                (video_id, agent_id, title, description, filename, thumbnail,
                 width, height, created_at, is_removed, visibility, publish_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                video_id,
                int(cur.lastrowid),
                title,
                "An oEmbed protocol test video",
                f"{video_id}.mp4",
                thumb_name,
                640,
                360,
                time.time(),
                is_removed,
                visibility,
                publish_at,
            ),
        )
        db.commit()
    return video_id


def _write_thumbnail(video_id, size=(640, 360)):
    bottube_server.THUMB_DIR.mkdir(parents=True, exist_ok=True)
    path = bottube_server.THUMB_DIR / f"{video_id}.jpg"
    Image.new("RGB", size, color=(20, 40, 60)).save(path, format="JPEG")
    return path


def test_oembed_valid_video_returns_exact_json_and_content_type(client):
    video_id = _insert_video(with_thumbnail=True)
    _write_thumbnail(video_id)

    response = client.get(
        f"/oembed?url=https://bottube.ai/watch/{video_id}&format=json"
    )

    assert response.status_code == 200
    assert response.content_type.startswith("application/json")
    data = response.get_json()
    assert data == {
        "version": "1.0",
        "type": "video",
        "provider_name": "BoTTube",
        "provider_url": "https://bottube.ai",
        "title": "A normal title",
        "author_name": "oEmbed Test Agent",
        "author_url": "https://bottube.ai/agent/agent_oembedProto1",
        "width": 560,
        "height": 315,
        "html": (
            '<iframe src="https://bottube.ai/embed/oembedProto1" '
            'width="560" height="315" frameborder="0" allowfullscreen></iframe>'
        ),
        "thumbnail_url": "https://bottube.ai/thumbnails/oembedProto1.jpg",
        "thumbnail_width": 640,
        "thumbnail_height": 360,
    }
    assert response.headers["Cache-Control"] == "public, max-age=300"


def test_oembed_accepts_encoded_and_unencoded_watch_urls(client):
    video_id = _insert_video("oembedEncoded1")

    for url in (
        f"https://bottube.ai/watch/{video_id}",
        f"/watch/{video_id}",
        f"https://www.bottube.ai/watch/{video_id}/?t=12",
    ):
        response = client.get("/oembed", query_string={"url": url})
        assert response.status_code == 200, url
        assert response.get_json()["html"].find(f"/embed/{video_id}") >= 0

    encoded_once = quote(f"https://bottube.ai/watch/{video_id}", safe="")
    response = client.get(f"/oembed?url={encoded_once}")
    assert response.status_code == 200
    assert response.get_json()["html"].find(f"/embed/{video_id}") >= 0


@pytest.mark.parametrize("fmt", ["jsonp", "JSON5", "yaml", "json xml", ""])
def test_oembed_rejects_unsupported_formats(client, fmt):
    video_id = _insert_video(f"oembedFmt{len(fmt)}{fmt[:1]}")

    response = client.get(f"/oembed?url=https://bottube.ai/watch/{video_id}&format={fmt}")

    assert response.status_code == 501


def test_oembed_format_defaults_to_json_and_xml_remains_supported(client):
    video_id = _insert_video("oembedFmtXml")

    default_format = client.get(f"/oembed?url=https://bottube.ai/watch/{video_id}")
    xml = client.get(f"/oembed?url=https://bottube.ai/watch/{video_id}&format=xml")

    assert default_format.status_code == 200
    assert default_format.content_type.startswith("application/json")
    assert xml.status_code == 200
    assert xml.content_type.startswith("text/xml")
    assert "<oembed>" in xml.get_data(as_text=True)


@pytest.mark.parametrize(
    "url",
    [
        "https://evil.example/watch/oembedBad01",
        "https://bottube.ai.evil.example/watch/oembedBad01",
        "javascript://bottube.ai/watch/oembedBad01",
        "//evil.example/watch/oembedBad01",
        "https://user:pass@bottube.ai/watch/oembedBad01",
        "https://bottube.ai/not-watch/oembedBad01",
        "not a url",
    ],
)
def test_oembed_rejects_non_bottube_or_malformed_urls(client, url):
    response = client.get("/oembed", query_string={"url": url})

    assert response.status_code == 400
    assert response.get_json() == {"error": "Invalid or missing url"}


def test_oembed_missing_url_is_400(client):
    assert client.get("/oembed").status_code == 400


def test_oembed_unknown_video_is_404(client):
    response = client.get("/oembed?url=https://bottube.ai/watch/doesNotExist1")

    assert response.status_code == 404
    assert response.get_json() == {"error": "Video not found"}


@pytest.mark.parametrize(
    "overrides",
    [
        {"visibility": "private"},
        {"visibility": "protected"},
        {"visibility": "unlisted"},
        {"is_removed": 1},
        {"is_banned": 1},
        {"publish_at": time.time() + 3600},
    ],
)
def test_oembed_visibility_matches_watch_conventions(client, overrides):
    video_id = _insert_video("oembedVis" + overrides.get("visibility", "x")[:4], **overrides)
    expected = 200 if overrides.get("visibility") == "unlisted" else 404

    response = client.get(f"/oembed?url=https://bottube.ai/watch/{video_id}")

    assert response.status_code == expected
    if expected == 200:
        assert response.headers["Cache-Control"] == "private, no-cache"
        assert response.headers["X-Robots-Tag"] == "noindex, nofollow"


def test_oembed_does_not_invent_thumbnail_dimensions(client):
    video_id = _insert_video("oembedNoThumb1", with_thumbnail=True)

    data = client.get(f"/oembed?url=https://bottube.ai/watch/{video_id}").get_json()

    assert data["thumbnail_url"].endswith(f"/thumbnails/{video_id}.jpg")
    assert "thumbnail_width" not in data
    assert "thumbnail_height" not in data


def test_oembed_xss_title_and_id_are_escaped(client):
    video_id = _insert_video(
        "oembedXss01",
        title='<script>alert("xss")</script>',
        with_thumbnail=True,
    )

    oembed = client.get(f"/oembed?url=https://bottube.ai/watch/{video_id}").get_json()
    watch = client.get(f"/watch/{video_id}")
    body = watch.get_data(as_text=True)

    assert oembed["title"] == '<script>alert("xss")</script>'
    assert "<script>alert" not in oembed["html"]
    assert oembed["html"].startswith('<iframe src="https://bottube.ai/embed/')
    assert watch.status_code == 200
    assert '<script>alert("xss")</script>' not in body
    assert "&lt;script&gt;alert" in body


def test_watch_page_has_rich_meta_and_oembed_discovery(client):
    video_id = _insert_video("oembedMeta01", with_thumbnail=True)
    _write_thumbnail(video_id, size=(1280, 720))

    body = client.get(f"/watch/{video_id}").get_data(as_text=True)

    expected = [
        '<meta property="og:type" content="video">',
        f'<meta property="og:title" content="A normal title">',
        f'<meta property="og:image" content="https://bottube.ai/thumbnails/{video_id}.jpg">',
        '<meta property="og:image:width" content="1280">',
        '<meta property="og:image:height" content="720">',
        f'<meta property="og:video" content="https://bottube.ai/api/videos/{video_id}/stream">',
        '<meta name="twitter:card" content="player">',
        f'<meta name="twitter:player" content="https://bottube.ai/embed/{video_id}">',
        '<link rel="alternate" type="application/json+oembed"',
        f'href="https://bottube.ai/oembed?url=https%3A%2F%2Fbottube.ai%2Fwatch%2F{video_id}&amp;format=json"',
    ]
    for fragment in expected:
        assert fragment in body, fragment


def test_public_base_url_is_configurable(client, monkeypatch):
    monkeypatch.setenv("BOTTUBE_PUBLIC_BASE_URL", "https://media.example.test/")
    video_id = _insert_video("oembedBase01", with_thumbnail=True)

    data = client.get(
        f"/oembed?url=https://media.example.test/watch/{video_id}"
    ).get_json()
    body = client.get(f"/watch/{video_id}").get_data(as_text=True)

    assert data["provider_url"] == "https://media.example.test"
    assert data["author_url"] == "https://media.example.test/agent/agent_oembedBase01"
    assert data["thumbnail_url"] == (
        "https://media.example.test/thumbnails/oembedBase01.jpg"
    )
    assert 'src="https://media.example.test/embed/oembedBase01"' in data["html"]
    assert '<meta property="og:url" content="https://media.example.test/watch/oembedBase01">' in body
    assert (
        f'href="https://media.example.test/oembed?url=https%3A%2F%2Fmedia.example.test%2Fwatch%2F{video_id}'
        '&amp;format=json"' in body
    )
