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


def _balance(agent_id: int) -> float:
    return float(_scalar("SELECT rtc_balance FROM agents WHERE id = ?", (agent_id,)))


def _deferred(agent_id: int) -> float:
    return float(_scalar(
        "SELECT COALESCE(SUM(amount_total - amount_paid), 0) FROM deferred_rewards WHERE agent_id = ?",
        (agent_id,),
    ))


def _set_agent(agent_id: int, **columns) -> None:
    conn = sqlite3.connect(bottube_server.DB_PATH)
    try:
        for column, value in columns.items():
            conn.execute(f"UPDATE agents SET {column} = ? WHERE id = ?", (value, agent_id))
        conn.commit()
    finally:
        conn.close()


def _age_earnings(agent_id: int, seconds: float) -> None:
    """Pretend this account's past payouts happened `seconds` ago."""
    conn = sqlite3.connect(bottube_server.DB_PATH)
    try:
        conn.execute(
            "UPDATE earnings SET created_at = created_at - ? WHERE agent_id = ?", (seconds, agent_id)
        )
        conn.commit()
    finally:
        conn.close()


DAY = 86400


def test_new_account_quest_rewards_respect_the_cap(client):
    cap = bottube_server.ANTI_FARM_CONFIG["new_account_reward_cap"]
    expected = _quest_reward("profile_complete") + _quest_reward("first_upload")
    assert expected > cap  # the premise of this test
    newbie = _insert_agent("newbie", created_at=time.time())
    _complete_profile_and_first_upload(client, "newbie", newbie)

    quests = _quest_state(client, "newbie")
    assert quests["profile_complete"]["completed"] is True
    assert quests["first_upload"]["completed"] is True

    # Only the cap was minted. The rest is held, not lost.
    assert _balance(newbie) == pytest.approx(cap)
    assert _quest_earnings(newbie) == pytest.approx(cap)
    assert _deferred(newbie) == pytest.approx(expected - cap)

    # Asking again the same day pays nothing more and defers nothing twice.
    _quest_state(client, "newbie")
    assert _balance(newbie) == pytest.approx(cap)
    assert _deferred(newbie) == pytest.approx(expected - cap)

    earnings = client.get("/api/agents/me/earnings", headers=_key("newbie")).get_json()
    assert earnings["deferred_rtc"] == pytest.approx(expected - cap)


def test_waiting_a_day_does_not_release_everything(client):
    """The #2266 hole: an unverified account that simply waits 24 hours must
    not get the whole quest table. It drips at the probation cap instead."""
    cfg = bottube_server.REWARD_TRUST_CONFIG
    expected = _quest_reward("profile_complete") + _quest_reward("first_upload")
    sybil = _insert_agent("sybil", created_at=time.time())
    _complete_profile_and_first_upload(client, "sybil", sybil)
    _quest_state(client, "sybil")
    first_day = _balance(sybil)

    # Two days later: past the new-account window, still unverified.
    _set_agent(sybil, created_at=time.time() - 2 * DAY)
    _age_earnings(sybil, 2 * DAY)
    _quest_state(client, "sybil")
    assert _balance(sybil) == pytest.approx(first_day + cfg["probation_daily_cap"])
    assert _balance(sybil) < expected
    # Same day again: the day's room is used up.
    _quest_state(client, "sybil")
    assert _balance(sybil) == pytest.approx(first_day + cfg["probation_daily_cap"])

    # Past probation the daily room is larger, still not unlimited.
    _set_agent(sybil, created_at=time.time() - 10 * DAY)
    _age_earnings(sybil, 2 * DAY)
    before = _balance(sybil)
    _quest_state(client, "sybil")
    assert _balance(sybil) == pytest.approx(before + cfg["seasoning_daily_cap"])
    assert _deferred(sybil) > 0


def test_deferred_rewards_are_paid_in_full_once_verified(client):
    """Honest users are paid: an account with a linked Google identity, past
    its first day, gets everything that was held, exactly once."""
    expected = _quest_reward("profile_complete") + _quest_reward("first_upload")
    newbie = _insert_agent("newbie", created_at=time.time())
    _complete_profile_and_first_upload(client, "newbie", newbie)
    _quest_state(client, "newbie")
    assert _balance(newbie) < expected

    _set_agent(newbie, created_at=time.time() - 2 * DAY, google_id="g-newbie")
    _quest_state(client, "newbie")
    assert _balance(newbie) == pytest.approx(expected)
    assert _quest_earnings(newbie) == pytest.approx(expected)
    assert _deferred(newbie) == 0
    _quest_state(client, "newbie")
    assert _balance(newbie) == pytest.approx(expected)


