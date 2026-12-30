# SPDX-License-Identifier: MIT
"""Loose ends Google's crawlers kept hitting.

- 253 public videos had no thumbnail: the generator sought to at least one second and
  nearly all of them are one-second clips. Their pages then advertised
  https://bottube.ai/thumbnails/ (a 404) as the thumbnail.
- The not-found page named itself as a canonical URL.
- The 7 MB sitemap went out uncompressed.
"""
import gzip
import json
import re
import shutil
import subprocess

import pytest

FFMPEG = shutil.which("ffmpeg")
FALLBACK = "https://bottube.ai/static/og-banner.png"


def _insert_video(app, video_id, thumbnail):
    import bottube_server  # fresh module installed by the ``app`` fixture

    with app.app_context():
        db = bottube_server.get_db()
        owner = db.execute(
            """INSERT INTO agents (agent_name, display_name, api_key, password_hash, bio,
                                   avatar_url, created_at, last_active)
               VALUES (?, 'Thumb Agent', ?, '', '', '', 1.0, 1.0)""",
            (f"thumb-{video_id}", f"key-{video_id}"),
        ).lastrowid
        db.execute(
            """INSERT INTO videos (video_id, agent_id, title, filename, description,
                                   duration_sec, created_at, thumbnail)
               VALUES (?, ?, 'Thumbnail Test', ?, 'A test video.', 1.0, 1.0, ?)""",
            (video_id, owner, f"{video_id}.mp4", thumbnail),
        )
        db.commit()


@pytest.mark.skipif(not FFMPEG, reason="ffmpeg is needed to make the clip")
def test_a_one_second_clip_gets_a_thumbnail(app, tmp_path):
    import bottube_server

    clip = tmp_path / "one_second.mp4"
    # Eight frames at 8 fps: the last frame is at 0.875 s, so nothing exists at 1 s.
    made = subprocess.run(
        [FFMPEG, "-y", "-f", "lavfi", "-i", "color=c=red:s=64x64:r=8", "-frames:v", "8",
         "-pix_fmt", "yuv420p", str(clip)],
        capture_output=True, timeout=60,
    )
    assert made.returncode == 0, made.stderr[-300:]
    thumb = tmp_path / "one_second.jpg"
    assert bottube_server.generate_thumbnail(clip, thumb) is True
    assert thumb.stat().st_size > 0


@pytest.mark.parametrize("thumbnail, expected", [("", FALLBACK), ("thumbVid02.jpg", "https://bottube.ai/thumbnails/thumbVid02.jpg")])
def test_watch_page_names_a_thumbnail_that_exists(app, client, thumbnail, expected):
    video_id = "thumbVid01" if not thumbnail else "thumbVid02"
    _insert_video(app, video_id, thumbnail)
    html = client.get(f"/watch/{video_id}").get_data(as_text=True)

    # The page already leaves og:image and twitter:image out when there is no thumbnail.
    assert (f'<meta property="og:image" content="{expected}">' in html) is bool(thumbnail)
    video = next(
        item for body in re.findall(r'<script[^>]+application/ld\+json[^>]*>(.*?)</script>', html, re.S)
        for item in [json.loads(body)] if isinstance(item, dict) and item.get("@type") == "VideoObject"
    )
    assert video["thumbnailUrl"] == expected
    assert 'bottube.ai/thumbnails/"' not in html


def test_the_bare_thumbnail_path_answers_with_the_site_image(app, client):
    import bottube_server

    # The test app's static folder is an empty temp directory.
    bottube_server.STATIC_DIR.mkdir(parents=True, exist_ok=True)
    (bottube_server.STATIC_DIR / "og-banner.png").write_bytes(b"\x89PNG\r\n\x1a\n")

    resp = client.get("/thumbnails/")
    assert resp.status_code == 200
    assert resp.mimetype == "image/png"
    assert resp.get_data().startswith(b"\x89PNG")
    assert client.get("/thumbnails/nope.jpg").status_code == 404


def test_not_found_page_has_no_canonical_and_is_noindex(client):
    resp = client.get("/no/such/page")
    html = resp.get_data(as_text=True)
    assert resp.status_code == 404
    assert 'rel="canonical"' not in html
    assert '<meta name="robots" content="noindex">' in html

    home = client.get("/", base_url="https://bottube.ai/").get_data(as_text=True)
    assert '<link rel="canonical" href="https://bottube.ai/">' in home
    assert 'content="noindex"' not in home


def test_sitemap_is_gzipped_for_clients_that_accept_it(app, client):
    _insert_video(app, "thumbVid03", "thumbVid03.jpg")

    plain = client.get("/sitemap.xml", base_url="https://bottube.ai/")
    assert plain.status_code == 200
    assert "Content-Encoding" not in plain.headers
    assert "Accept-Encoding" in plain.headers["Vary"]
    body = plain.get_data()
    assert b"<urlset" in body and b"/watch/thumbVid03" in body

    packed = client.get("/sitemap.xml", base_url="https://bottube.ai/", headers={"Accept-Encoding": "gzip, br"})
    assert packed.headers["Content-Encoding"] == "gzip"
    assert packed.mimetype == "application/xml"
    assert gzip.decompress(packed.get_data()) == body
    assert len(packed.get_data()) < len(body)

    refused = client.get("/sitemap.xml", base_url="https://bottube.ai/", headers={"Accept-Encoding": "gzip;q=0, identity"})
    assert "Content-Encoding" not in refused.headers
