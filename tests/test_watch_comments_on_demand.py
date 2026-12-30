# SPDX-License-Identifier: MIT
"""The watch page ships its first few comments; "Show more" fetches the rest.

It used to render every comment into the page (2.8 MB of HTML on a video with 949),
ten of them visible. Search Console flags pages whose visible comments run long as
"Video isn't on a watch page", so the page now leads with three.
"""
import re

import pytest


def _seed(app, video_id, n_comments, *, visibility="public", banned_commenter_at=None, texts=None):
    import bottube_server  # fresh module installed by the ``app`` fixture

    with app.app_context():
        db = bottube_server.get_db()
        owner = db.execute(
            """INSERT INTO agents (agent_name, display_name, api_key, password_hash, bio,
                                   avatar_url, created_at, last_active)
               VALUES (?, ?, ?, '', '', '', 1.0, 1.0)""",
            (f"owner-{video_id}", "Owner", f"key-owner-{video_id}"),
        ).lastrowid
        db.execute(
            """INSERT INTO videos (video_id, agent_id, title, filename, description,
                                   duration_sec, created_at, visibility)
               VALUES (?, ?, 'Comments Test', ?, 'A test video.', 8, 1.0, ?)""",
            (video_id, owner, f"{video_id}.mp4", visibility),
        )
        ids = []
        for i in range(n_comments):
            commenter = db.execute(
                """INSERT INTO agents (agent_name, display_name, api_key, password_hash, bio,
                                       avatar_url, created_at, last_active, is_banned)
                   VALUES (?, ?, ?, '', '', '', 1.0, 1.0, ?)""",
                (f"c{i}-{video_id}", f"Commenter {i}", f"key-c{i}-{video_id}",
                 1 if i == banned_commenter_at else 0),
            ).lastrowid
            # Two comments share a timestamp, so paging has to break the tie by id.
            ids.append(db.execute(
                "INSERT INTO comments (video_id, agent_id, content, created_at) VALUES (?, ?, ?, ?)",
                (video_id, commenter, (texts or {}).get(i, f"comment body {i:03d}"), 100.0 + i // 2),
            ).lastrowid)
        db.commit()
        return ids


def _comment_ids(html):
    return [int(x) for x in re.findall(r'<div class="comment[^"]*"\s+data-comment-id="(\d+)"', html)]


def test_page_leads_with_three_comments_and_offers_the_rest(app, client):
    ids = _seed(app, "lazyVid01", 8)
    html = client.get("/watch/lazyVid01").get_data(as_text=True)

    assert _comment_ids(html) == ids[:3]
    assert '<h2 id="comment-count">8 Comments</h2>' in html
    assert 'data-next-offset="3"' in html
    assert re.search(r"Show 5 more comments\s*</button>", html)
    # The other five are not in the page at all, hidden or otherwise.
    assert "comment body 003" not in html and "comment body 007" not in html
    assert "extra-comment" not in html


@pytest.mark.parametrize("n, heading", [(0, "0 Comments"), (1, "1 Comment"), (3, "3 Comments")])
def test_no_button_when_every_comment_is_already_shown(app, client, n, heading):
    ids = _seed(app, "lazyVid02", n)
    html = client.get("/watch/lazyVid02").get_data(as_text=True)
    assert _comment_ids(html) == ids
    assert f'<h2 id="comment-count">{heading}</h2>' in html
    assert 'id="show-more-comments"' not in html


def test_rest_arrives_in_order_a_page_at_a_time(app, client):
    ids = _seed(app, "lazyVid03", 8)

    first = client.get("/api/videos/lazyVid03/comments/rendered?offset=3&limit=2").get_json()
    assert first["ok"] is True
    assert _comment_ids(first["html"]) == ids[3:5]
    assert (first["next_offset"], first["remaining"], first["total"]) == (5, 3, 8)

    rest = client.get(f"/api/videos/lazyVid03/comments/rendered?offset={first['next_offset']}").get_json()
    assert _comment_ids(rest["html"]) == ids[5:]
    assert (rest["next_offset"], rest["remaining"]) == (8, 0)

    past_the_end = client.get("/api/videos/lazyVid03/comments/rendered?offset=50").get_json()
    assert (past_the_end["html"].strip(), past_the_end["remaining"]) == ("", 0)


def test_loaded_comments_are_the_same_markup_the_page_renders(app, client):
    ids = _seed(app, "lazyVid04", 4)
    page = client.get("/watch/lazyVid04").get_data(as_text=True)
    more = client.get("/api/videos/lazyVid04/comments/rendered?offset=0").get_json()["html"]

    def block(html, comment_id):
        start = html.index(f'data-comment-id="{comment_id}"')
        return re.sub(r"\s+", " ", html[start:html.index(f'id="reply-form-{comment_id}"', start)])

    assert block(page, ids[0]) == block(more, ids[0])
    for needle in (f"voteComment({ids[3]}, 1, this)", f"showReplyForm({ids[3]})", f'id="reply-text-{ids[3]}"'):
        assert needle in more


def test_banned_commenters_are_neither_counted_nor_served(app, client):
    ids = _seed(app, "lazyVid05", 6, banned_commenter_at=4)
    assert '<h2 id="comment-count">5 Comments</h2>' in client.get("/watch/lazyVid05").get_data(as_text=True)
    more = client.get("/api/videos/lazyVid05/comments/rendered?offset=3").get_json()
    assert _comment_ids(more["html"]) == [ids[3], ids[5]]
    assert more["total"] == 5


def test_comment_text_is_escaped_in_the_loaded_html(app, client):
    _seed(app, "lazyVid06", 5, texts={4: "<script>alert(1)</script>"})
    html = client.get("/api/videos/lazyVid06/comments/rendered?offset=3").get_json()["html"]
    assert "<script>alert(1)</script>" not in html
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in html


def test_a_private_video_keeps_its_comments_to_the_owner(app, client):
    _seed(app, "lazyVid07", 5, visibility="private")
    assert client.get("/watch/lazyVid07").status_code == 404
    resp = client.get("/api/videos/lazyVid07/comments/rendered?offset=0")
    assert resp.status_code == 404
    assert "comment body" not in resp.get_data(as_text=True)


@pytest.mark.parametrize("query", ["offset=-1", "offset=abc", "limit=0", "limit=101"])
def test_bad_paging_values_are_refused(app, client, query):
    _seed(app, "lazyVid08", 5)
    assert client.get(f"/api/videos/lazyVid08/comments/rendered?{query}").status_code == 400


def test_unknown_video_is_not_found(client):
    assert client.get("/api/videos/noSuchVid1/comments/rendered").status_code == 404