def test_a_verified_email_alone_does_not_release_the_backlog(client):
    """A mailbox is free to make. Verifying one leaves the account on the
    same caps as before, so the deferred backlog only drains at the capped
    rate; it is not paid out in one go."""
    cfg = bottube_server.REWARD_TRUST_CONFIG
    expected = _quest_reward("profile_complete") + _quest_reward("first_upload")
    farmer = _insert_agent("farmer", created_at=time.time())
    _complete_profile_and_first_upload(client, "farmer", farmer)
    _quest_state(client, "farmer")
    first_day = _balance(farmer)
    assert first_day == pytest.approx(bottube_server.ANTI_FARM_CONFIG["new_account_reward_cap"])

    # Day 3, email verified, yesterday's payout has aged out of the window.
    _set_agent(farmer, created_at=time.time() - 3 * DAY, email_verified=1)
    _age_earnings(farmer, 2 * DAY)
    _quest_state(client, "farmer")
    assert _balance(farmer) == pytest.approx(first_day + cfg["probation_daily_cap"])
    assert _deferred(farmer) == pytest.approx(expected - first_day - cfg["probation_daily_cap"])

    # Day 10: the seasoning cap, still not everything.
    _set_agent(farmer, created_at=time.time() - 10 * DAY)
    _age_earnings(farmer, 2 * DAY)
    _quest_state(client, "farmer")
    assert _balance(farmer) == pytest.approx(
        first_day + cfg["probation_daily_cap"] + cfg["seasoning_daily_cap"]
    )
    assert _deferred(farmer) > 0

    # Day 31: seasoned, the rest is paid.
    _set_agent(farmer, created_at=time.time() - 31 * DAY)
    _quest_state(client, "farmer")
    assert _balance(farmer) == pytest.approx(expected)
    assert _deferred(farmer) == 0


def test_established_account_quest_rewards_are_unchanged(client):
    veteran = _insert_agent("veteran", created_at=OLD)
    _complete_profile_and_first_upload(client, "veteran", veteran)
    _quest_state(client, "veteran")
    assert _quest_earnings(veteran) == pytest.approx(
        _quest_reward("profile_complete") + _quest_reward("first_upload")
    )
    assert _deferred(veteran) == 0
    assert _scalar("SELECT COUNT(*) FROM earnings WHERE agent_id = ?", (veteran,)) == 2


@pytest.mark.parametrize(
    "columns,age_days,expected_cap",
    [
        ({}, 0.5, "first_day"),
        ({"email_verified": 1}, 0.5, "first_day"),       # day one caps everyone
        ({}, 3, "probation"),
        ({}, 10, "seasoning"),
        ({}, 40, None),                                   # seasoned: no cap
        ({"email_verified": 1}, 3, "probation"),          # a mailbox is free: not trust
        ({"email_verified": 1}, 10, "seasoning"),
        ({"email_verified": 1}, 40, None),
        ({"google_id": "g-123"}, 1.5, None),              # Google or Pi: no cap after day one
        ({"google_id": "g-123"}, 3, None),
        ({"pi_uid": "pi-123"}, 3, None),
        ({"claimed": 1, "x_handle": "anyone"}, 3, "probation"),  # self-asserted: not trust
        ({"eth_address_verified_at": 5.0}, 3, "probation"),      # keys are free: not trust
        ({"is_banned": 1, "email_verified": 1}, 40, 0.0),
    ],
)
def test_reward_cap_follows_trust_signals(client, columns, age_days, expected_cap):
    caps = {
        "first_day": bottube_server.ANTI_FARM_CONFIG["new_account_reward_cap"],
        "probation": bottube_server.REWARD_TRUST_CONFIG["probation_daily_cap"],
        "seasoning": bottube_server.REWARD_TRUST_CONFIG["seasoning_daily_cap"],
    }
    agent = _insert_agent("subject", created_at=time.time() - age_days * DAY)
    _set_agent(agent, **columns)
    with bottube_server.app.app_context():
        cap = bottube_server._reward_daily_cap(bottube_server.get_db(), agent)
    assert cap == caps.get(expected_cap, expected_cap)


def test_open_anti_farm_holds_put_a_verified_account_back_under_the_cap(client):
    agent = _insert_agent("flagged", created_at=time.time() - 40 * DAY)
    _set_agent(agent, email_verified=1)
    limit = bottube_server.REWARD_TRUST_CONFIG["risk_hold_limit"]
    with bottube_server.app.app_context():
        db = bottube_server.get_db()
        assert bottube_server._reward_daily_cap(db, agent) is None
        for i in range(limit):
            db.execute(
                "INSERT INTO reward_holds (agent_id, event_type, event_ref, amount, status, created_at)"
                " VALUES (?, 'comment', ?, 0.001, 'pending', ?)",
                (agent, f"c{i}", time.time()),
            )
        db.commit()
        assert bottube_server._reward_daily_cap(db, agent) == pytest.approx(
            bottube_server.REWARD_TRUST_CONFIG["probation_daily_cap"]
        )
        # Resolved holds no longer count.
        db.execute("UPDATE reward_holds SET status = 'dismissed' WHERE agent_id = ?", (agent,))
        db.commit()
        assert bottube_server._reward_daily_cap(db, agent) is None


