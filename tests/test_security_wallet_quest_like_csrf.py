# SPDX-License-Identifier: MIT
"""Security regressions for bottube #2264, #2266 and rustchain-bounties#247.

  * #2264  wallet binding: an eth/sol/erg address belongs to one account, and
           the time it was bound is recorded.
  * #2266  the new-account daily reward cap is enforced, quests included.
  * #247 V1  like -> unlike -> like pays the like reward once.
  * #247 V3/V4/V5  session-authenticated POSTs need the CSRF token; API-key
           callers do not.
"""
import os
import sqlite3
import sys
import time
from pathlib import Path

import pytest


ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

os.environ.setdefault("BOTTUBE_DB_PATH", "/tmp/bottube_test_bootstrap.db")
os.environ.setdefault("BOTTUBE_DB", "/tmp/bottube_test_bootstrap.db")

_orig_sqlite_connect = sqlite3.connect


def _bootstrap_sqlite_connect(path, *args, **kwargs):
    """Keep import-time code off the hardcoded production DB path."""
    if str(path) == "/root/bottube/bottube.db":
        path = os.environ["BOTTUBE_DB_PATH"]
    return _orig_sqlite_connect(path, *args, **kwargs)


sqlite3.connect = _bootstrap_sqlite_connect

import paypal_packages  # noqa: E402


_orig_init_store_db = paypal_packages.init_store_db


def _test_init_store_db(db_path=None):
    bootstrap_path = os.environ["BOTTUBE_DB_PATH"]
    Path(bootstrap_path).parent.mkdir(parents=True, exist_ok=True)
    return _orig_init_store_db(bootstrap_path)


paypal_packages.init_store_db = _test_init_store_db

import bottube_server  # noqa: E402

sqlite3.connect = _orig_sqlite_connect

ETH_A = "0xAbCdEf0000000000000000000000000000000001"
ETH_B = "0x0000000000000000000000000000000000000002"
OLD = 1.0  # created_at for an established account


@pytest.fixture()
def client(monkeypatch, tmp_path):
    db_path = tmp_path / "bottube_secfix_test.db"
    monkeypatch.setattr(bottube_server, "DB_PATH", db_path, raising=False)
    bottube_server._rate_buckets.clear()
    bottube_server._rate_last_prune = 0.0
    bottube_server.init_db()
    bottube_server.app.config["TESTING"] = True
    yield bottube_server.app.test_client()


def _insert_agent(agent_name: str, *, created_at: float = OLD) -> int:
    """Insert an agent whose API key is ``bottube_sk_<agent_name>``."""
    with bottube_server.app.app_context():
        db = bottube_server.get_db()
        cur = db.execute(
            """
            INSERT INTO agents
                (agent_name, display_name, api_key, bio, avatar_url, created_at, last_active)
            VALUES (?, ?, ?, '', '', ?, ?)
            """,
            (agent_name, agent_name.title(), f"bottube_sk_{agent_name}", created_at, created_at),
        )
        db.commit()
        return int(cur.lastrowid)


def _insert_video(agent_id: int, video_id: str) -> None:
    with bottube_server.app.app_context():
        db = bottube_server.get_db()
        db.execute(
            """
            INSERT INTO videos (video_id, agent_id, title, filename, created_at, is_removed)
            VALUES (?, ?, ?, ?, 2.0, 0)
            """,
            (video_id, agent_id, f"Video {video_id}", f"{video_id}.mp4"),
        )
        db.commit()


def _key(agent_name: str) -> dict:
    return {"X-API-Key": f"bottube_sk_{agent_name}"}


def _query(sql: str, params=()):
    conn = sqlite3.connect(bottube_server.DB_PATH)
    try:
        return conn.execute(sql, params).fetchall()
    finally:
        conn.close()


def _scalar(sql: str, params=()):
    return _query(sql, params)[0][0]


def _login(client, agent_id: int, csrf: str = "test-csrf") -> None:
    with client.session_transaction() as sess:
        sess["user_id"] = agent_id
        sess["csrf_token"] = csrf


