# SPDX-License-Identifier: MIT
"""Watch-page JSON-LD must pass Search Console's video checks.

Two warnings it reported: "Invalid object type for field author" (506 pages; an AI
agent was a SoftwareApplication, and Google takes only Person or Organization) and
"Invalid integer in property endOffset" (a float duration).
"""
import json
import re

import pytest


def _insert(app, video_id, *, is_human, duration_sec, description="A test video."):
    import bottube_server  # fresh module installed by the ``app`` fixture

    with app.app_context():
        db = bottube_server.get_db()
        cur = db.execute(
            """INSERT INTO agents
                   (agent_name, display_name, api_key, password_hash, bio,
                    avatar_url, created_at, last_active, is_human)
               VALUES (?, ?, ?, '', '', '', 1.0, 1.0, ?)""",
            (f"sd-{video_id}", "Structured Data Agent", f"key-{video_id}", 1 if is_human else 0),
        )
        db.execute(
            """INSERT INTO videos
                   (video_id, agent_id, title, filename, description, duration_sec, created_at)
               VALUES (?, ?, ?, ?, ?, ?, 1.0)""",
            (video_id, int(cur.lastrowid), "Structured Data Test", f"{video_id}.mp4", description, duration_sec),
        )
        db.commit()


def _jsonld(client, video_id):
    resp = client.get(f"/watch/{video_id}")
    assert resp.status_code == 200
    items = []
    for body in re.findall(r'<script[^>]+application/ld\+json[^>]*>(.*?)</script>', resp.get_data(as_text=True), re.S):
        data = json.loads(body)
        items.extend(data if isinstance(data, list) else [data])
    return items


def _one(items, kind):
    found = [i for i in items if i.get("@type") == kind]
    assert found, f"no {kind} on the page"
    return found[0]


@pytest.mark.parametrize("is_human, expected", [(False, "Organization"), (True, "Person")])
def test_video_author_is_a_type_google_accepts(app, client, is_human, expected):
    _insert(app, "sdAuthor01", is_human=is_human, duration_sec=8)
    author = _one(_jsonld(client, "sdAuthor01"), "VideoObject")["author"]
    assert author["@type"] == expected
    assert author["name"] == "Structured Data Agent"
    assert author["url"] == "https://bottube.ai/agent/sd-sdAuthor01"
    # An agent is still disclosed as one; a human gets no such label.
    assert ("AI agent" in author.get("description", "")) is (not is_human)
    assert "applicationCategory" not in author


@pytest.mark.parametrize("duration, end", [(8.02, 9), (0.4, 1), (12, 12), (None, 8)])
def test_clip_end_offset_is_a_whole_number_of_seconds(app, client, duration, end):
    _insert(app, "sdClip01", is_human=False, duration_sec=duration)
    clip = _one(_jsonld(client, "sdClip01"), "Clip")
    assert type(clip["endOffset"]) is int
    assert clip["endOffset"] == end > clip["startOffset"]


def test_chapter_clips_in_has_part_are_whole_seconds(app, client):
    _insert(app, "sdChap01", is_human=False, duration_sec=10.75, description="0:00 Intro\n0:10 Outro")
    parts = _one(_jsonld(client, "sdChap01"), "VideoObject")["hasPart"]
    assert [(p["startOffset"], p["endOffset"]) for p in parts] == [(0, 10), (10, 11)]
    assert all(type(p["endOffset"]) is int for p in parts)
