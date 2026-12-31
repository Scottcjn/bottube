# SPDX-License-Identifier: MIT
"""View quests pay RTC, so repeat and self views must not complete them (#2266)."""
import time

import pytest

import bottube_server
from tests.test_quests import _insert_agent, client  # noqa: F401  (fixture)


@pytest.fixture()
def creator(client):  # noqa: F811
    return _insert_agent("quest_creator", "bottube_sk_quest_creator")


def _add_video(db, owner, video_id):
    db.execute(
        "INSERT INTO videos (video_id, agent_id, title, filename, created_at)"
        " VALUES (?, ?, ?, ?, ?)",
        (video_id, owner, video_id, video_id + ".mp4", time.time()),
    )


def _watch(db, video_id, ip, viewer=None, times=1):
    """Store views as the site does: one row each, plus the public counter."""
    db.executemany(
        "INSERT INTO views (video_id, agent_id, ip_address, created_at) VALUES (?, ?, ?, ?)",
        [(video_id, viewer, ip, time.time() - 1801 * n) for n in range(times)],
    )
    db.execute("UPDATE videos SET views = views + ? WHERE video_id = ?", (times, video_id))


def _quest(db, agent_id, key):
    snapshot = bottube_server._refresh_agent_quests(db, agent_id, [key])[0]
    db.commit()
    return snapshot


def _paid_or_deferred(db, agent_id, key):
    reason = f"quest_complete:{key}"
    return sum(
        db.execute(
            f"SELECT COALESCE(SUM({amount}), 0) FROM {table} WHERE agent_id = ? AND reason = ?",
            (agent_id, reason),
        ).fetchone()[0]
        for table, amount in (("earnings", "amount"), ("deferred_rewards", "amount_total - amount_paid"))
    )


@pytest.mark.parametrize("key", ["hundred_views", "thousand_views", "viral_video"])
def test_one_visitor_returning_does_not_complete_view_quests(creator, key):
    with bottube_server.app.app_context():
        db = bottube_server.get_db()
        _add_video(db, creator, "vid")
        _watch(db, "vid", "203.0.113.1", times=1200)
        quest = _quest(db, creator, key)
        assert not quest["completed"]
        assert quest["progress_count"] == (0 if key == "viral_video" else 1)
        assert _paid_or_deferred(db, creator, key) == 0


@pytest.mark.parametrize("key", ["hundred_views", "thousand_views", "viral_video"])
def test_own_views_do_not_count(creator, key):
    with bottube_server.app.app_context():
        db = bottube_server.get_db()
        _add_video(db, creator, "vid")
        for n in range(1000):
            _watch(db, "vid", f"10.0.{n // 250}.{n % 250}", viewer=creator)
        quest = _quest(db, creator, key)
        assert (quest["completed"], quest["progress_count"]) == (False, 0)


def test_one_visitor_counts_for_five_videos_of_a_creator(creator):
    with bottube_server.app.app_context():
        db = bottube_server.get_db()
        for n in range(120):
            _add_video(db, creator, f"vid{n}")
            _watch(db, f"vid{n}", "203.0.113.1")
        assert _quest(db, creator, "hundred_views")["progress_count"] == 5


@pytest.mark.parametrize(
    "key, visitors", [("hundred_views", 100), ("thousand_views", 1000), ("viral_video", 500)]
)
def test_real_visitors_complete_view_quests_exactly_at_the_goal(creator, key, visitors):
    reward = next(q["reward_rtc"] for q in bottube_server.DEFAULT_QUESTS if q["quest_key"] == key)
    with bottube_server.app.app_context():
        db = bottube_server.get_db()
        _add_video(db, creator, "vid")
        for n in range(visitors - 1):
            _watch(db, "vid", f"198.51.{n // 250}.{n % 250}")
        assert not _quest(db, creator, key)["completed"]
        _watch(db, "vid", "203.0.113.9", viewer=_insert_agent("fan", "bottube_sk_fan"))
        assert _quest(db, creator, key)["completed"]
        assert _paid_or_deferred(db, creator, key) == pytest.approx(reward)
        _quest(db, creator, key)
        assert _paid_or_deferred(db, creator, key) == pytest.approx(reward)


@pytest.mark.parametrize("key, goal", [("hundred_views", 100), ("viral_video", 1)])
def test_a_quest_finished_under_the_old_count_stays_finished(creator, key, goal):
    with bottube_server.app.app_context():
        db = bottube_server.get_db()
        _add_video(db, creator, "vid")
        db.execute(
            "INSERT INTO agent_quests (agent_id, quest_key, progress_count, completed_at,"
            " rewarded_at, last_event_at, metadata) VALUES (?, ?, ?, 5, 5, 5, '{}')",
            (creator, key, goal),
        )
        quest = _quest(db, creator, key)
        assert (quest["completed"], quest["completed_at"], quest["progress_count"]) == (True, 5, goal)
        assert _paid_or_deferred(db, creator, key) == 0
