# SPDX-License-Identifier: MIT
"""Security regression tests for USDC deposit sender-binding (anti-theft).

A USDC->treasury tx_hash is PUBLIC on-chain data, and the deposit endpoint
dedups only per-tx_hash. Without binding the on-chain sender to the
authenticated account's wallet, any authenticated agent could claim someone
else's (or any unclaimed) treasury USDC transfer as their own balance credit
-- the same theft the wRTC Solana/Base bridges already block by requiring
sender == account wallet. These tests pin that binding into /api/usdc/deposit.
"""

import sqlite3
from importlib import metadata

import pytest
import werkzeug
from flask import Flask, g


if not hasattr(werkzeug, "__version__"):
    werkzeug.__version__ = metadata.version("werkzeug")


ALICE_WALLET = "0x1111111111111111111111111111111111111111"
MALLORY_WALLET = "0x2222222222222222222222222222222222222222"

# #2264: a deposit is only auto-credited when the account proved it owns the
# sender wallet (signed challenge) before the transfer's block, with a margin
# for clock skew. The fake transfer below happened at TRANSFER_TIME.
TRANSFER_TIME = 1_800_000_000
BOUND_EARLY = TRANSFER_TIME - 3600
BOUND_LATE = TRANSFER_TIME + 60


@pytest.fixture()
def app(tmp_path, monkeypatch):
    import usdc_blueprint as usdc

    db_path = tmp_path / "usdc.db"
    conn = sqlite3.connect(str(db_path))
    # Mirror the production agents columns the USDC blueprint reads:
    # `name` (its auth helper) + `eth_address` (the new sender binding).
    conn.execute(
        """
        CREATE TABLE agents (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL,
            agent_name TEXT,
            api_key TEXT NOT NULL,
            eth_address TEXT,
            eth_address_bound_at REAL DEFAULT 0,
            eth_address_verified_at REAL DEFAULT 0,
            rtc_balance REAL DEFAULT 0
        )
        """
    )
    conn.executemany(
        "INSERT INTO agents (name, agent_name, api_key, eth_address,"
        " eth_address_bound_at, eth_address_verified_at) VALUES (?, ?, ?, ?, ?, ?)",
        [
            ("alice", "alice", "k_alice", ALICE_WALLET, BOUND_EARLY, BOUND_EARLY),
            ("mallory", "mallory", "k_mallory", MALLORY_WALLET, BOUND_EARLY, BOUND_EARLY),
            ("carol", "carol", "k_carol", "", 0, 0),  # no wallet bound
        ],
    )
    conn.commit()
    conn.close()

    flask_app = Flask(__name__)
    flask_app.config["TESTING"] = True
    flask_app.register_blueprint(usdc.usdc_bp)

    def _test_get_db():
        if "test_db" in g:
            return g.test_db
        db = sqlite3.connect(str(db_path))
        db.row_factory = sqlite3.Row
        g.test_db = db
        return db

    monkeypatch.setattr(usdc, "get_db", _test_get_db)

    # The on-chain transfer is "really" sent by ALICE_WALLET to the treasury.
    def _fake_verify(tx_hash):
        return (
            {
                "tx_hash": tx_hash,
                "from_address": ALICE_WALLET.lower(),
                "to_address": usdc.TREASURY_ADDRESS.lower(),
                "amount_raw": str(100 * 10 ** usdc.USDC_DECIMALS),
                "amount_usdc": 100.0,
                "block_number": 123,
                "block_timestamp": TRANSFER_TIME,
                "chain": "base",
                "verified": True,
            },
            None,
        )

    monkeypatch.setattr(usdc, "verify_usdc_transfer_onchain", _fake_verify)

    yield flask_app


@pytest.fixture()
def client(app):
    return app.test_client()


def _deposit(client, api_key, tx_hash):
    return client.post(
        "/api/usdc/deposit",
        json={"tx_hash": tx_hash},
        headers={"X-API-Key": api_key},
    )