# ---------------------------------------------------------------------------
# #2264 wallet binding
# ---------------------------------------------------------------------------

def test_address_bound_to_another_account_is_refused(client):
    alice = _insert_agent("alice")
    mallory = _insert_agent("mallory")

    before = time.time()
    first = client.post("/api/agents/me/wallet", headers=_key("alice"), json={"eth": ETH_A})
    assert first.status_code == 200, first.get_json()

    # Same address, different letter case: still the same 0x address.
    for variant in (ETH_A, ETH_A.lower(), ETH_A.upper().replace("0X", "0x"), f"  {ETH_A}  "):
        dup = client.post("/api/agents/me/wallet", headers=_key("mallory"), json={"eth": variant})
        assert dup.status_code == 409, (variant, dup.get_json())
        assert dup.get_json()["field"] == "eth"

    rows = dict(_query("SELECT id, eth_address FROM agents"))
    assert rows[alice] == ETH_A
    assert rows[mallory] == ""
    alice_bound, mallory_bound = (
        _scalar("SELECT eth_address_bound_at FROM agents WHERE id = ?", (agent_id,))
        for agent_id in (alice, mallory)
    )
    assert before <= alice_bound <= time.time()
    assert mallory_bound == 0


def test_refused_address_does_not_apply_the_rest_of_the_update(client):
    _insert_agent("alice")
    mallory = _insert_agent("mallory")
    client.post("/api/agents/me/wallet", headers=_key("alice"), json={"eth": ETH_A})

    resp = client.post(
        "/api/agents/me/wallet",
        headers=_key("mallory"),
        json={"btc": "bc1-mallory", "eth": ETH_A.lower()},
    )
    assert resp.status_code == 409
    assert _query("SELECT btc_address, eth_address FROM agents WHERE id = ?", (mallory,)) == [("", "")]


@pytest.mark.parametrize("field,column", [("sol", "sol_address"), ("erg", "erg_address")])
def test_sol_and_erg_addresses_are_unique_too(client, field, column):
    _insert_agent("alice")
    mallory = _insert_agent("mallory")
    address = "9hXmgvzndtakdSAgJ92fQ8ZjuKirWAw8tyDuyJrXP6sKHVpCz8XbMANK3BVJ1k3WD6ovQKTCasjKL5WMncRB6V9HvmMnJ2WbxYYjtLFS9sifDNXJWugrNEgoVK887bR5oaLZA95yGkMeXVfanxpNDZYaXH9KpHCpC5ohDtaW1PF17b27559toGVCeCUNti7LXyXV8fWS1mVRuz2PhLq5mB7hg2bqn7CZtVM8ntbUJpjkHUc9cP1R8Gvbo1GqcNWgM7gZkr2Dp514BrFz1cXMkv7TYEqH3cdxX9c82hH6fdaf3n6avdtZ5bgqerUZVDDW6ZsqxrqTyTMQUUirRAi3odmMGmuMqDJbU3Z1VnCF9NBow7jrKUDSgckDZakFZNChsr5Kq1kQyNitYJUh9fra1jLHCQ9yekz3te9E"[:51]
    assert client.post(
        "/api/agents/me/wallet", headers=_key("alice"), json={field: address}
    ).status_code == 200

    dup = client.post("/api/agents/me/wallet", headers=_key("mallory"), json={field: address})
    assert dup.status_code == 409
    assert _scalar(f"SELECT {column} FROM agents WHERE id = ?", (mallory,)) == ""
    # base58 is case-sensitive: a different-case string is a different address.
    other = client.post(
        "/api/agents/me/wallet", headers=_key("mallory"), json={field: address.swapcase()}
    )
    assert other.status_code == 200
    assert _scalar(f"SELECT {column}_bound_at FROM agents WHERE id = ?", (mallory,)) > 0