def test_unreadable_holds_mean_probation_not_a_clean_record(client, caplog):
    """If the anti-farm holds cannot be read the account is capped, even one
    that would otherwise have no cap. It is not treated as having zero holds."""
    agent = _insert_agent("trusted", created_at=time.time() - 40 * DAY)
    _set_agent(agent, google_id="g-trusted")
    with bottube_server.app.app_context():
        db = bottube_server.get_db()
        assert bottube_server._reward_daily_cap(db, agent) is None
        db.execute("ALTER TABLE reward_holds RENAME TO reward_holds_gone")
        db.commit()
        with caplog.at_level("ERROR"):
            cap = bottube_server._reward_daily_cap(db, agent)
    assert cap == pytest.approx(bottube_server.REWARD_TRUST_CONFIG["probation_daily_cap"])
    assert "cannot read reward_holds" in caplog.text


def _overflow_holds(agent_id: int):
    return _query(
        "SELECT event_ref, amount, status FROM reward_holds"
        " WHERE agent_id = ? AND event_type = ? ORDER BY id",
        (agent_id, bottube_server.DEFERRED_OVERFLOW_EVENT),
    )


def test_deferred_balance_is_limited_and_the_rest_is_held_for_review(client):
    """A capped account cannot bank an unlimited sum for the day its cap
    lifts. The backlog holds 25 RTC; anything more waits for a person."""
    cfg = bottube_server.REWARD_TRUST_CONFIG
    limit = cfg["deferred_balance_limit"]
    cap = cfg["probation_daily_cap"]
    agent = _insert_agent("banker", created_at=time.time() - 3 * DAY)
    with bottube_server.app.app_context():
        db = bottube_server.get_db()
        paid = bottube_server.award_rtc(db, agent, 100.0, "quest_complete:big", apply_streak_bonus=False)
        db.commit()
    assert paid == pytest.approx(cap)
    assert _balance(agent) == pytest.approx(cap)
    assert _deferred(agent) == pytest.approx(limit)
    holds = _overflow_holds(agent)
    assert len(holds) == 1
    assert holds[0][1] == pytest.approx(100.0 - cap - limit)
    assert holds[0][2] == "pending"
    # Nothing was created or lost: paid + deferred + held is the reward.
    assert cap + _deferred(agent) + holds[0][1] == pytest.approx(100.0)

    # A second reward the same day adds to the same hold, not a new line.
    with bottube_server.app.app_context():
        db = bottube_server.get_db()
        assert bottube_server.award_rtc(db, agent, 5.0, "comment", "vid0000001", apply_streak_bonus=False) == 0.0
        db.commit()
    assert _deferred(agent) == pytest.approx(limit)
    holds = _overflow_holds(agent)
    assert len(holds) == 1
    assert holds[0][1] == pytest.approx(105.0 - cap - limit)

    # Overflow holds are bookkeeping, not an anti-farm signal: however many
    # there are, they do not push the account back to the probation cap.
    with bottube_server.app.app_context():
        db = bottube_server.get_db()
        for i in range(cfg["risk_hold_limit"] + 1):
            db.execute(
                "INSERT INTO reward_holds (agent_id, event_type, event_ref, amount, status, created_at)"
                " VALUES (?, ?, ?, 1.0, 'pending', ?)",
                (agent, bottube_server.DEFERRED_OVERFLOW_EVENT, f"old{i}", time.time()),
            )
        db.execute("UPDATE agents SET created_at = ? WHERE id = ?", (time.time() - 40 * DAY, agent))
        db.commit()
        assert bottube_server._reward_daily_cap(db, agent) is None

    # When the cap lifts, only the 25 RTC backlog is paid automatically.
    with bottube_server.app.app_context():
        db = bottube_server.get_db()
        bottube_server._release_deferred_rewards(db, agent, bottube_server._reward_room(db, agent))
        db.commit()
    assert _balance(agent) == pytest.approx(cap + limit)
    assert _deferred(agent) == 0


