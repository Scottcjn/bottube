# SPDX-License-Identifier: MIT
"""Deposit credit by stored address, and who the review queue credits (#2264).

  * The two wRTC bridges and the legacy wrtc_bridge module gate auto-credit
    like USDC: the sender address must have been verified by signature before
    the transfer; anything else is recorded uncredited for review.
  * The review queue shows who holds the sender address, and an approval is
    not allowed to credit a claimant who never proved the address unless the
    reviewer names the account.
  * A squatter cannot lock the real sender out silently.
  * The deposit admin routes take the admin key from the header only.
"""
import os
import sqlite3
import sys
import time
from pathlib import Path

import pytest
from flask import Flask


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

import base_wrtc_bridge_blueprint as base_bridge  # noqa: E402
import ergo_bridge_blueprint  # noqa: E402
import usdc_blueprint  # noqa: E402
import wallet_binding  # noqa: E402
import wrtc_bridge as legacy_bridge  # noqa: E402
import wrtc_bridge_blueprint as sol_bridge  # noqa: E402


ETH_SENDER = "0x" + "ab" * 20
SOL_SENDER = "So1SenderAddressxxxxxxxxxxxxxxxxxxxxxxxxxxx"
RESERVE = "0x" + "cd" * 20
BLOCK_TIME = 1_800_000_000
BEFORE = BLOCK_TIME - 3600          # verified an hour before the transfer
AFTER = BLOCK_TIME + 3600


@pytest.fixture()
def client(monkeypatch, tmp_path):
    db_path = tmp_path / "bottube_deposit_review_test.db"
    monkeypatch.setattr(bottube_server, "DB_PATH", db_path, raising=False)
    bottube_server._rate_buckets.clear()
    bottube_server._rate_last_prune = 0.0
    bottube_server.init_db()
    conn = sqlite3.connect(db_path)
    usdc_blueprint.init_usdc_tables(conn)
    ergo_bridge_blueprint.init_ergo_tables(conn)
    conn.row_factory = sqlite3.Row
    base_bridge.init_base_wrtc_tables(conn)
    sol_bridge.init_wrtc_tables(conn)
    conn.close()
    # Both bridges are switched off in production (every route answers 410).
    # The gate is tested with them on, so it is right the day they come back.
    for bridge in (base_bridge, sol_bridge):
        monkeypatch.setattr(bridge, "WRTC_BRIDGE_ENABLED", True)
        monkeypatch.setattr(bridge, "get_db", bottube_server.get_db)
    monkeypatch.setattr(base_bridge, "BASE_RESERVE_WALLET", RESERVE)
    monkeypatch.setattr(usdc_blueprint, "get_db", bottube_server.get_db)
    bottube_server.app.config["TESTING"] = True
    yield bottube_server.app.test_client()


def _execute(sql: str, params=()):
    conn = sqlite3.connect(bottube_server.DB_PATH)
    try:
        cur = conn.execute(sql, params)
        conn.commit()
        return cur.lastrowid
    finally:
        conn.close()


def _query(sql: str, params=()):
    conn = sqlite3.connect(bottube_server.DB_PATH)
    try:
        return conn.execute(sql, params).fetchall()
    finally:
        conn.close()


def _scalar(sql: str, params=()):
    return _query(sql, params)[0][0]


def _agent(name: str, **columns) -> int:
    agent_id = _execute(
        "INSERT INTO agents (agent_name, display_name, api_key, bio, avatar_url, created_at, last_active)"
        " VALUES (?, ?, ?, '', '', 1.0, 1.0)",
        (name, name.title(), f"bottube_sk_{name}"),
    )
    for column, value in columns.items():
        _execute(f"UPDATE agents SET {column} = ? WHERE id = ?", (value, agent_id))
    return agent_id


def _key(name: str) -> dict:
    return {"X-API-Key": f"bottube_sk_{name}"}


def _admin() -> dict:
    return {"X-Admin-Key": bottube_server.ADMIN_KEY}


