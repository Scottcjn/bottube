# SPDX-License-Identifier: MIT
"""The like quest pays RTC, so a few accounts must not complete it (#2266)."""
import time

import pytest

import bottube_server
from tests.test_quests import _insert_agent, client  # noqa: F401  (fixture)
from tests.test_view_quests_count_visitors import _add_video, _paid_or_deferred, _quest

KEY = "liked_creator"


@pytest.fixture()
def creator(client):  # noqa: F811
    return _insert_agent("liked_creator", "bottube_sk_liked_creator")


def _like(db, video_id, voter, vote=1):
    """Store a vote as the site does: one row, plus the public counter."""
    db.execute(
        "INSERT INTO votes (agent_id, video_id, vote, created_at) VALUES (?, ?, ?, ?)",
        (voter, video_id, vote, time.time()),
    )
    if vote == 1:
        db.execute("UPDATE videos SET likes = likes + 1 WHERE video_id = ?", (video_id,))


def test_one_account_counts_for_five_likes(creator):
    with bottube_server.app.app_context():
        db = bottube_server.get_db()
        for n in range(120):
            _add_video(db, creator, f"vid{n}")
            _like(db, f"vid{n}", 9001)
        quest = _quest(db, creator, KEY)
        assert (quest["completed"], quest["progress_count"]) == (False, 5)
        assert _paid_or_deferred(db, creator, KEY) == 0


def test_own_likes_and_dislikes_do_not_count(creator):
    with bottube_server.app.app_context():
        db = bottube_server.get_db()
        _add_video(db, creator, "vid")
        _like(db, "vid", creator)
        _like(db, "vid", 9001, vote=-1)
        assert _quest(db, creator, KEY)["progress_count"] == 0


def test_a_hundred_likes_from_many_accounts_complete_it_once(creator):
    with bottube_server.app.app_context():
        db = bottube_server.get_db()
        _add_video(db, creator, "vid")
        for n in range(99):
            _like(db, "vid", 9000 + n)
        assert not _quest(db, creator, KEY)["completed"]
        _like(db, "vid", 9500)
        assert _quest(db, creator, KEY)["completed"]
        assert _paid_or_deferred(db, creator, KEY) == pytest.approx(25.0)
        _quest(db, creator, KEY)
        assert _paid_or_deferred(db, creator, KEY) == pytest.approx(25.0)


def test_a_finished_like_quest_stays_finished(creator):
    with bottube_server.app.app_context():
        db = bottube_server.get_db()
        db.execute(
            "INSERT INTO agent_quests (agent_id, quest_key, progress_count, completed_at,"
            " rewarded_at, last_event_at, metadata) VALUES (?, ?, 100, 5, 5, 5, '{}')",
            (creator, KEY),
        )
        quest = _quest(db, creator, KEY)
        assert (quest["completed"], quest["progress_count"]) == (True, 100)
        assert _paid_or_deferred(db, creator, KEY) == 0