def test_overflow_hold_is_paid_once_by_review_without_a_second_streak_bonus(client, monkeypatch):
    cfg = bottube_server.REWARD_TRUST_CONFIG
    monkeypatch.setattr(bottube_server, "_get_streak_bonus_multiplier", lambda days: 2.0)
    agent = _insert_agent("banker", created_at=time.time() - 3 * DAY)
    with bottube_server.app.app_context():
        db = bottube_server.get_db()
        bottube_server.award_rtc(db, agent, 50.0, "video_upload", "vid0000001")   # 100 with the bonus
        db.commit()
    held = 100.0 - cfg["probation_daily_cap"] - cfg["deferred_balance_limit"]
    hold_id, amount = _query(
        "SELECT id, amount FROM reward_holds WHERE agent_id = ? AND event_type = ?",
        (agent, bottube_server.DEFERRED_OVERFLOW_EVENT),
    )[0]
    assert amount == pytest.approx(held)

    admin = {"X-Admin-Key": bottube_server.ADMIN_KEY}
    before = _balance(agent)
    resp = client.post(f"/api/admin/reward-holds/{hold_id}/resolve", headers=admin, json={"action": "credit"})
    assert resp.status_code == 200, resp.get_json()
    assert _balance(agent) == pytest.approx(before + held)   # not doubled again

    # A reviewed hold is never reopened: the next overflow gets its own line.
    with bottube_server.app.app_context():
        db = bottube_server.get_db()
        bottube_server.award_rtc(db, agent, 1.0, "comment", "vid0000002", apply_streak_bonus=False)
        db.commit()
    holds = _overflow_holds(agent)
    assert [h[2] for h in holds] == ["credited", "pending"]
    assert holds[1][1] == pytest.approx(1.0)
    assert holds[0][0] != holds[1][0]


class _StaleReader:
    """Connection wrapper: after the first read of the deferred backlog,
    another connection pays the same rows before this one writes."""

    def __init__(self, conn, agent_id):
        self._conn = conn
        self._agent_id = agent_id
        self.raced = False

    def __getattr__(self, name):
        return getattr(self._conn, name)

    def execute(self, sql, params=()):
        cursor = self._conn.execute(sql, params)
        if not self.raced and "FROM deferred_rewards" in sql and "SELECT id" in sql:
            rows = cursor.fetchall()
            self.raced = True
            other = sqlite3.connect(bottube_server.DB_PATH)
            try:
                bottube_server._release_deferred_rewards(other, self._agent_id, None)
                other.commit()
            finally:
                other.close()

            class _Rows:
                def fetchall(self_inner):
                    return rows
            return _Rows()
        return cursor


def test_deferred_reward_is_not_paid_twice_from_a_stale_read(client):
    """The publish sweeper used to call award_rtc outside a transaction: it
    could read a deferred row, have another request pay it, and pay it again.
    The payment is now claimed in the UPDATE, so the second writer gets
    nothing."""
    agent = _insert_agent("seasoned", created_at=OLD)
    _backlog(agent, 5, amount=1.0)
    conn = sqlite3.connect(bottube_server.DB_PATH, isolation_level=None)   # autocommit: no transaction
    try:
        stale = _StaleReader(conn, agent)
        paid = bottube_server._release_deferred_rewards(stale, agent, None)
        assert stale.raced
    finally:
        conn.close()
    assert paid == 0.0
    assert _balance(agent) == pytest.approx(5.0)          # once, not 10.0
    assert _scalar("SELECT COUNT(*) FROM earnings WHERE agent_id = ?", (agent,)) == 5
    assert _scalar(
        "SELECT COUNT(*) FROM deferred_rewards WHERE agent_id = ? AND amount_paid > amount_total + 1e-9",
        (agent,),
    ) == 0


def test_award_rtc_defers_instead_of_dropping(client):
    cap = bottube_server.ANTI_FARM_CONFIG["new_account_reward_cap"]
    newbie = _insert_agent("newbie", created_at=time.time())
    veteran = _insert_agent("veteran", created_at=OLD)

    with bottube_server.app.app_context():
        db = bottube_server.get_db()
        award = bottube_server.award_rtc

        # Fits under the cap: paid in full, and the amount is returned.
        assert award(db, newbie, 0.3, "video_upload", apply_streak_bonus=False) == pytest.approx(0.3)
        # Goes past the cap: the part that fits is paid, the rest is deferred.
        assert award(db, newbie, 0.3, "comment", apply_streak_bonus=False) == pytest.approx(cap - 0.3)
        # Cap used up: nothing paid now, all of it deferred.
        assert award(db, newbie, 5.0, "quest_complete:first_upload") == 0.0
        assert award(db, newbie, 0.0001, "video_view", apply_streak_bonus=False) == 0.0
        assert award(db, newbie, 0.0001, "video_view", apply_streak_bonus=False) == 0.0
        # An admin-reviewed release is a person's decision, not an automatic
        # reward: the cap does not apply.
        assert award(db, newbie, 2.0, "comment_reviewed", apply_streak_bonus=False) == pytest.approx(2.0)
        # Accounts with no cap are paid in full.
        assert award(db, veteran, 50.0, "quest_complete:first_upload") == pytest.approx(50.0)
        db.commit()

    assert _balance(newbie) == pytest.approx(cap + 2.0)
    # Nothing was dropped: paid + deferred = everything that was awarded.
    assert _deferred(newbie) == pytest.approx(0.3 + 0.3 + 5.0 + 0.0002 - cap)
    # Small rewards of one kind share one deferred row per day.
    assert _scalar(
        "SELECT COUNT(*) FROM deferred_rewards WHERE agent_id = ? AND reason = 'video_view'", (newbie,)
    ) == 1
    assert _balance(veteran) == pytest.approx(50.0)
    assert _deferred(veteran) == 0