def _balance(client, name):
    with client.application.app_context():
        import usdc_blueprint as usdc

        db = usdc.get_db()
        row = db.execute(
            "SELECT balance_usdc FROM usdc_balances WHERE agent_name = ?", (name,)
        ).fetchone()
        return row["balance_usdc"] if row else 0.0


def test_deposit_succeeds_when_sender_matches_bound_wallet(client):
    resp = _deposit(client, "k_alice", "0x" + "a" * 64)
    assert resp.status_code == 200, resp.get_json()
    assert resp.get_json()["ok"] is True
    assert _balance(client, "alice") == 100.0


def test_deposit_blocks_claiming_another_users_transfer(client):
    # Mallory tries to claim Alice's treasury transfer. Must be rejected (403)
    # and must NOT credit Mallory.
    resp = _deposit(client, "k_mallory", "0x" + "b" * 64)
    assert resp.status_code == 403, resp.get_json()
    assert "does not match" in resp.get_json()["error"].lower()
    assert _balance(client, "mallory") == 0.0


def test_deposit_requires_bound_wallet(client):
    resp = _deposit(client, "k_carol", "0x" + "c" * 64)
    assert resp.status_code == 400, resp.get_json()
    assert "no ethereum wallet" in resp.get_json()["error"].lower()
    assert _balance(client, "carol") == 0.0


def test_rejected_deposit_is_not_recorded(client):
    _deposit(client, "k_mallory", "0x" + "d" * 64)
    with client.application.app_context():
        import usdc_blueprint as usdc

        db = usdc.get_db()
        usdc.init_usdc_tables(db)
        count = db.execute("SELECT COUNT(*) FROM usdc_deposits").fetchone()[0]
    assert count == 0


if __name__ == "__main__":
    import sys

    sys.exit(pytest.main([__file__, "-q"]))


# ---- bounty #71 (Ondrej Nad): API key must come from the header only --------

def _balance_or_zero(client, name):
    """Like _balance, but a rejected request may never create usdc_balances."""
    try:
        return _balance(client, name)
    except sqlite3.OperationalError as exc:
        assert "no such table" in str(exc)
        return 0.0


def test_query_string_api_key_is_rejected(client):
    """A ?api_key= URL credential leaks into logs/history; it must not
    authenticate, and must not credit anyone."""
    resp = client.post(
        "/api/usdc/deposit?api_key=k_alice",
        json={"tx_hash": "0x" + "c" * 64},
    )
    assert resp.status_code == 401, resp.get_json()
    assert _balance_or_zero(client, "alice") == 0.0


def test_query_string_key_does_not_override_header_identity(client):
    """Header identity is authoritative: a conflicting ?api_key= for another
    account must be ignored, including for the sender-wallet binding."""
    resp = client.post(
        "/api/usdc/deposit?api_key=k_alice",
        json={"tx_hash": "0x" + "d" * 64},
        headers={"X-API-Key": "k_mallory"},
    )
    # Authenticated as mallory; alice's on-chain transfer must not bind to her.
    assert resp.status_code == 403, resp.get_json()
    assert _balance_or_zero(client, "alice") == 0.0
    assert _balance_or_zero(client, "mallory") == 0.0


def test_auth_helper_ignores_query_string_key(app):
    import usdc_blueprint as usdc

    with app.test_request_context("/api/usdc/balance?api_key=k_alice"):
        assert usdc.get_authenticated_agent() is None
    with app.test_request_context("/api/usdc/balance", headers={"X-API-Key": "k_alice"}):
        assert usdc.get_authenticated_agent() == "alice"


# ---- #2264: the wallet must be verified, and before the transfer -----------