def _rtc(agent_id: int) -> float:
    return _scalar("SELECT rtc_balance FROM agents WHERE id = ?", (agent_id,))


def _listing(client, status="pending_review"):
    resp = client.get(f"/api/admin/deposits?status={status}", headers=_admin())
    assert resp.status_code == 200, resp.get_json()
    return {(d["chain"], d["id"]): d for d in resp.get_json()["deposits"]}


def _resolve(client, chain: str, deposit_id: int, **body):
    return client.post(f"/api/admin/deposits/{chain}/{deposit_id}/resolve", headers=_admin(), json=body)


# ---------------------------------------------------------------------------
# Base wRTC bridge
# ---------------------------------------------------------------------------

BASE_TX = "0x" + "1" * 64


def _base_transfer(monkeypatch, block_timestamp=BLOCK_TIME, amount=10.0):
    monkeypatch.setattr(
        base_bridge,
        "verify_base_wrtc_transfer",
        lambda tx_hash: ({
            "tx_hash": tx_hash,
            "from_address": ETH_SENDER,
            "to_address": RESERVE,
            "amount_wrtc": amount,
            "block_number": 77,
            "block_timestamp": block_timestamp,
            "chain": "base",
        }, None),
    )


def _base_deposit(client, name: str, tx_hash: str = BASE_TX):
    return client.post("/api/base-bridge/deposit", headers=_key(name), json={"tx_hash": tx_hash})


def test_base_bridge_does_not_credit_an_unsigned_address(client, monkeypatch):
    """The finding: an address the account only typed in was credited."""
    squatter = _agent("squatter", eth_address=ETH_SENDER)
    _base_transfer(monkeypatch)

    resp = _base_deposit(client, "squatter")
    assert resp.status_code == 202, resp.get_json()
    body = resp.get_json()
    assert body["status"] == "pending_review" and body["credited"] is False
    assert body["reason"] == "wallet ownership not verified"
    assert _rtc(squatter) == 0
    assert _query("SELECT status, agent_id, amount_wrtc FROM base_wrtc_deposits") == [
        ("pending_review", squatter, 10.0)
    ]


def test_base_bridge_credits_an_address_verified_before_the_transfer(client, monkeypatch):
    owner = _agent("owner", eth_address=ETH_SENDER, eth_address_verified_at=BEFORE)
    _base_transfer(monkeypatch)

    resp = _base_deposit(client, "owner")
    assert resp.status_code == 200, resp.get_json()
    assert resp.get_json()["credited_rtc"] == 10.0
    assert _rtc(owner) == 10.0
    assert _scalar("SELECT status FROM base_wrtc_deposits") == "credited"
    # Idempotent for the same account: no second credit.
    assert _base_deposit(client, "owner").get_json().get("idempotent") is True
    assert _rtc(owner) == 10.0


@pytest.mark.parametrize(
    "verified_at,block_timestamp,reason",
    [
        (AFTER, BLOCK_TIME, "wallet was verified after the transfer"),
        (BLOCK_TIME - 5, BLOCK_TIME, "wallet verification was too recent for automatic credit"),
        (BEFORE, None, "transfer block time unavailable"),
    ],
)
def test_base_bridge_holds_what_it_cannot_prove(client, monkeypatch, verified_at, block_timestamp, reason):
    owner = _agent("owner", eth_address=ETH_SENDER, eth_address_verified_at=verified_at)
    _base_transfer(monkeypatch, block_timestamp=block_timestamp)

    resp = _base_deposit(client, "owner")
    assert resp.status_code == 202, resp.get_json()
    assert resp.get_json()["reason"] == reason
    assert _rtc(owner) == 0
    assert _scalar("SELECT status FROM base_wrtc_deposits") == "pending_review"