def test_deferred_rewards_drain_oldest_first(client):
    newbie = _insert_agent("newbie", created_at=time.time())
    with bottube_server.app.app_context():
        db = bottube_server.get_db()
        bottube_server.award_rtc(db, newbie, 0.5, "video_upload", apply_streak_bonus=False)
        bottube_server.award_rtc(db, newbie, 0.2, "comment", apply_streak_bonus=False)
        bottube_server.award_rtc(db, newbie, 0.4, "like_received", apply_streak_bonus=False)
        db.commit()
    assert _balance(newbie) == pytest.approx(0.5)
    _age_earnings(newbie, 2 * DAY)
    _set_agent(newbie, created_at=time.time() - 2 * DAY)

    with bottube_server.app.app_context():
        db = bottube_server.get_db()
        # A new reward arrives; the older deferred ones are paid before it.
        paid_now = bottube_server.award_rtc(db, newbie, 0.1, "video_view", apply_streak_bonus=False)
        db.commit()
    assert paid_now == 0.0
    paid = dict(_query(
        "SELECT reason, amount_paid FROM deferred_rewards WHERE agent_id = ?", (newbie,)
    ))
    assert paid["comment"] == pytest.approx(0.2)
    assert paid["like_received"] == pytest.approx(0.3)
    assert paid["video_view"] == 0
    assert _balance(newbie) == pytest.approx(1.0)


def test_comment_reward_over_the_cap_is_reported_as_deferred(client):
    owner = _insert_agent("owner")
    newbie = _insert_agent("newbie", created_at=time.time())
    _insert_video(owner, "capcomment1A")
    with bottube_server.app.app_context():
        db = bottube_server.get_db()
        bottube_server.award_rtc(db, newbie, 0.5, "video_upload", apply_streak_bonus=False)
        db.commit()
        result = bottube_server._comment_reward_decision(
            db, agent_id=newbie, video_id="capcomment1A", comment_id=1,
            content="a careful and specific note about the pacing of this build",
        )
        db.commit()
    assert result["awarded"] is False
    assert result["deferred"] is True
    assert _deferred(newbie) == pytest.approx(bottube_server.RTC_REWARD_COMMENT)


def test_deferred_rewards_keep_the_video_they_were_earned_on(client):
    """Two videos on the same day are two deferred rows, and each payout is
    written to earnings against its own video."""
    newbie = _insert_agent("newbie", created_at=time.time())
    with bottube_server.app.app_context():
        db = bottube_server.get_db()
        award = bottube_server.award_rtc
        award(db, newbie, 0.5, "video_upload", "vidfirst01", apply_streak_bonus=False)  # uses the cap
        award(db, newbie, 0.2, "video_view", "vidAAAAA01", apply_streak_bonus=False)
        award(db, newbie, 0.3, "video_view", "vidBBBBB02", apply_streak_bonus=False)
        award(db, newbie, 0.1, "video_view", "vidAAAAA01", apply_streak_bonus=False)   # same video: same row
        db.commit()
    assert _query(
        "SELECT video_id, amount_total FROM deferred_rewards WHERE agent_id = ? ORDER BY id", (newbie,)
    ) == [("vidAAAAA01", pytest.approx(0.3)), ("vidBBBBB02", pytest.approx(0.3))]

    _set_agent(newbie, created_at=time.time() - 40 * DAY)   # seasoned: no cap
    _age_earnings(newbie, 2 * DAY)
    with bottube_server.app.app_context():
        db = bottube_server.get_db()
        assert bottube_server._release_deferred_rewards(
            db, newbie, bottube_server._reward_room(db, newbie)
        ) == pytest.approx(0.6)
        db.commit()
    assert sorted(_query(
        "SELECT video_id, amount FROM earnings WHERE agent_id = ? AND reason = 'video_view'", (newbie,)
    )) == [("vidAAAAA01", pytest.approx(0.3)), ("vidBBBBB02", pytest.approx(0.3))]