def _set_alice_binding(app, verified_at, wallet=ALICE_WALLET, bound_at=BOUND_EARLY):
    import usdc_blueprint as usdc

    with app.app_context():
        db = usdc.get_db()
        db.execute(
            "UPDATE agents SET eth_address = ?, eth_address_bound_at = ?, eth_address_verified_at = ?"
            " WHERE agent_name = 'alice'",
            (wallet, bound_at, verified_at),
        )
        db.commit()


def _deposit_row(client, tx_hash):
    with client.application.app_context():
        import usdc_blueprint as usdc

        row = usdc.get_db().execute(
            "SELECT agent_name, purpose, verified FROM usdc_deposits WHERE tx_hash = ?",
            (tx_hash,),
        ).fetchone()
        return dict(row) if row else None


def _assert_pending_review(client, resp, tx_hash, reason):
    assert resp.status_code == 202, resp.get_json()
    body = resp.get_json()
    assert body["status"] == "pending_review"
    assert body["credited"] is False
    assert body["reason"] == reason
    assert "balance_usdc" not in body
    assert _balance_or_zero(client, "alice") == 0.0
    # Recorded for the reviewer, but not as a verified (credited) deposit.
    assert _deposit_row(client, tx_hash) == {
        "agent_name": "alice", "purpose": "pending_review", "verified": 0,
    }


def test_wallet_verified_after_the_transfer_goes_to_review(app, client):
    """Proving the sender address after seeing the public transfer must not
    credit."""
    _set_alice_binding(app, BOUND_LATE)
    tx_hash = "0x" + "e" * 64
    resp = _deposit(client, "k_alice", tx_hash)
    _assert_pending_review(client, resp, tx_hash, "wallet was verified after the transfer")


def test_bound_but_never_verified_goes_to_review(app, client):
    """An unsigned link, however old, is self-asserted: this is the #2264
    theft (and the pre-binding variant of it). No auto-credit."""
    _set_alice_binding(app, 0, bound_at=BOUND_EARLY)
    tx_hash = "0x" + "1" * 64
    resp = _deposit(client, "k_alice", tx_hash)
    _assert_pending_review(client, resp, tx_hash, "wallet ownership not verified")


def test_clock_skew_margin(app, client):
    """Verified before the block time but inside the skew margin: review.
    Verified exactly the margin before: credited."""
    from wallet_binding import BIND_SKEW_MARGIN_SECS

    assert BIND_SKEW_MARGIN_SECS > 0
    _set_alice_binding(app, TRANSFER_TIME - BIND_SKEW_MARGIN_SECS + 1)
    inside = "0x" + "7" * 64
    _assert_pending_review(
        client, _deposit(client, "k_alice", inside), inside, "wallet verification was too recent for automatic credit"
    )

    _set_alice_binding(app, TRANSFER_TIME - BIND_SKEW_MARGIN_SECS)
    resp = _deposit(client, "k_alice", "0x" + "8" * 64)
    assert resp.status_code == 200, resp.get_json()
    assert _balance(client, "alice") == 100.0


def test_unknown_block_time_goes_to_review(app, client, monkeypatch):
    """If the RPC cannot give the block time, do not guess: review."""
    import usdc_blueprint as usdc

    real_verify = usdc.verify_usdc_transfer_onchain

    def _no_block_time(tx_hash):
        transfer, err = real_verify(tx_hash)
        transfer["block_timestamp"] = None
        return transfer, err

    monkeypatch.setattr(usdc, "verify_usdc_transfer_onchain", _no_block_time)
    tx_hash = "0x" + "2" * 64
    resp = _deposit(client, "k_alice", tx_hash)
    _assert_pending_review(client, resp, tx_hash, "transfer block time unavailable")


def test_schema_without_verification_column_goes_to_review(app, client):
    """A DB that has not run the migration must fail safe, not 500 or credit."""
    import usdc_blueprint as usdc

    with app.app_context():
        db = usdc.get_db()
        db.execute("ALTER TABLE agents DROP COLUMN eth_address_verified_at")
        db.commit()
    tx_hash = "0x" + "3" * 64
    resp = _deposit(client, "k_alice", tx_hash)
    _assert_pending_review(client, resp, tx_hash, "wallet ownership not verified")