def test_base_block_timestamp_is_read_from_the_block(monkeypatch):
    class _Resp:
        ok = True

        def __init__(self, payload):
            self._payload = payload

        def json(self):
            return self._payload

    calls = []

    def _post(url, json=None, timeout=None):
        calls.append(json)
        return _Resp({"result": {"timestamp": hex(BLOCK_TIME)}})

    monkeypatch.setattr(base_bridge.http_requests, "post", _post)
    assert base_bridge.get_block_timestamp("0x4d") == BLOCK_TIME
    assert calls[0]["method"] == "eth_getBlockByNumber" and calls[0]["params"] == ["0x4d", False]

    monkeypatch.setattr(base_bridge.http_requests, "post", lambda *a, **k: _Resp({"result": None}))
    assert base_bridge.get_block_timestamp("0x4d") is None

    def _boom(*a, **k):
        raise RuntimeError("rpc down")

    monkeypatch.setattr(base_bridge.http_requests, "post", _boom)
    assert base_bridge.get_block_timestamp("0x4d") is None


# ---------------------------------------------------------------------------
# Solana wRTC bridge
# ---------------------------------------------------------------------------

SOL_TX = "5" * 64


def _sol_transfer(monkeypatch, block_time=BLOCK_TIME, amount=7.5):
    monkeypatch.setattr(
        sol_bridge,
        "verify_wrtc_transfer",
        lambda tx_signature: ({
            "tx_signature": tx_signature,
            "sender_address": SOL_SENDER,
            "reserve_address": "ReserveAta",
            "mint": sol_bridge.WRTC_MINT,
            "amount_raw": "7500000",
            "amount_wrtc": amount,
            "slot": 123,
            "block_time": block_time,
        }, None),
    )


def _sol_deposit(client, name: str, tx: str = SOL_TX):
    return client.post("/api/wrtc-bridge/deposit", headers=_key(name), json={"tx_signature": tx})


def test_solana_bridge_does_not_credit_an_unsigned_address(client, monkeypatch):
    squatter = _agent("squatter", sol_address=SOL_SENDER)
    _sol_transfer(monkeypatch)

    resp = _sol_deposit(client, "squatter")
    assert resp.status_code == 202, resp.get_json()
    assert resp.get_json()["credited"] is False
    assert _rtc(squatter) == 0
    assert _query("SELECT verified, status, agent_id FROM wrtc_deposits") == [(0, "pending_review", squatter)]


def test_solana_bridge_credits_an_address_verified_before_the_transfer(client, monkeypatch):
    owner = _agent("owner", sol_address=SOL_SENDER, sol_address_verified_at=BEFORE)
    _sol_transfer(monkeypatch)

    resp = _sol_deposit(client, "owner")
    assert resp.status_code == 200, resp.get_json()
    assert _rtc(owner) == 7.5
    assert _query("SELECT verified, status FROM wrtc_deposits") == [(1, "credited")]


@pytest.mark.parametrize("verified_at,block_time", [(AFTER, BLOCK_TIME), (BEFORE, None)])
def test_solana_bridge_holds_what_it_cannot_prove(client, monkeypatch, verified_at, block_time):
    owner = _agent("owner", sol_address=SOL_SENDER, sol_address_verified_at=verified_at)
    _sol_transfer(monkeypatch, block_time=block_time)
    assert _sol_deposit(client, "owner").status_code == 202
    assert _rtc(owner) == 0


def test_solana_table_from_an_earlier_build_gets_the_status_column(tmp_path):
    conn = sqlite3.connect(tmp_path / "old.db")
    conn.row_factory = sqlite3.Row
    conn.execute(
        """
        CREATE TABLE wrtc_deposits (
            id INTEGER PRIMARY KEY AUTOINCREMENT, tx_signature TEXT UNIQUE NOT NULL,
            agent_id INTEGER NOT NULL, agent_name TEXT NOT NULL, sender_address TEXT NOT NULL,
            reserve_address TEXT NOT NULL, mint TEXT NOT NULL, amount_raw TEXT NOT NULL,
            amount_wrtc REAL NOT NULL, slot INTEGER, block_time INTEGER,
            verified INTEGER DEFAULT 1, created_at REAL NOT NULL
        )
        """
    )
    conn.execute(
        "INSERT INTO wrtc_deposits (tx_signature, agent_id, agent_name, sender_address, reserve_address,"
        " mint, amount_raw, amount_wrtc, created_at) VALUES ('old', 1, 'a', 's', 'r', 'm', '1', 1.0, 1.0)"
    )
    sol_bridge.init_wrtc_tables(conn)
    sol_bridge.init_wrtc_tables(conn)   # twice: the migration is idempotent
    assert conn.execute("SELECT status FROM wrtc_deposits").fetchone()[0] == "credited"
    conn.close()