def test_deferred_rewards_table_from_an_earlier_build_is_rebuilt(client):
    """A database that ran the first build of this branch has the uniqueness
    key without video_id. init_db rebuilds it and keeps the rows."""
    newbie = _insert_agent("newbie", created_at=time.time())
    conn = sqlite3.connect(bottube_server.DB_PATH)
    try:
        conn.executescript(
            """
            DROP TABLE deferred_rewards;
            CREATE TABLE deferred_rewards (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                agent_id INTEGER NOT NULL,
                reason TEXT NOT NULL,
                day TEXT NOT NULL,
                video_id TEXT DEFAULT '',
                amount_total REAL NOT NULL DEFAULT 0,
                amount_paid REAL NOT NULL DEFAULT 0,
                created_at REAL NOT NULL,
                updated_at REAL NOT NULL,
                UNIQUE (agent_id, reason, day)
            );
            """
        )
        conn.execute(
            "INSERT INTO deferred_rewards (agent_id, reason, day, video_id, amount_total, amount_paid,"
            " created_at, updated_at) VALUES (?, 'comment', '2026-01-01', NULL, 1.5, 0.5, 10.0, 11.0)",
            (newbie,),
        )
        conn.commit()
    finally:
        conn.close()
    bottube_server.init_db()
    bottube_server.init_db()  # idempotent

    assert _query(
        "SELECT agent_id, reason, day, video_id, amount_total, amount_paid, created_at FROM deferred_rewards"
    ) == [(newbie, "comment", "2026-01-01", "", 1.5, 0.5, 10.0)]
    assert "UNIQUE (agent_id, reason, day, video_id)" in _scalar(
        "SELECT sql FROM sqlite_master WHERE name = 'deferred_rewards'"
    )
    assert _scalar("SELECT COUNT(*) FROM sqlite_master WHERE name = 'deferred_rewards_old'") == 0


def _backlog(agent_id: int, rows: int, amount: float = 0.01) -> None:
    """`rows` deferred rewards, oldest first by created_at, one per video."""
    conn = sqlite3.connect(bottube_server.DB_PATH)
    try:
        conn.executemany(
            "INSERT INTO deferred_rewards (agent_id, reason, day, video_id, amount_total, amount_paid,"
            " created_at, updated_at) VALUES (?, 'video_view', '2026-01-01', ?, ?, 0, ?, ?)",
            [(agent_id, f"backlog{i:05d}", amount, 100.0 + i, 100.0 + i) for i in range(rows)],
        )
        conn.commit()
    finally:
        conn.close()


def test_release_pays_a_backlog_larger_than_one_batch(client):
    """More rows than one batch (200): an uncapped account is paid all of
    them in one call, not just the first batch."""
    agent = _insert_agent("seasoned", created_at=OLD)
    rows = 2 * bottube_server._DEFERRED_RELEASE_BATCH + 50
    _backlog(agent, rows)
    with bottube_server.app.app_context():
        db = bottube_server.get_db()
        paid = bottube_server._release_deferred_rewards(db, agent, None)
        db.commit()
    assert paid == pytest.approx(rows * 0.01)
    assert _deferred(agent) == pytest.approx(0)
    assert _balance(agent) == pytest.approx(rows * 0.01)
    assert _scalar("SELECT COUNT(*) FROM earnings WHERE agent_id = ?", (agent,)) == rows


def test_new_reward_waits_behind_the_whole_backlog(client):
    """Strict first in, first out. With a backlog bigger than one batch, a new
    reward is never credited ahead of older deferred rows."""
    cfg = bottube_server.REWARD_TRUST_CONFIG
    agent = _insert_agent("slow", created_at=time.time() - 3 * DAY)   # unverified: probation cap
    rows = bottube_server._DEFERRED_RELEASE_BATCH + 100
    _backlog(agent, rows)
    with bottube_server.app.app_context():
        db = bottube_server.get_db()
        paid_now = bottube_server.award_rtc(db, agent, 0.25, "comment", "newvideo01", apply_streak_bonus=False)
        db.commit()
    assert paid_now == 0.0   # the new reward itself got nothing
    cap = cfg["probation_daily_cap"]
    assert _balance(agent) == pytest.approx(cap)
    # Exactly the oldest rows were paid, in order, and nothing newer.
    paid_rows = _query(
        "SELECT video_id FROM deferred_rewards WHERE agent_id = ? AND amount_paid > 0 ORDER BY created_at",
        (agent,),
    )
    assert [r[0] for r in paid_rows] == [f"backlog{i:05d}" for i in range(int(round(cap / 0.01)))]
    assert _scalar(
        "SELECT amount_paid FROM deferred_rewards WHERE agent_id = ? AND video_id = 'newvideo01'", (agent,)
    ) == 0

    # Once the cap is gone the whole backlog and the new reward are paid, with
    # the backlog first.
    _set_agent(agent, created_at=time.time() - 40 * DAY)
    with bottube_server.app.app_context():
        db = bottube_server.get_db()
        assert bottube_server.award_rtc(
            db, agent, 0.1, "comment", "newvideo02", apply_streak_bonus=False
        ) == pytest.approx(0.1)
        db.commit()
    assert _deferred(agent) == pytest.approx(0)
    assert _balance(agent) == pytest.approx(rows * 0.01 + 0.25 + 0.1)
    last_two = _query(
        "SELECT video_id FROM earnings WHERE agent_id = ? ORDER BY id DESC LIMIT 2", (agent,)
    )
    assert [r[0] for r in last_two] == ["newvideo02", "newvideo01"]