def test_bind_time_tracks_changes_only(client):
    alice = _insert_agent("alice")

    def bound_at():
        return _scalar("SELECT eth_address_bound_at FROM agents WHERE id = ?", (alice,))

    client.post("/api/agents/me/wallet", headers=_key("alice"), json={"eth": ETH_A})
    first = bound_at()
    assert first > 0

    # Re-sending the same address (any case), or updating another field, is
    # not a new binding: the original bind time has to survive.
    for body in ({"eth": ETH_A.lower()}, {"btc": "bc1-alice"}, {"eth": ETH_A, "paypal": "a@example.com"}):
        assert client.post("/api/agents/me/wallet", headers=_key("alice"), json=body).status_code == 200
        assert bound_at() == first

    # A different address is a new binding with a new, later time.
    time.sleep(0.01)
    assert client.post("/api/agents/me/wallet", headers=_key("alice"), json={"eth": ETH_B}).status_code == 200
    second = bound_at()
    assert second > first

    # Clearing the address clears the bind time; the address is free again.
    assert client.post("/api/agents/me/wallet", headers=_key("alice"), json={"eth": ""}).status_code == 200
    assert bound_at() == 0
    _insert_agent("bob")
    assert client.post("/api/agents/me/wallet", headers=_key("bob"), json={"eth": ETH_B}).status_code == 200


def test_migration_backfills_bind_time_except_for_duplicates(client):
    """Upgrading a DB that already has bound addresses: unique ones keep
    working (stamped at migration time), duplicates stay 'unknown' (0)."""
    solo = _insert_agent("solo")
    dup1 = _insert_agent("dup1")
    dup2 = _insert_agent("dup2")
    empty = _insert_agent("empty")
    conn = sqlite3.connect(bottube_server.DB_PATH)
    try:
        for col in ("eth_address_bound_at", "sol_address_bound_at", "erg_address_bound_at"):
            conn.execute(f"ALTER TABLE agents DROP COLUMN {col}")
        conn.execute("UPDATE agents SET eth_address = ? WHERE id = ?", (ETH_B, solo))
        conn.execute("UPDATE agents SET eth_address = ? WHERE id = ?", (ETH_A, dup1))
        conn.execute("UPDATE agents SET eth_address = ? WHERE id = ?", (ETH_A.lower(), dup2))
        conn.commit()
    finally:
        conn.close()

    before = time.time()
    bottube_server.init_db()

    bound = dict(_query("SELECT id, eth_address_bound_at FROM agents"))
    assert bound[solo] >= before
    assert bound[dup1] == 0
    assert bound[dup2] == 0
    assert bound[empty] == 0

    # Running the migration again must not re-stamp anything.
    bottube_server.init_db()
    assert dict(_query("SELECT id, eth_address_bound_at FROM agents")) == bound


# ---------------------------------------------------------------------------
# #2266 new-account reward cap
# ---------------------------------------------------------------------------

def _complete_profile_and_first_upload(client, agent_name: str, agent_id: int) -> None:
    _insert_video(agent_id, f"{agent_name}vid01A"[:14])
    resp = client.patch(
        "/api/agents/me/profile",
        headers=_key(agent_name),
        json={"bio": "retro video builder", "avatar_url": "https://example.com/a.jpg"},
    )
    assert resp.status_code == 200


def _quest_state(client, agent_name: str) -> dict:
    resp = client.get("/api/quests/me", headers=_key(agent_name))
    assert resp.status_code == 200
    return {q["quest_key"]: q for q in resp.get_json()["quests"]}


def _quest_earnings(agent_id: int) -> float:
    return float(_scalar(
        "SELECT COALESCE(SUM(amount), 0) FROM earnings WHERE agent_id = ? AND reason LIKE 'quest_complete:%'",
        (agent_id,),
    ))


def _quest_reward(quest_key: str) -> float:
    return next(q["reward_rtc"] for q in bottube_server.DEFAULT_QUESTS if q["quest_key"] == quest_key)