# ---------------------------------------------------------------------------
# Legacy wrtc_bridge module (not registered by the server; gated all the same)
# ---------------------------------------------------------------------------


@pytest.fixture()
def legacy_client(tmp_path, monkeypatch):
    db_path = tmp_path / "legacy.db"
    conn = sqlite3.connect(db_path)
    conn.executescript(
        """
        CREATE TABLE agents (
            id INTEGER PRIMARY KEY AUTOINCREMENT, agent_name TEXT, api_key TEXT,
            sol_address TEXT DEFAULT '', sol_address_verified_at REAL DEFAULT 0,
            rtc_balance REAL DEFAULT 0, is_banned INTEGER DEFAULT 0
        );
        CREATE TABLE earnings (
            id INTEGER PRIMARY KEY, agent_id INTEGER, amount REAL, reason TEXT,
            video_id TEXT DEFAULT '', created_at REAL
        );
        """
    )
    conn.commit()
    conn.close()
    legacy_bridge.init_wrtc_tables(str(db_path))

    def _get_db():
        from flask import g
        if "db" not in g:
            g.db = sqlite3.connect(db_path)
            g.db.row_factory = sqlite3.Row
        return g.db

    monkeypatch.setattr(legacy_bridge, "_get_db", _get_db)
    monkeypatch.setattr(
        legacy_bridge,
        "verify_solana_deposit",
        lambda tx: ({
            "tx_signature": tx, "from_address": SOL_SENDER, "from_ata": "a", "to_ata": "b",
            "amount_wrtc": 50.0, "slot": 9, "block_time": BLOCK_TIME,
        }, None),
    )
    app = Flask(__name__)
    app.config["TESTING"] = True
    app.register_blueprint(legacy_bridge.wrtc_bridge_bp)

    def _run(sql, params=()):
        c = sqlite3.connect(db_path)
        try:
            rows = c.execute(sql, params).fetchall()
            c.commit()
            return rows
        finally:
            c.close()

    return app.test_client(), _run


@pytest.mark.parametrize(
    "verified_at,expect_status,expect_balance",
    [(0, 202, 0.0), (AFTER, 202, 0.0), (BEFORE, 200, 50.0)],
)
def test_legacy_bridge_is_gated_too(legacy_client, verified_at, expect_status, expect_balance):
    client, run = legacy_client
    run(
        "INSERT INTO agents (agent_name, api_key, sol_address, sol_address_verified_at)"
        " VALUES ('u', 'k_u', ?, ?)",
        (SOL_SENDER, verified_at),
    )
    resp = client.post("/api/bridge/deposit", headers={"X-API-Key": "k_u"}, json={"tx_signature": "s" * 88})
    assert resp.status_code == expect_status, resp.get_json()
    assert run("SELECT rtc_balance FROM agents")[0][0] == expect_balance
    assert run("SELECT status FROM wrtc_deposits")[0][0] == (
        "credited" if expect_status == 200 else "pending_review"
    )


