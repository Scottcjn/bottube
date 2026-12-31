# SPDX-License-Identifier: MIT
import sqlite3
import time
from importlib import metadata

import pytest
import werkzeug
from flask import Flask, g

import usdc_blueprint

if not hasattr(werkzeug, "__version__"):
    werkzeug.__version__ = metadata.version("werkzeug")


@pytest.fixture
def usdc_client(tmp_path):
    db_path = tmp_path / "bottube.db"
    app = Flask(__name__)
    app.config["TESTING"] = True
    app.register_blueprint(usdc_blueprint.usdc_bp)

    @app.before_request
    def before_request():
        g.db = sqlite3.connect(db_path)
        g.db.row_factory = sqlite3.Row

    @app.teardown_request
    def teardown_request(_exc):
        db = getattr(g, "db", None)
        if db is not None:
            db.close()

    with sqlite3.connect(db_path) as db:
        # Mirror the production agents schema (bottube_server.py): the
        # identity column is agent_name, not name.
        db.execute(
            "CREATE TABLE agents ("
            "id INTEGER PRIMARY KEY AUTOINCREMENT, "
            "agent_name TEXT UNIQUE NOT NULL, "
            "api_key TEXT UNIQUE NOT NULL)"
        )
        usdc_blueprint.init_usdc_tables(db)
        now = time.time()
        db.executemany(
            "INSERT INTO agents (agent_name, api_key) VALUES (?, ?)",
            [("alice", "key-alice"), ("bob", "key-bob")],
        )
        db.execute(
            """
            INSERT INTO usdc_balances
            (agent_name, balance_usdc, total_deposited, total_spent, total_earned, updated_at)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            ("alice", 10.0, 10.0, 0.0, 0.0, now),
        )
        db.commit()

    client = app.test_client()
    client.db_path = db_path
    client.auth_headers = {"X-API-Key": "key-alice"}
    return client


def _table_count(db_path, table):
    with sqlite3.connect(db_path) as db:
        return db.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]


def _balance(db_path, agent_name):
    with sqlite3.connect(db_path) as db:
        row = db.execute(
            "SELECT balance_usdc, total_spent FROM usdc_balances WHERE agent_name = ?",
            (agent_name,),
        ).fetchone()
    return row


@pytest.mark.parametrize("amount", ["abc", "NaN", "Infinity", True])
def test_usdc_tip_rejects_malformed_amounts_without_writes(usdc_client, amount):
    before_tips = _table_count(usdc_client.db_path, "usdc_tips")
    before_alice = _balance(usdc_client.db_path, "alice")

    response = usdc_client.post(
        "/api/usdc/tip",
        json={"to_agent": "bob", "amount_usdc": amount},
        headers=usdc_client.auth_headers,
    )

    assert response.status_code == 400
    assert response.get_json()["error"] == "amount_usdc must be a finite number"
    assert _table_count(usdc_client.db_path, "usdc_tips") == before_tips
    assert _balance(usdc_client.db_path, "alice") == before_alice


@pytest.mark.parametrize("amount", ["abc", "NaN", "Infinity", True])
def test_usdc_payout_rejects_malformed_amounts_without_writes(usdc_client, amount):
    before_payouts = _table_count(usdc_client.db_path, "usdc_payouts")
    before_alice = _balance(usdc_client.db_path, "alice")

    response = usdc_client.post(
        "/api/usdc/payout",
        json={"to_address": "0x" + "a" * 40, "amount_usdc": amount},
        headers=usdc_client.auth_headers,
    )

    assert response.status_code == 400
    assert response.get_json()["error"] == "amount_usdc must be a finite number"
    assert _table_count(usdc_client.db_path, "usdc_payouts") == before_payouts
    assert _balance(usdc_client.db_path, "alice") == before_alice


def test_usdc_payout_rejects_non_string_address_without_writes(usdc_client):
    before_payouts = _table_count(usdc_client.db_path, "usdc_payouts")
    before_alice = _balance(usdc_client.db_path, "alice")

    response = usdc_client.post(
        "/api/usdc/payout",
        json={"to_address": ["0x" + "a" * 40], "amount_usdc": "1.25"},
        headers=usdc_client.auth_headers,
    )

    assert response.status_code == 400
    assert response.get_json()["error"] == "to_address must be a string"
    assert _table_count(usdc_client.db_path, "usdc_payouts") == before_payouts
    assert _balance(usdc_client.db_path, "alice") == before_alice


def test_usdc_tip_rejects_non_object_json_body(usdc_client):
    before_tips = _table_count(usdc_client.db_path, "usdc_tips")

    response = usdc_client.post(
        "/api/usdc/tip",
        json=["not", "an", "object"],
        headers=usdc_client.auth_headers,
    )

    assert response.status_code == 400
    assert response.get_json()["error"] == "JSON object required"
    assert _table_count(usdc_client.db_path, "usdc_tips") == before_tips


@pytest.mark.parametrize(
    ("payload", "error"),
    [
        ({"to_agent": ["bob"], "amount_usdc": "1.00"}, "to_agent must be a string"),
        ({"video_id": ["video-1"], "amount_usdc": "1.00"}, "video_id must be a string"),
    ],
)
def test_usdc_tip_rejects_malformed_recipient_fields_without_writes(
    usdc_client,
    payload,
    error,
):
    before_tips = _table_count(usdc_client.db_path, "usdc_tips")
    before_alice = _balance(usdc_client.db_path, "alice")

    response = usdc_client.post(
        "/api/usdc/tip",
        json=payload,
        headers=usdc_client.auth_headers,
    )

    assert response.status_code == 400
    assert response.get_json()["error"] == error
    assert _table_count(usdc_client.db_path, "usdc_tips") == before_tips
    assert _balance(usdc_client.db_path, "alice") == before_alice


def test_usdc_deposit_rejects_non_object_json_before_verification(
    usdc_client,
    monkeypatch,
):
    monkeypatch.setattr(
        usdc_blueprint,
        "verify_usdc_transfer_onchain",
        lambda _tx_hash: pytest.fail("verification should not run"),
    )

    response = usdc_client.post(
        "/api/usdc/deposit",
        json="not-object",
        headers=usdc_client.auth_headers,
    )

    assert response.status_code == 400
    assert response.get_json()["error"] == "JSON object required"
    assert _table_count(usdc_client.db_path, "usdc_deposits") == 0


def test_usdc_deposit_rejects_non_string_tx_hash_before_verification(
    usdc_client,
    monkeypatch,
):
    monkeypatch.setattr(
        usdc_blueprint,
        "verify_usdc_transfer_onchain",
        lambda _tx_hash: pytest.fail("verification should not run"),
    )

    response = usdc_client.post(
        "/api/usdc/deposit",
        json={"tx_hash": ["0xabc"]},
        headers=usdc_client.auth_headers,
    )

    assert response.status_code == 400
    assert response.get_json()["error"].startswith("tx_hash required")
    assert _table_count(usdc_client.db_path, "usdc_deposits") == 0


def test_usdc_premium_rejects_non_object_json_without_writes(usdc_client):
    before_premium = _table_count(usdc_client.db_path, "usdc_premium")
    before_alice = _balance(usdc_client.db_path, "alice")

    response = usdc_client.post(
        "/api/usdc/premium",
        json="not-object",
        headers=usdc_client.auth_headers,
    )

    assert response.status_code == 400
    assert response.get_json()["error"] == "JSON object required"
    assert _table_count(usdc_client.db_path, "usdc_premium") == before_premium
    assert _balance(usdc_client.db_path, "alice") == before_alice


def test_usdc_premium_rejects_non_string_tier_without_writes(usdc_client):
    before_premium = _table_count(usdc_client.db_path, "usdc_premium")
    before_alice = _balance(usdc_client.db_path, "alice")

    response = usdc_client.post(
        "/api/usdc/premium",
        json={"tier": ["basic"]},
        headers=usdc_client.auth_headers,
    )

    assert response.status_code == 400
    assert response.get_json()["error"] == "tier must be a string"
    assert _table_count(usdc_client.db_path, "usdc_premium") == before_premium
    assert _balance(usdc_client.db_path, "alice") == before_alice


def test_usdc_verify_payment_rejects_non_object_json_before_verification(
    usdc_client,
    monkeypatch,
):
    monkeypatch.setattr(
        usdc_blueprint,
        "verify_usdc_transfer_onchain",
        lambda _tx_hash: pytest.fail("verification should not run"),
    )

    response = usdc_client.post("/api/usdc/verify-payment", json=["bad"])

    assert response.status_code == 400
    assert response.get_json()["error"] == "JSON object required"


def test_usdc_verify_payment_rejects_non_string_tx_hash_before_verification(
    usdc_client,
    monkeypatch,
):
    monkeypatch.setattr(
        usdc_blueprint,
        "verify_usdc_transfer_onchain",
        lambda _tx_hash: pytest.fail("verification should not run"),
    )

    response = usdc_client.post(
        "/api/usdc/verify-payment",
        json={"tx_hash": ["0xabc"]},
    )

    assert response.status_code == 400
    assert response.get_json()["error"] == "tx_hash required"


def test_valid_usdc_tip_still_debits_sender_and_credits_creator(usdc_client):
    response = usdc_client.post(
        "/api/usdc/tip",
        json={"to_agent": "bob", "amount_usdc": "2.00"},
        headers=usdc_client.auth_headers,
    )

    assert response.status_code == 200
    body = response.get_json()
    assert body["ok"] is True
    assert body["tip"]["creator_receives"] == 1.7
    assert body["tip"]["platform_fee"] == 0.3

    alice = _balance(usdc_client.db_path, "alice")
    bob = _balance(usdc_client.db_path, "bob")
    assert alice == (8.0, 2.0)
    assert bob == (1.7, 0.0)
    assert _table_count(usdc_client.db_path, "usdc_tips") == 1


def test_valid_usdc_payout_still_creates_pending_request(usdc_client):
    response = usdc_client.post(
        "/api/usdc/payout",
        json={"to_address": "0x" + "b" * 40, "amount_usdc": "1.25"},
        headers=usdc_client.auth_headers,
    )

    assert response.status_code == 200
    body = response.get_json()
    assert body["ok"] is True
    assert body["payout"]["status"] == "pending"
    assert body["payout"]["amount_usdc"] == 1.25
    assert _balance(usdc_client.db_path, "alice") == (8.75, 1.25)
    assert _table_count(usdc_client.db_path, "usdc_payouts") == 1


@pytest.mark.parametrize(("action", "payload", "required"), [
    ("tip", {"to_agent": "bob", "amount_usdc": 11}, 11),
    ("premium", {"tier": "enterprise"}, 25),
])
def test_usdc_shortfall_points_to_deposit_instructions(usdc_client, action, payload, required):
    response = usdc_client.post(
        f"/api/usdc/{action}", json=payload, headers=usdc_client.auth_headers,
    )
    assert response.status_code == 400
    error = response.get_json()
    assert error["balance"] == 10
    assert error["required"] == required
    assert _balance(usdc_client.db_path, "alice") == (10, 0)
    assert error["deposit_info"] == "/api/usdc/info"

    info = usdc_client.get(error["deposit_info"]).get_json()
    steps = info["how_it_works"]
    assert "verify" in steps["1"].lower()
    assert str(usdc_blueprint.BIND_SKEW_MARGIN_SECS) in steps["1"]
    assert "verified wallet" in steps["2"]
    assert "treasury" in steps["2"]
    assert "tx_hash" in steps["3"]
    assert "pending_review" in steps["4"]
    assert "wallet_funding" not in info


@pytest.mark.parametrize("source", ["ethereum", "arbitrum", "optimism", "polygon", "avalanche", "solana", "bnb"])
def test_usdc_funding_is_a_static_link_to_fund_own_wallet(usdc_client, monkeypatch, source):
    def no_network(*args, **kwargs):
        pytest.fail("The deposit guide must not make external requests")

    monkeypatch.setattr(usdc_blueprint.http_requests.Session, "request", no_network)
    info = usdc_client.get("/api/usdc/info", query_string={
        "funding_from": source, "address": "example", "amount": "42",
    }).get_json()
    funding = info.pop("wallet_funding")
    assert info == usdc_client.get("/api/usdc/info").get_json()
    assert info["chain_id"] == 8453
    assert info["usdc_contract"] == usdc_blueprint.USDC_CONTRACT
    assert funding["review_url"] == f"https://www.bitpont.com/bridge/{'evm-56' if source == 'bnb' else source}/usdc/base/usdc/#sourceToken"
    assert "own verified wallet" in funding["instructions"]
    assert "treasury" in funding["instructions"]


@pytest.mark.parametrize("sources", [[], [""], ["base"], ["other"], ["ethereum", "solana"]])
def test_usdc_info_omits_external_provider_without_one_supported_source(usdc_client, sources):
    response = usdc_client.get("/api/usdc/info", query_string=[("funding_from", s) for s in sources])
    assert response.status_code == 200
    assert "wallet_funding" not in response.get_json()
    assert b"bitpont" not in response.data.lower()