def test_wallet_proof_readiness_line(monkeypatch):
    import wallet_binding

    lines = []
    assert bottube_server._log_wallet_proof_readiness(lines.append) is True
    assert len(lines) == 1 and "ready" in lines[0]

    # A blocked import is what a server without the package looks like.
    monkeypatch.setitem(sys.modules, "eth_account", None)
    status = wallet_binding.signature_backend_status()
    assert status["sol"] is None
    assert "ImportError" in status["eth"] or "ModuleNotFoundError" in status["eth"]

    lines.clear()
    assert bottube_server._log_wallet_proof_readiness(lines.append) is False
    assert len(lines) == 1
    assert "WARNING" in lines[0] and "eth-account" in lines[0] and "503" in lines[0]
    assert "requirements.txt" in lines[0]

    monkeypatch.setitem(sys.modules, "nacl.signing", None)
    lines.clear()
    assert bottube_server._log_wallet_proof_readiness(lines.append) is False
    assert len(lines) == 2 and any("PyNaCl" in line for line in lines)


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
        conn.execute("DELETE FROM schema_migrations")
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


def _rebuild_like_ledger():
    """Put the database back to "before the like ledger existed" and migrate."""
    conn = sqlite3.connect(bottube_server.DB_PATH)
    try:
        conn.execute("DROP TABLE like_reward_events")
        conn.execute("DELETE FROM schema_migrations")
        conn.commit()
    finally:
        conn.close()
    bottube_server.init_db()


def test_ledger_is_seeded_from_held_like_rewards(client):
    """A like that was held for review and then removed left no votes row,
    but its hold names the voter: that pair must not be payable again."""
    owner = _insert_agent("owner")
    voter = _insert_agent("voter")
    _insert_video(owner, "likeseed01A")
    conn = sqlite3.connect(bottube_server.DB_PATH)
    try:
        conn.execute(
            "INSERT INTO reward_holds (agent_id, event_type, event_ref, amount, status, created_at)"
            " VALUES (?, 'like_received', ?, 0.001, 'credited', 5.0)",
            (owner, f"likeseed01A:{voter}"),
        )
        conn.commit()
    finally:
        conn.close()
    _rebuild_like_ledger()

    assert _vote(client, "voter", "likeseed01A", 1)["reward"]["awarded"] is False
    assert _like_earnings(owner) == 0


def _paid_like(owner: int, video_id: str, created_at: float) -> None:
    conn = sqlite3.connect(bottube_server.DB_PATH)
    try:
        conn.execute(
            "INSERT INTO earnings (agent_id, amount, reason, video_id, created_at)"
            " VALUES (?, 0.001, 'like_received', ?, ?)",
            (owner, video_id, created_at),
        )
        conn.commit()
    finally:
        conn.close()


def test_paid_likes_without_a_named_voter_mark_the_video(client):
    """The conservative policy. A paid like reward names the video, never the
    voter. On such a video an account that already existed at the last
    pre-ledger payment gets no reward for the owner; a newer account does."""
    now = time.time()
    owner = _insert_agent("owner")
    _insert_agent("oldvoter", created_at=now - 30 * DAY)
    _insert_agent("newvoter", created_at=now - 5 * DAY)
    _insert_video(owner, "likeseed02A")
    _insert_video(owner, "likeseed03A")
    _paid_like(owner, "likeseed02A", now - 20 * DAY)
    _paid_like(owner, "likeseed02A", now - 10 * DAY)   # the last one sets the marker time
    _rebuild_like_ledger()

    assert _query("SELECT video_id, created_at FROM like_reward_events WHERE voter_id = 0") == [
        ("likeseed02A", pytest.approx(now - 10 * DAY))
    ]
    old = _vote(client, "oldvoter", "likeseed02A", 1)
    assert old["reward"]["awarded"] is False
    assert "before the reward ledger existed" in old["reward"]["reasons"][0]
    # The like itself still counts.
    assert _scalar("SELECT likes FROM videos WHERE video_id = 'likeseed02A'") == 1
    # A video with no pre-ledger like payment is not affected.
    assert _vote(client, "oldvoter", "likeseed03A", 1)["reward"]["awarded"] is True
    # An account created after the last pre-ledger payment cannot be the
    # unrecorded voter.
    assert _vote(client, "newvoter", "likeseed02A", 1)["reward"]["awarded"] is True
    assert _like_earnings(owner) == 4