def test_no_other_route_credits_by_a_stored_address():
    """Every place the tree matches an on-chain sender against an address
    stored on the account. If a new one appears, it needs the same gate."""
    import re

    pattern = re.compile(r"""agent\w*\[["'](eth|sol|erg)_address["']\]|SELECT[^"']*\b(eth|sol|erg)_address\b""")
    gated = {
        "usdc_blueprint.py", "ergo_bridge_blueprint.py", "base_wrtc_bridge_blueprint.py",
        "wrtc_bridge_blueprint.py", "wrtc_bridge.py",
    }
    # Files that read the address without crediting anything by it.
    readers = {"bottube_server.py", "wallet_binding.py"}
    hits = set()
    for path in ROOT.glob("*.py"):
        if pattern.search(path.read_text(encoding="utf-8", errors="replace")):
            hits.add(path.name)
    assert hits - readers <= gated, sorted(hits - readers - gated)
    for name in gated:
        assert "deposit_autocredit_decision(" in (ROOT / name).read_text(encoding="utf-8"), name


# ---------------------------------------------------------------------------
# Review queue: all four tables, and who gets the credit
# ---------------------------------------------------------------------------


def _pending_base(agent_id: int, name: str, tx_char: str = "2", sender: str = ETH_SENDER) -> int:
    return _execute(
        "INSERT INTO base_wrtc_deposits (tx_hash, from_address, amount_wrtc, agent_id, agent_name,"
        " block_number, status, created_at) VALUES (?, ?, 10.0, ?, ?, 7, 'pending_review', ?)",
        ("0x" + tx_char * 64, sender, agent_id, name, time.time()),
    )


def _pending_sol(agent_id: int, name: str, tx_char: str = "3") -> int:
    return _execute(
        "INSERT INTO wrtc_deposits (tx_signature, agent_id, agent_name, sender_address, reserve_address,"
        " mint, amount_raw, amount_wrtc, slot, block_time, verified, status, created_at)"
        " VALUES (?, ?, ?, ?, 'r', 'm', '1', 7.5, 1, ?, 0, 'pending_review', ?)",
        (tx_char * 64, agent_id, name, SOL_SENDER, BLOCK_TIME, time.time()),
    )


def _pending_usdc(name: str, tx_char: str = "a", sender: str = ETH_SENDER) -> int:
    return _execute(
        "INSERT INTO usdc_deposits (tx_hash, from_address, to_address, amount_raw, amount_usdc,"
        " agent_name, purpose, chain, block_number, verified, created_at)"
        " VALUES (?, ?, '0xtreasury', '0', 25.0, ?, 'pending_review', 'base', 7, 0, ?)",
        ("0x" + tx_char * 64, sender, name, time.time()),
    )


def test_both_wrtc_tables_are_listed_and_resolved(client):
    alice = _agent("alice", eth_address=ETH_SENDER, sol_address=SOL_SENDER)
    base_id = _pending_base(alice, "alice")
    sol_id = _pending_sol(alice, "alice")
    # Credited rows are not in the queue.
    _execute(
        "INSERT INTO base_wrtc_deposits (tx_hash, from_address, amount_wrtc, agent_id, agent_name,"
        " block_number, status, created_at) VALUES ('0xdone', 'x', 1.0, ?, 'alice', 1, 'credited', 1.0)",
        (alice,),
    )

    listed = _listing(client)
    assert set(listed) == {("base_wrtc", base_id), ("wrtc", sol_id)}
    assert listed[("base_wrtc", base_id)]["credit_on_approve"] == {"rtc": 10.0}
    assert listed[("wrtc", sol_id)]["credit_on_approve"] == {"rtc": 7.5}

    ok = _resolve(client, "base_wrtc", base_id, action="approve", credit_to="alice", note="checked")
    assert ok.status_code == 200, ok.get_json()
    assert ok.get_json()["credited"] == {"rtc": 10.0}
    assert _rtc(alice) == 10.0
    assert _scalar("SELECT status FROM base_wrtc_deposits WHERE id = ?", (base_id,)) == "credited"
    assert _resolve(client, "base_wrtc", base_id, action="approve", credit_to="alice").status_code == 409
    assert _rtc(alice) == 10.0

    assert _resolve(client, "wrtc", sol_id, action="reject").status_code == 200
    assert _query("SELECT verified, status FROM wrtc_deposits WHERE id = ?", (sol_id,)) == [(0, "rejected")]
    assert _resolve(client, "wrtc", sol_id, action="approve", credit_to="alice").status_code == 409
    assert _rtc(alice) == 10.0

    assert _query("SELECT amount, reason FROM earnings WHERE agent_id = ?", (alice,)) == [
        (10.0, "base_wrtc_deposit:0x" + "2" * 14)
    ]
    assert _query("SELECT chain, action FROM deposit_review_log ORDER BY id") == [
        ("base_wrtc", "approve"), ("wrtc", "reject")
    ]
    assert set(_listing(client, "rejected")) == {("wrtc", sol_id)}