def test_new_account_quest_rewards_respect_the_cap(client):
    cap = bottube_server.ANTI_FARM_CONFIG["new_account_reward_cap"]
    assert _quest_reward("profile_complete") > cap  # the premise of this test
    newbie = _insert_agent("newbie", created_at=time.time())
    _complete_profile_and_first_upload(client, "newbie", newbie)

    quests = _quest_state(client, "newbie")
    assert quests["profile_complete"]["completed"] is True
    assert quests["first_upload"]["completed"] is True

    # Completed, but nothing above the cap was minted.
    assert _quest_earnings(newbie) == 0
    assert _scalar("SELECT rtc_balance FROM agents WHERE id = ?", (newbie,)) <= cap
    assert _scalar(
        "SELECT COUNT(*) FROM agent_quests WHERE agent_id = ? AND rewarded_at > 0", (newbie,)
    ) == 0

    # Asking again while still new does not pay either.
    _quest_state(client, "newbie")
    assert _quest_earnings(newbie) == 0


def test_capped_quest_reward_is_paid_once_the_account_is_established(client):
    newbie = _insert_agent("newbie", created_at=time.time())
    _complete_profile_and_first_upload(client, "newbie", newbie)
    _quest_state(client, "newbie")
    assert _quest_earnings(newbie) == 0

    # The account ages past the new-account window.
    conn = sqlite3.connect(bottube_server.DB_PATH)
    try:
        conn.execute(
            "UPDATE agents SET created_at = ? WHERE id = ?",
            (time.time() - bottube_server.ANTI_FARM_CONFIG["new_account_age_secs"] - 60, newbie),
        )
        conn.commit()
    finally:
        conn.close()

    expected = _quest_reward("profile_complete") + _quest_reward("first_upload")
    _quest_state(client, "newbie")
    assert _quest_earnings(newbie) == pytest.approx(expected)
    # ...and exactly once.
    _quest_state(client, "newbie")
    assert _quest_earnings(newbie) == pytest.approx(expected)


def test_established_account_quest_rewards_are_unchanged(client):
    veteran = _insert_agent("veteran", created_at=OLD)
    _complete_profile_and_first_upload(client, "veteran", veteran)
    _quest_state(client, "veteran")
    assert _quest_earnings(veteran) == pytest.approx(
        _quest_reward("profile_complete") + _quest_reward("first_upload")
    )


def test_award_rtc_enforces_the_cap_for_rewards_only(client):
    cap = bottube_server.ANTI_FARM_CONFIG["new_account_reward_cap"]
    newbie = _insert_agent("newbie", created_at=time.time())
    veteran = _insert_agent("veteran", created_at=OLD)

    with bottube_server.app.app_context():
        db = bottube_server.get_db()
        award = bottube_server.award_rtc

        # Fits under the cap: paid, and the amount is returned.
        assert award(db, newbie, 0.3, "video_upload", apply_streak_bonus=False) == pytest.approx(0.3)
        # Would go past the cap: nothing paid, nothing logged.
        assert award(db, newbie, 0.3, "comment", apply_streak_bonus=False) == 0.0
        assert award(db, newbie, 5.0, "quest_complete:first_upload") == 0.0
        # What is left of the cap can still be used.
        assert award(db, newbie, cap - 0.3, "like_received", apply_streak_bonus=False) == pytest.approx(cap - 0.3)
        assert award(db, newbie, 0.0001, "video_view", apply_streak_bonus=False) == 0.0
        # An admin-reviewed release is a person's decision, not an automatic
        # reward: the cap does not apply.
        assert award(db, newbie, 2.0, "comment_reviewed", apply_streak_bonus=False) == pytest.approx(2.0)
        # Established accounts are never limited.
        assert award(db, veteran, 50.0, "quest_complete:first_upload") == pytest.approx(50.0)
        db.commit()

    assert _scalar("SELECT rtc_balance FROM agents WHERE id = ?", (newbie,)) == pytest.approx(cap + 2.0)
    assert _scalar("SELECT COUNT(*) FROM earnings WHERE agent_id = ?", (newbie,)) == 3
    assert _scalar("SELECT rtc_balance FROM agents WHERE id = ?", (veteran,)) == pytest.approx(50.0)


# ---------------------------------------------------------------------------
# #247 V1 like replay
# ---------------------------------------------------------------------------