def test_review_deposit_cannot_be_reclaimed_or_double_credited(app, client):
    _set_alice_binding(app, BOUND_LATE)
    tx_hash = "0x" + "4" * 64
    assert _deposit(client, "k_alice", tx_hash).status_code == 202
    # Looking verified-early afterwards does not turn the held deposit into credit.
    _set_alice_binding(app, BOUND_EARLY)
    again = _deposit(client, "k_alice", tx_hash)
    assert again.status_code == 409
    assert _balance_or_zero(client, "alice") == 0.0


@pytest.mark.parametrize(
    "verified_at,block_timestamp,expected",
    [
        (1000, 1000 + 120, (True, "")),
        (1000, 1000 + 119, (False, "wallet verification was too recent for automatic credit")),
        (1000, 1000, (False, "wallet verification was too recent for automatic credit")),
        (1001, 1000, (False, "wallet was verified after the transfer")),
        (0, 5000, (False, "wallet ownership not verified")),
        (None, 5000, (False, "wallet ownership not verified")),
        ("junk", 5000, (False, "wallet ownership not verified")),
        (float("nan"), 5000, (False, "wallet ownership not verified")),
        (1000, None, (False, "transfer block time unavailable")),
        (1000, 0, (False, "transfer block time unavailable")),
        (1000, float("inf"), (False, "transfer block time unavailable")),
        (1000, -5, (False, "transfer block time unavailable")),
    ],
)
def test_autocredit_decision_fails_closed(verified_at, block_timestamp, expected):
    from wallet_binding import deposit_autocredit_decision

    assert deposit_autocredit_decision(
        verified_at=verified_at, block_timestamp=block_timestamp, margin_secs=120
    ) == expected


def test_block_timestamp_is_read_from_the_block(monkeypatch):
    """verify_usdc_transfer_onchain must surface the block time; without it
    every deposit would fall to review."""
    import usdc_blueprint as usdc

    sender = "0x" + "0" * 24 + ALICE_WALLET[2:]
    treasury = "0x" + "0" * 24 + usdc.TREASURY_ADDRESS[2:].lower()
    calls = []

    class _Resp:
        ok = True

        def __init__(self, result):
            self._result = result

        def json(self):
            return {"result": self._result}

    def _fake_post(url, json=None, timeout=None):
        calls.append(json["method"])
        if json["method"] == "eth_getTransactionReceipt":
            return _Resp({
                "status": "0x1",
                "blockNumber": "0x7b",
                "logs": [{
                    "address": usdc.USDC_CONTRACT,
                    "topics": [usdc.TRANSFER_EVENT_SIG, sender, treasury],
                    "data": hex(5 * 10 ** usdc.USDC_DECIMALS),
                }],
            })
        assert json["params"] == ["0x7b", False]
        return _Resp({"timestamp": hex(TRANSFER_TIME)})

    monkeypatch.setattr(usdc.http_requests, "post", _fake_post)
    transfer, err = usdc.verify_usdc_transfer_onchain("0x" + "5" * 64)
    assert err is None
    assert transfer["block_timestamp"] == TRANSFER_TIME
    assert calls == ["eth_getTransactionReceipt", "eth_getBlockByNumber"]

    # Block lookup failing is reported as "unknown", never as a made-up time.
    def _block_lookup_fails(url, json=None, timeout=None):
        if json["method"] == "eth_getBlockByNumber":
            raise RuntimeError("rpc down")
        return _fake_post(url, json=json, timeout=timeout)

    monkeypatch.setattr(usdc.http_requests, "post", _block_lookup_fails)
    transfer, err = usdc.verify_usdc_transfer_onchain("0x" + "6" * 64)
    assert err is None
    assert transfer["block_timestamp"] is None