def test_approved_solana_deposit_is_marked_verified(client):
    alice = _agent("alice", sol_address=SOL_SENDER, sol_address_verified_at=AFTER)
    sol_id = _pending_sol(alice, "alice")
    # Alice proved the address (after the transfer, so it was held): the
    # reviewer may approve without naming anyone.
    assert _resolve(client, "wrtc", sol_id, action="approve").status_code == 200
    assert _query("SELECT verified, status FROM wrtc_deposits WHERE id = ?", (sol_id,)) == [(1, "credited")]
    assert _rtc(alice) == 7.5


def test_listing_shows_who_holds_the_sender_address(client):
    """The squatter: links the victim's sender address unsigned and claims the
    transfer. Then the real owner signs for the address and takes it over."""
    mallory = _agent("mallory", eth_address=ETH_SENDER.upper().replace("0X", "0x"))
    usdc_id = _pending_usdc("mallory")
    base_id = _pending_base(mallory, "mallory")

    entry = _listing(client)[("usdc", usdc_id)]
    assert entry["claimant"] == {
        "agent_name": "mallory",
        "current_address": ETH_SENDER.upper().replace("0X", "0x"),
        "address_is_sender": True,          # 0x addresses compare case-insensitively
        "verified_at": 0.0,
        "verified": False,
    }
    assert entry["other_holders"] == []
    assert entry["needs_credit_to"] is True
    assert entry["conflict"] is False

    # Alice signs for the address: she holds it verified, Mallory loses it.
    _agent("alice", eth_address=ETH_SENDER, eth_address_verified_at=AFTER)
    _execute("UPDATE agents SET eth_address = '' WHERE id = ?", (mallory,))

    for key in (("usdc", usdc_id), ("base_wrtc", base_id)):
        entry = _listing(client)[key]
        assert entry["claimant"]["current_address"] == ""
        assert entry["claimant"]["address_is_sender"] is False
        assert entry["other_holders"] == [{"agent_name": "alice", "verified_at": float(AFTER), "verified": True}]
        assert entry["conflict"] is True
        assert entry["needs_credit_to"] is True


def test_approve_without_credit_to_is_refused_unless_the_claimant_proved_the_sender(client):
    mallory = _agent("mallory", eth_address=ETH_SENDER)                      # unsigned
    alice = _agent("alice")
    usdc_id = _pending_usdc("mallory")
    base_id = _pending_base(mallory, "mallory", tx_char="4")

    for chain, deposit_id in (("usdc", usdc_id), ("base_wrtc", base_id)):
        refused = _resolve(client, chain, deposit_id, action="approve")
        assert refused.status_code == 409
        body = refused.get_json()
        assert "credit_to" in body["error"]
        assert body["claimant"]["agent_name"] == "mallory" and body["claimant"]["verified"] is False
    assert _rtc(mallory) == 0
    assert _query("SELECT balance_usdc FROM usdc_balances WHERE agent_name = 'mallory'") == []
    # Still pending: a refusal is not a decision.
    assert set(_listing(client)) == {("usdc", usdc_id), ("base_wrtc", base_id)}

    # Naming the account works, and it is that account that is credited.
    assert _resolve(client, "usdc", usdc_id, action="approve", credit_to="alice").status_code == 200
    assert _resolve(client, "base_wrtc", base_id, action="approve", credit_to="alice").status_code == 200
    assert _rtc(alice) == 10.0 and _rtc(mallory) == 0
    assert _scalar("SELECT balance_usdc FROM usdc_balances WHERE agent_name = 'alice'") == 25.0
    assert _query("SELECT agent_id, agent_name FROM base_wrtc_deposits WHERE id = ?", (base_id,)) == [
        (alice, "alice")
    ]