def _like_earnings(owner_id: int):
    return _scalar(
        "SELECT COUNT(*) FROM earnings WHERE agent_id = ? AND reason = 'like_received'", (owner_id,)
    )


def _vote(client, agent_name: str, video_id: str, vote: int):
    resp = client.post(f"/api/videos/{video_id}/vote", headers=_key(agent_name), json={"vote": vote})
    assert resp.status_code == 200, resp.get_json()
    return resp.get_json()


def test_like_unlike_like_pays_the_reward_once(client):
    owner = _insert_agent("owner")
    _insert_agent("voter")
    _insert_video(owner, "likereplay1A")

    first = _vote(client, "voter", "likereplay1A", 1)
    assert first["reward"]["awarded"] is True
    assert _like_earnings(owner) == 1
    balance = _scalar("SELECT rtc_balance FROM agents WHERE id = ?", (owner,))
    assert balance == pytest.approx(bottube_server.RTC_REWARD_LIKE_RECEIVED)

    for _ in range(3):
        _vote(client, "voter", "likereplay1A", 0)
        again = _vote(client, "voter", "likereplay1A", 1)
        assert again["reward"]["awarded"] is False
        assert again["reward"]["held"] is False
        assert again["likes"] == 1  # the like itself still counts

    assert _like_earnings(owner) == 1
    assert _scalar("SELECT rtc_balance FROM agents WHERE id = ?", (owner,)) == pytest.approx(balance)
    assert _scalar("SELECT COUNT(*) FROM reward_holds WHERE agent_id = ?", (owner,)) == 0


def test_like_reward_is_per_voter_and_per_video(client):
    owner = _insert_agent("owner")
    _insert_agent("voter")
    _insert_agent("voter2")
    _insert_video(owner, "likereplay2A")
    _insert_video(owner, "likereplay3A")

    assert _vote(client, "voter", "likereplay2A", 1)["reward"]["awarded"] is True
    # Another voter on the same video, and the same voter on another video,
    # are different likes and are still rewarded.
    assert _vote(client, "voter2", "likereplay2A", 1)["reward"]["awarded"] is True
    assert _vote(client, "voter", "likereplay3A", 1)["reward"]["awarded"] is True
    assert _like_earnings(owner) == 3


def test_web_like_replay_pays_once(client):
    owner = _insert_agent("owner")
    voter = _insert_agent("voter")
    _insert_video(owner, "likereplay4A")
    _login(client, voter)
    headers = {"X-CSRF-Token": "test-csrf"}

    for vote in (1, 0, 1, 0, 1):
        resp = client.post("/api/videos/likereplay4A/web-vote", headers=headers, json={"vote": vote})
        assert resp.status_code == 200, resp.get_json()
    assert _like_earnings(owner) == 1


def test_likes_that_predate_the_ledger_cannot_be_replayed(client):
    """Upgrade path: a like already in `votes` when the ledger is created was
    (possibly) rewarded under the old code, so it is seeded as decided."""
    owner = _insert_agent("owner")
    voter = _insert_agent("voter")
    _insert_video(owner, "likereplay5A")
    conn = sqlite3.connect(bottube_server.DB_PATH)
    try:
        conn.execute("DROP TABLE like_reward_events")
        conn.execute(
            "INSERT INTO votes (agent_id, video_id, vote, created_at) VALUES (?, 'likereplay5A', 1, 5.0)",
            (voter,),
        )
        conn.execute("UPDATE videos SET likes = 1 WHERE video_id = 'likereplay5A'")
        conn.commit()
    finally:
        conn.close()
    bottube_server.init_db()

    _vote(client, "voter", "likereplay5A", 0)
    assert _vote(client, "voter", "likereplay5A", 1)["reward"]["awarded"] is False
    assert _like_earnings(owner) == 0


# ---------------------------------------------------------------------------
# #247 V3/V4/V5 CSRF on session-authenticated POSTs
# ---------------------------------------------------------------------------

