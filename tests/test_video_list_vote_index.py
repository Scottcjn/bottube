# SPDX-License-Identifier: MIT
"""GET /api/videos looks up the newest vote of every video on each request.

Without an index that starts with votes.video_id, SQLite scanned the whole
votes table once per video, which took about 10 seconds in production.
"""
import bottube_server
from tests.test_quests import client  # noqa: F401  (fixture)


def test_newest_vote_of_a_video_is_found_through_an_index(client):  # noqa: F811
    with bottube_server.app.app_context():
        plan = [
            row[3]
            for row in bottube_server.get_db().execute(
                "EXPLAIN QUERY PLAN SELECT (SELECT MAX(vt.created_at) FROM votes vt"
                " WHERE vt.video_id = v.video_id) FROM videos v"
            )
        ]
    assert any("idx_votes_video (video_id=?)" in step for step in plan), plan