def test_approve_without_credit_to_needs_the_proved_address_to_be_the_sender(client):
    """Proving some other wallet is not proving this sender."""
    bob = _agent("bob", eth_address="0x" + "ee" * 20, eth_address_verified_at=BEFORE)
    base_id = _pending_base(bob, "bob")          # sender is ETH_SENDER, not Bob's wallet
    assert _resolve(client, "base_wrtc", base_id, action="approve").status_code == 409
    assert _rtc(bob) == 0

    _execute("UPDATE agents SET eth_address = ? WHERE id = ?", (ETH_SENDER, bob))
    assert _resolve(client, "base_wrtc", base_id, action="approve").status_code == 200
    assert _rtc(bob) == 10.0


def test_erg_approval_always_needs_credit_to(client):
    """No Ergo address can be proved, so there is never a proved claimant."""
    alice = _agent("alice", erg_address="9fSender")
    erg_id = _execute(
        "INSERT INTO ergo_deposits (tx_id, from_address, amount_erg, fee_erg, net_erg, rtc_credited,"
        " agent_id, confirmations, status, created_at, confirmed_at)"
        " VALUES (?, '9fSender', 1.0, 0.0, 1.0, 12.5, ?, 10, 'pending_review', ?, 0)",
        ("b" * 64, alice, time.time()),
    )
    assert _listing(client)[("erg", erg_id)]["needs_credit_to"] is True
    assert _resolve(client, "erg", erg_id, action="approve").status_code == 409
    assert _resolve(client, "erg", erg_id, action="approve", credit_to="alice").status_code == 200
    assert _rtc(alice) == 12.5


# ---------------------------------------------------------------------------
# The real sender is told, not locked out silently
# ---------------------------------------------------------------------------


def test_real_sender_reclaiming_a_squatted_transfer_is_told_it_is_in_review(client, monkeypatch):
    mallory = _agent("mallory", eth_address=ETH_SENDER)
    _base_transfer(monkeypatch)
    assert _base_deposit(client, "mallory").status_code == 202

    # Alice proves the address and takes it over, then claims her transfer.
    alice = _agent("alice", eth_address=ETH_SENDER, eth_address_verified_at=AFTER)
    _execute("UPDATE agents SET eth_address = '' WHERE id = ?", (mallory,))
    resp = _base_deposit(client, "alice")
    assert resp.status_code == 409
    body = resp.get_json()
    assert body["status"] == "pending_review" and body["credited"] is False
    assert body["your_wallet_matches_sender"] is True and body["your_wallet_verified"] is True
    assert _rtc(alice) == 0 and _rtc(mallory) == 0

    # The reviewer sees Alice as the verified holder and credits her.
    (key, entry), = _listing(client).items()
    assert entry["other_holders"][0]["agent_name"] == "alice" and entry["other_holders"][0]["verified"]
    assert _resolve(client, key[0], key[1], action="approve", credit_to="alice").status_code == 200
    assert _rtc(alice) == 10.0 and _rtc(mallory) == 0


def test_stranger_learns_nothing_from_a_claimed_transaction(client, monkeypatch):
    _agent("mallory", eth_address=ETH_SENDER)
    _base_transfer(monkeypatch)
    _base_deposit(client, "mallory")
    _agent("eve", eth_address="0x" + "99" * 20)
    resp = _base_deposit(client, "eve")
    assert resp.status_code == 409
    assert resp.get_json() == {"error": "Transaction already claimed by another account"}