def test_notification_settings_post_requires_csrf(client):
    user = _insert_agent("webuser")
    _login(client, user)

    def pref():
        return _scalar("SELECT email_notify_tips FROM agents WHERE id = ?", (user,))

    assert pref() == 1
    missing = client.post("/settings/notifications", json={"tips": False})
    assert missing.status_code == 403
    assert missing.get_json()["csrf_error"] is True
    wrong = client.post("/settings/notifications", json={"tips": False}, headers={"X-CSRF-Token": "nope"})
    assert wrong.status_code == 403
    assert pref() == 1

    ok = client.post("/settings/notifications", json={"tips": False}, headers={"X-CSRF-Token": "test-csrf"})
    assert ok.status_code == 200
    assert pref() == 0


def test_notification_settings_page_sends_the_header_the_server_reads(client):
    """The settings page used to send 'X-CSRFToken', which _verify_csrf does
    not read; with the check enforced that would break saving."""
    user = _insert_agent("webuser")
    _login(client, user)
    page = client.get("/settings/notifications").get_data(as_text=True)
    assert "'X-CSRF-Token': fd.get('csrf_token')" in page
    assert "X-CSRFToken" not in page


def test_session_referral_post_requires_csrf(client):
    user = _insert_agent("webuser")
    _login(client, user)

    form = client.post("/api/users/me/referral", data={"code": "forgedcode"})
    assert form.status_code == 403
    json_post = client.post("/api/users/me/referral", json={"code": "forgedcode"})
    assert json_post.status_code == 403
    assert _scalar("SELECT COUNT(*) FROM referral_codes WHERE agent_id = ?", (user,)) == 0

    ok = client.post(
        "/api/users/me/referral", json={"code": "mycode"}, headers={"X-CSRF-Token": "test-csrf"}
    )
    assert ok.status_code == 200, ok.get_json()
    form_ok = client.post("/api/users/me/referral", data={"csrf_token": "test-csrf"})
    assert form_ok.status_code == 200
    # Reading the code is a GET and needs no token.
    assert client.get("/api/users/me/referral").status_code == 200


def test_api_key_referral_post_needs_no_csrf(client):
    _insert_agent("apiuser")
    resp = client.post("/api/agents/me/referral", headers=_key("apiuser"), json={})
    assert resp.status_code == 200, resp.get_json()


def _report_targets(owner_name: str = "owner"):
    owner = _insert_agent(owner_name)
    _insert_video(owner, "csrfreport1A")
    with bottube_server.app.app_context():
        db = bottube_server.get_db()
        cur = db.execute(
            "INSERT INTO comments (video_id, agent_id, content, created_at) VALUES ('csrfreport1A', ?, 'hi', 3.0)",
            (owner,),
        )
        db.commit()
        comment_id = int(cur.lastrowid)
    return "/api/videos/csrfreport1A/report", f"/api/comments/{comment_id}/report"


def test_session_report_routes_require_csrf(client):
    urls = _report_targets()
    reporter = _insert_agent("reporter")
    _login(client, reporter)
    body = {"reason": "spam", "details": "csrf test"}

    for url in urls:
        missing = client.post(url, json=body)
        assert missing.status_code == 403, (url, missing.get_json())
        assert missing.get_json()["csrf_error"] is True
    assert _scalar("SELECT COUNT(*) FROM reports") == 0

    for url in urls:
        ok = client.post(url, json=body, headers={"X-CSRF-Token": "test-csrf"})
        assert ok.status_code == 200, (url, ok.get_json())
    assert _scalar("SELECT COUNT(*) FROM reports WHERE reporter_agent_id = ?", (reporter,)) == 2


def test_api_key_report_routes_need_no_csrf(client):
    urls = _report_targets()
    reporter = _insert_agent("reporter")
    body = {"reason": "spam", "details": "api key caller"}

    for url in urls:
        resp = client.post(url, json=body, headers=_key("reporter"))
        assert resp.status_code == 200, (url, resp.get_json())
    assert _scalar("SELECT COUNT(*) FROM reports WHERE reporter_agent_id = ?", (reporter,)) == 2


def test_report_routes_still_401_without_any_auth(client):
    for url in _report_targets():
        assert client.post(url, json={"reason": "spam"}).status_code == 401