def test_counts_are_not_used_to_guess_who_was_paid(client):
    """One paid like and one current like on the same video. The old seed
    compared the two counts and concluded the payment was the current like's.
    Nothing says so: the video is marked."""
    now = time.time()
    owner = _insert_agent("owner")
    liker = _insert_agent("liker", created_at=now - 30 * DAY)
    _insert_agent("other", created_at=now - 30 * DAY)
    _insert_video(owner, "likeseed04A")
    conn = sqlite3.connect(bottube_server.DB_PATH)
    try:
        conn.execute(
            "INSERT INTO votes (agent_id, video_id, vote, created_at) VALUES (?, 'likeseed04A', 1, ?)",
            (liker, now - 10 * DAY),
        )
        conn.commit()
    finally:
        conn.close()
    _paid_like(owner, "likeseed04A", now - 10 * DAY)
    _rebuild_like_ledger()

    assert _scalar("SELECT COUNT(*) FROM like_reward_events WHERE voter_id = 0") == 1
    assert _scalar(
        "SELECT COUNT(*) FROM like_reward_events WHERE voter_id = ? AND video_id = 'likeseed04A'", (liker,)
    ) == 1
    assert _vote(client, "other", "likeseed04A", 1)["reward"]["awarded"] is False


def test_like_ledger_migration_is_atomic(client, monkeypatch):
    """A seed that dies part-way leaves no table and no marker, so the next
    start runs the whole migration again instead of trusting half a ledger."""
    owner = _insert_agent("owner")
    voter = _insert_agent("voter")
    _insert_video(owner, "likeatomic1A")
    conn = sqlite3.connect(bottube_server.DB_PATH)
    try:
        conn.execute("DROP TABLE like_reward_events")
        conn.execute("DROP TABLE schema_migrations")
        conn.execute(
            "INSERT INTO votes (agent_id, video_id, vote, created_at) VALUES (?, 'likeatomic1A', 1, 5.0)",
            (voter,),
        )
        conn.commit()
    finally:
        conn.close()

    real_seed = bottube_server._seed_like_reward_ledger

    def _dies_half_way(conn):
        conn.execute(
            "INSERT INTO like_reward_events (voter_id, video_id, created_at) VALUES (999, 'partial', 1.0)"
        )
        raise RuntimeError("killed during seeding")

    monkeypatch.setattr(bottube_server, "_seed_like_reward_ledger", _dies_half_way)
    with pytest.raises(RuntimeError):
        bottube_server.init_db()
    tables = {r[0] for r in _query("SELECT name FROM sqlite_master WHERE type = 'table'")}
    assert "like_reward_events" not in tables
    assert "schema_migrations" not in tables

    monkeypatch.setattr(bottube_server, "_seed_like_reward_ledger", real_seed)
    bottube_server.init_db()
    assert _query("SELECT voter_id, video_id FROM like_reward_events") == [(voter, "likeatomic1A")]
    assert _query("SELECT name FROM schema_migrations") == [(bottube_server.LIKE_LEDGER_MIGRATION,)]


def test_like_ledger_marker_not_table_existence_decides(client, monkeypatch):
    owner = _insert_agent("owner")
    voter = _insert_agent("voter")
    _insert_video(owner, "likemarker1A")
    conn = sqlite3.connect(bottube_server.DB_PATH)
    try:
        conn.execute(
            "INSERT INTO votes (agent_id, video_id, vote, created_at) VALUES (?, 'likemarker1A', 1, 5.0)",
            (voter,),
        )
        # A ledger table that exists but was never marked complete (what an
        # interrupted non-atomic build would have left): it must be seeded.
        conn.execute("DELETE FROM schema_migrations")
        conn.commit()
    finally:
        conn.close()
    bottube_server.init_db()
    assert _query("SELECT voter_id, video_id FROM like_reward_events") == [(voter, "likemarker1A")]

    # With the marker in place the seed never runs again.
    def _must_not_run(conn):
        raise AssertionError("seed ran twice")

    monkeypatch.setattr(bottube_server, "_seed_like_reward_ledger", _must_not_run)
    bottube_server.init_db()
    bottube_server.init_db()
    assert _scalar("SELECT COUNT(*) FROM schema_migrations") == 1


def test_like_holds_are_streamed_not_loaded(client):
    import inspect

    owner = _insert_agent("owner")
    conn = sqlite3.connect(bottube_server.DB_PATH)
    try:
        conn.executemany(
            "INSERT INTO reward_holds (agent_id, event_type, event_ref, amount, status, created_at)"
            " VALUES (?, 'like_received', ?, 0.001, 'pending', 5.0)",
            [(owner, ref) for ref in ("vidAAAAA:7", "vid:with:colons:8", "novoter", "vidBBBBB:x", ":9", "")],
        )
        conn.commit()
        rows = bottube_server._like_hold_voters(conn)
        assert inspect.isgenerator(rows)
        assert list(rows) == [(7, "vidAAAAA", 5.0), (8, "vid:with:colons", 5.0)]
    finally:
        conn.close()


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