def test_usdc_and_solana_reclaim_get_the_same_answer(client):
    mallory = _agent("mallory")
    _pending_usdc("mallory", tx_char="c")
    _pending_sol(mallory, "mallory", tx_char="6")
    _agent("alice", eth_address=ETH_SENDER, sol_address=SOL_SENDER)        # holds both, unsigned

    usdc = client.post("/api/usdc/deposit", headers=_key("alice"), json={"tx_hash": "0x" + "c" * 64})
    assert usdc.status_code == 409
    assert usdc.get_json()["status"] == "pending_review"
    assert usdc.get_json()["your_wallet_verified"] is False
    assert "Prove the wallet" in usdc.get_json()["message"]
    assert "deposit" not in usdc.get_json()          # the other account's row is not handed out

    sol = client.post("/api/wrtc-bridge/deposit", headers=_key("alice"), json={"tx_signature": "6" * 64})
    assert sol.status_code == 409
    assert sol.get_json()["status"] == "pending_review"
    assert sol.get_json()["error"] == "tx_signature already claimed by another account"


def test_ergo_reclaim_gets_the_same_answer(client, monkeypatch):
    monkeypatch.setattr(ergo_bridge_blueprint, "get_db", bottube_server.get_db)
    mallory = _agent("mallory")
    _execute(
        "INSERT INTO ergo_deposits (tx_id, from_address, amount_erg, fee_erg, net_erg, rtc_credited,"
        " agent_id, confirmations, status, created_at, confirmed_at)"
        " VALUES (?, '9fSender', 1.0, 0.0, 1.0, 12.5, ?, 10, 'pending_review', ?, 0)",
        ("d" * 64, mallory, time.time()),
    )
    _agent("alice", erg_address="9fSender")
    _agent("eve", erg_address="9fOther")

    mine = client.post("/api/ergo/deposit", headers=_key("alice"), json={"tx_id": "d" * 64})
    assert mine.status_code == 409
    assert mine.get_json()["status"] == "pending_review"
    assert mine.get_json()["your_wallet_matches_sender"] is True
    stranger = client.post("/api/ergo/deposit", headers=_key("eve"), json={"tx_id": "d" * 64})
    assert stranger.status_code == 409 and "status" not in stranger.get_json()


def test_claimed_by_another_account_only_explains_a_pending_claim():
    explain = wallet_binding.claimed_by_another_account
    bare = {"error": "Transaction already claimed by another account"}
    assert explain(pending_review=False, caller_address="A", caller_verified_at=5, sender="A") == bare
    assert explain(pending_review=True, caller_address="B", caller_verified_at=5, sender="A") == bare
    assert explain(pending_review=True, caller_address="", caller_verified_at=5, sender="") == bare
    assert explain(pending_review=True, caller_address="a", caller_verified_at=5, sender="A") == bare
    assert explain(
        pending_review=True, caller_address="a", caller_verified_at=5, sender="A", case_insensitive=True
    )["your_wallet_verified"] is True


# ---------------------------------------------------------------------------
# Admin key: header only on the deposit routes
# ---------------------------------------------------------------------------


def test_deposit_admin_routes_take_the_key_from_the_header_only(client):
    alice = _agent("alice")
    usdc_id = _pending_usdc("alice")
    key = bottube_server.ADMIN_KEY

    assert client.get(f"/api/admin/deposits?key={key}").status_code == 403
    resp = client.post(
        f"/api/admin/deposits/usdc/{usdc_id}/resolve?key={key}",
        json={"action": "approve", "credit_to": "alice"},
    )
    assert resp.status_code == 403
    assert _query("SELECT balance_usdc FROM usdc_balances WHERE agent_name = 'alice'") == []
    assert _rtc(alice) == 0

    assert client.get("/api/admin/deposits", headers=_admin()).status_code == 200
    # Other admin routes are unchanged (the query form is deprecated, not removed).
    assert client.get(f"/api/admin/moderation-holds?key={key}").status_code != 403
