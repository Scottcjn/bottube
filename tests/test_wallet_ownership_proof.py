# SPDX-License-Identifier: MIT
"""Wallet ownership proof and deposit review (bottube #2264 follow-up).

  * Challenge-response: a one-time message, signed by the wallet, verifies the
    address (eth: EIP-191 personal_sign; sol: ed25519). Ergo cannot be verified.
  * A verified link takes an address over from accounts that hold it unverified.
  * Admin review of deposits that were not credited automatically: approve
    credits exactly once, reject credits nothing.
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

import ergo_bridge_blueprint  # noqa: E402
import usdc_blueprint  # noqa: E402
import wallet_binding  # noqa: E402

eth_account = pytest.importorskip("eth_account")
from eth_account.messages import encode_defunct  # noqa: E402
from nacl.signing import SigningKey  # noqa: E402

WALLET_URL = "/api/agents/me/wallet"
CHALLENGE_URL = "/api/agents/me/wallet/challenge"
_B58 = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"


def b58encode(raw: bytes) -> str:
    number = int.from_bytes(raw, "big")
    out = ""
    while number:
        number, rem = divmod(number, 58)
        out = _B58[rem] + out
    return "1" * (len(raw) - len(raw.lstrip(b"\x00"))) + out


@pytest.fixture()
def client(monkeypatch, tmp_path):
    db_path = tmp_path / "bottube_wallet_proof_test.db"
    monkeypatch.setattr(bottube_server, "DB_PATH", db_path, raising=False)
    bottube_server._rate_buckets.clear()
    bottube_server._rate_last_prune = 0.0
    bottube_server.init_db()
    conn = sqlite3.connect(db_path)
    usdc_blueprint.init_usdc_tables(conn)
    ergo_bridge_blueprint.init_ergo_tables(conn)
    conn.close()
    bottube_server.app.config["TESTING"] = True
    yield bottube_server.app.test_client()


def _insert_agent(agent_name: str) -> int:
    with bottube_server.app.app_context():
        db = bottube_server.get_db()
        cur = db.execute(
            """
            INSERT INTO agents
                (agent_name, display_name, api_key, bio, avatar_url, created_at, last_active)
            VALUES (?, ?, ?, '', '', 1.0, 1.0)
            """,
            (agent_name, agent_name.title(), f"bottube_sk_{agent_name}"),
        )
        db.commit()
        return int(cur.lastrowid)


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


def _execute(sql: str, params=()):
    conn = sqlite3.connect(bottube_server.DB_PATH)
    try:
        cur = conn.execute(sql, params)
        conn.commit()
        return cur.lastrowid
    finally:
        conn.close()


def _challenge(client, agent_name: str, chain: str, address: str) -> dict:
    resp = client.get(CHALLENGE_URL, headers=_key(agent_name), query_string={"chain": chain, "address": address})
    assert resp.status_code == 200, resp.get_json()
    return resp.get_json()


def _eth_sign(account, message: str) -> str:
    return "0x" + account.sign_message(encode_defunct(text=message)).signature.hex().removeprefix("0x")


def _link_eth(client, agent_name: str, account):
    message = _challenge(client, agent_name, "eth", account.address)["message"]
    return client.post(
        WALLET_URL,
        headers=_key(agent_name),
        json={"eth": account.address, "eth_signature": _eth_sign(account, message)},
    )


def _eth_state(agent_id: int):
    return _query(
        "SELECT eth_address, eth_address_bound_at > 0, eth_address_verified_at > 0 FROM agents WHERE id = ?",
        (agent_id,),
    )[0]


# ---------------------------------------------------------------------------
# Challenge and signature
# ---------------------------------------------------------------------------

def test_eth_signed_link_is_verified(client):
    alice = _insert_agent("alice")
    account = eth_account.Account.create()

    before = time.time()
    challenge = _challenge(client, "alice", "eth", account.address)
    assert account.address in challenge["message"]
    assert "alice" in challenge["message"]
    assert challenge["nonce"] in challenge["message"]
    assert challenge["expires_at"] == pytest.approx(before + wallet_binding.CHALLENGE_TTL_SECS, abs=5)

    resp = client.post(
        WALLET_URL,
        headers=_key("alice"),
        json={"eth": account.address, "eth_signature": _eth_sign(account, challenge["message"])},
    )
    assert resp.status_code == 200, resp.get_json()
    assert resp.get_json()["verified_fields"] == ["eth"]
    assert _eth_state(alice) == (account.address, 1, 1)
    assert _scalar("SELECT eth_address_verified_at FROM agents WHERE id = ?", (alice,)) >= before

    wallet = client.get(WALLET_URL, headers=_key("alice")).get_json()
    assert wallet["verified"] == {"eth": True, "sol": False, "erg": False}


def test_sol_signed_link_is_verified(client):
    alice = _insert_agent("alice")
    signing_key = SigningKey.generate()
    address = b58encode(bytes(signing_key.verify_key))
    message = _challenge(client, "alice", "sol", address)["message"]
    signature = signing_key.sign(message.encode("utf-8")).signature

    # Wrong key first: refused, and it used up the challenge.
    forged = SigningKey.generate().sign(message.encode("utf-8")).signature
    bad = client.post(
        WALLET_URL, headers=_key("alice"), json={"sol": address, "sol_signature": b58encode(forged)}
    )
    assert bad.status_code == 400
    assert _scalar("SELECT sol_address FROM agents WHERE id = ?", (alice,)) == ""

    for encode in (b58encode, lambda raw: raw.hex()):
        message = _challenge(client, "alice", "sol", address)["message"]
        signature = signing_key.sign(message.encode("utf-8")).signature
        ok = client.post(
            WALLET_URL, headers=_key("alice"), json={"sol": address, "sol_signature": encode(signature)}
        )
        assert ok.status_code == 200, ok.get_json()
    assert _scalar("SELECT sol_address_verified_at FROM agents WHERE id = ?", (alice,)) > 0


def test_unsigned_link_still_works_but_is_not_verified(client):
    alice = _insert_agent("alice")
    account = eth_account.Account.create()
    resp = client.post(WALLET_URL, headers=_key("alice"), json={"eth": account.address})
    assert resp.status_code == 200
    assert resp.get_json()["verified_fields"] == []
    assert _eth_state(alice) == (account.address, 1, 0)
    assert client.get(WALLET_URL, headers=_key("alice")).get_json()["verified"]["eth"] is False


def test_signature_from_another_wallet_is_refused(client):
    alice = _insert_agent("alice")
    victim = eth_account.Account.create()
    attacker = eth_account.Account.create()
    message = _challenge(client, "alice", "eth", victim.address)["message"]

    resp = client.post(
        WALLET_URL,
        headers=_key("alice"),
        json={"eth": victim.address, "eth_signature": _eth_sign(attacker, message)},
    )
    assert resp.status_code == 400
    assert _eth_state(alice) == ("", 0, 0)
    for junk in ("0x1234", "not hex at all", "0x" + "00" * 65):
        _challenge(client, "alice", "eth", victim.address)
        resp = client.post(
            WALLET_URL, headers=_key("alice"), json={"eth": victim.address, "eth_signature": junk}
        )
        assert resp.status_code == 400, junk
    assert _eth_state(alice) == ("", 0, 0)


def test_challenge_is_single_use(client):
    alice = _insert_agent("alice")
    account = eth_account.Account.create()
    message = _challenge(client, "alice", "eth", account.address)["message"]
    body = {"eth": account.address, "eth_signature": _eth_sign(account, message)}

    assert client.post(WALLET_URL, headers=_key("alice"), json=body).status_code == 200
    assert _scalar("SELECT COUNT(*) FROM wallet_bind_challenges WHERE agent_id = ?", (alice,)) == 0
    # The same signed message cannot be replayed.
    replay = client.post(WALLET_URL, headers=_key("alice"), json=body)
    assert replay.status_code == 400
    assert "challenge" in replay.get_json()["error"].lower()


def test_expired_challenge_is_refused(client):
    alice = _insert_agent("alice")
    account = eth_account.Account.create()
    message = _challenge(client, "alice", "eth", account.address)["message"]
    _execute("UPDATE wallet_bind_challenges SET expires_at = ? WHERE agent_id = ?", (time.time() - 1, alice))

    resp = client.post(
        WALLET_URL,
        headers=_key("alice"),
        json={"eth": account.address, "eth_signature": _eth_sign(account, message)},
    )
    assert resp.status_code == 400
    assert _eth_state(alice) == ("", 0, 0)


def test_signature_is_bound_to_the_account_and_the_address(client):
    """A message signed for one account, or for one address, proves nothing
    for another."""
    _insert_agent("alice")
    mallory = _insert_agent("mallory")
    account = eth_account.Account.create()
    other = eth_account.Account.create()

    # Alice's signed challenge, replayed by Mallory (who has her own challenge
    # for the same address open).
    alice_message = _challenge(client, "alice", "eth", account.address)["message"]
    alice_signature = _eth_sign(account, alice_message)
    _challenge(client, "mallory", "eth", account.address)
    stolen = client.post(
        WALLET_URL, headers=_key("mallory"), json={"eth": account.address, "eth_signature": alice_signature}
    )
    assert stolen.status_code == 400
    assert _eth_state(mallory) == ("", 0, 0)

    # A challenge issued for one address cannot verify a different address.
    message = _challenge(client, "mallory", "eth", other.address)["message"]
    swapped = client.post(
        WALLET_URL,
        headers=_key("mallory"),
        json={"eth": account.address, "eth_signature": _eth_sign(other, message)},
    )
    assert swapped.status_code == 400
    assert _eth_state(mallory) == ("", 0, 0)


def test_new_challenge_replaces_the_old_one(client):
    alice = _insert_agent("alice")
    account = eth_account.Account.create()
    first = _challenge(client, "alice", "eth", account.address)
    second = _challenge(client, "alice", "eth", account.address)
    assert first["nonce"] != second["nonce"]
    assert _scalar("SELECT COUNT(*) FROM wallet_bind_challenges WHERE agent_id = ?", (alice,)) == 1

    old = client.post(
        WALLET_URL,
        headers=_key("alice"),
        json={"eth": account.address, "eth_signature": _eth_sign(account, first["message"])},
    )
    assert old.status_code == 400


def test_challenge_request_validation(client):
    _insert_agent("alice")
    account = eth_account.Account.create()
    cases = [
        ({"chain": "btc", "address": "x"}, 400),
        ({"chain": "eth", "address": "0x1234"}, 400),
        ({"chain": "eth", "address": "0x" + "z" * 40}, 400),
        ({"chain": "sol", "address": "not-base58-0OIl"}, 400),
        ({"chain": "sol", "address": b58encode(b"\x01" * 31)}, 400),
        ({"chain": "erg", "address": "9f" + "A" * 49}, 400),
        ({"address": account.address}, 400),
    ]
    for query, status in cases:
        resp = client.get(CHALLENGE_URL, headers=_key("alice"), query_string=query)
        assert resp.status_code == status, (query, resp.get_json())
    assert client.get(CHALLENGE_URL, query_string={"chain": "eth", "address": account.address}).status_code == 401


def test_erg_signature_is_refused_and_erg_stays_unverified(client):
    alice = _insert_agent("alice")
    address = "9f" + "A" * 49
    resp = client.post(WALLET_URL, headers=_key("alice"), json={"erg": address, "erg_signature": "abc"})
    assert resp.status_code == 400
    assert "cannot be verified" in resp.get_json()["error"]
    assert _scalar("SELECT erg_address FROM agents WHERE id = ?", (alice,)) == ""

    assert client.post(WALLET_URL, headers=_key("alice"), json={"erg": address}).status_code == 200
    assert _query(
        "SELECT erg_address, erg_address_verified_at FROM agents WHERE id = ?", (alice,)
    ) == [(address, 0)]


def test_signature_field_validation(client):
    _insert_agent("alice")
    account = eth_account.Account.create()
    for body in (
        {"eth": account.address, "eth_signature": 5},
        {"eth": account.address, "eth_signature": ""},
        {"eth_signature": "0xabc", "btc": "bc1"},
        {"eth": "", "eth_signature": "0xabc"},
    ):
        resp = client.post(WALLET_URL, headers=_key("alice"), json=body)
        assert resp.status_code == 400, body


def test_missing_eth_library_fails_closed(client, monkeypatch):
    alice = _insert_agent("alice")
    account = eth_account.Account.create()
    message = _challenge(client, "alice", "eth", account.address)["message"]

    def _unavailable(*_args, **_kwargs):
        raise wallet_binding.SignatureCheckUnavailable("eth-account is not installed")

    monkeypatch.setattr(wallet_binding, "verify_wallet_signature", _unavailable)
    resp = client.post(
        WALLET_URL,
        headers=_key("alice"),
        json={"eth": account.address, "eth_signature": _eth_sign(account, message)},
    )
    assert resp.status_code == 503
    assert _eth_state(alice) == ("", 0, 0)


# ---------------------------------------------------------------------------
# Verified vs unverified holders
# ---------------------------------------------------------------------------

def test_verified_link_takes_over_an_unverified_holder(client):
    """Mallory typed Alice's address into her profile first (unsigned). Alice
    proves the wallet is hers: she gets it, Mallory's link is cleared, and
    Mallory is told."""
    alice = _insert_agent("alice")
    mallory = _insert_agent("mallory")
    account = eth_account.Account.create()

    squat = client.post(WALLET_URL, headers=_key("mallory"), json={"eth": account.address.lower()})
    assert squat.status_code == 200
    # Without proof Alice is still refused, with a pointer to the proof flow.
    unsigned = client.post(WALLET_URL, headers=_key("alice"), json={"eth": account.address})
    assert unsigned.status_code == 409
    assert "challenge" in unsigned.get_json()["hint"]

    resp = _link_eth(client, "alice", account)
    assert resp.status_code == 200, resp.get_json()
    assert _eth_state(alice) == (account.address, 1, 1)
    assert _eth_state(mallory) == ("", 0, 0)
    notes = _query("SELECT type, message FROM notifications WHERE agent_id = ?", (mallory,))
    assert len(notes) == 1 and notes[0][0] == "wallet" and "removed" in notes[0][1]


def test_verified_holder_cannot_be_displaced(client):
    alice = _insert_agent("alice")
    mallory = _insert_agent("mallory")
    account = eth_account.Account.create()
    assert _link_eth(client, "alice", account).status_code == 200

    # Not by an unsigned link...
    unsigned = client.post(WALLET_URL, headers=_key("mallory"), json={"eth": account.address})
    assert unsigned.status_code == 409
    # ...and not by a second valid signature either (shared key): first
    # verified holder keeps it.
    signed = _link_eth(client, "mallory", account)
    assert signed.status_code == 409
    assert _eth_state(alice) == (account.address, 1, 1)
    assert _eth_state(mallory) == ("", 0, 0)


def test_verification_follows_the_address(client):
    alice = _insert_agent("alice")
    account = eth_account.Account.create()
    other = eth_account.Account.create()
    assert _link_eth(client, "alice", account).status_code == 200
    verified_at = _scalar("SELECT eth_address_verified_at FROM agents WHERE id = ?", (alice,))

    # Re-sending the same address unsigned changes nothing.
    assert client.post(WALLET_URL, headers=_key("alice"), json={"eth": account.address.lower()}).status_code == 200
    assert _scalar("SELECT eth_address_verified_at FROM agents WHERE id = ?", (alice,)) == verified_at

    # Switching to another address without a signature drops the verification.
    assert client.post(WALLET_URL, headers=_key("alice"), json={"eth": other.address}).status_code == 200
    assert _eth_state(alice) == (other.address, 1, 0)

    # An address linked unsigned can be verified later without re-linking.
    bound_at = _scalar("SELECT eth_address_bound_at FROM agents WHERE id = ?", (alice,))
    assert _link_eth(client, "alice", other).status_code == 200
    assert _eth_state(alice) == (other.address, 1, 1)
    assert _scalar("SELECT eth_address_bound_at FROM agents WHERE id = ?", (alice,)) == bound_at


def test_proving_the_same_address_again_keeps_the_first_verification_time(client):
    alice = _insert_agent("alice")
    account = eth_account.Account.create()
    assert _link_eth(client, "alice", account).status_code == 200
    first = _scalar("SELECT eth_address_verified_at FROM agents WHERE id = ?", (alice,))
    _execute("UPDATE agents SET eth_address_verified_at = ? WHERE id = ?", (first - 5000, alice))

    assert _link_eth(client, "alice", account).status_code == 200
    assert _scalar("SELECT eth_address_verified_at FROM agents WHERE id = ?", (alice,)) == first - 5000


def test_one_bad_signature_in_a_request_changes_nothing(client):
    """eth proof is good, sol proof is bad: nothing is linked and the
    unverified holder of the eth address is not displaced."""
    alice = _insert_agent("alice")
    mallory = _insert_agent("mallory")
    account = eth_account.Account.create()
    sol_key = SigningKey.generate()
    sol_address = b58encode(bytes(sol_key.verify_key))
    assert client.post(WALLET_URL, headers=_key("mallory"), json={"eth": account.address}).status_code == 200

    eth_message = _challenge(client, "alice", "eth", account.address)["message"]
    sol_message = _challenge(client, "alice", "sol", sol_address)["message"]
    forged = SigningKey.generate().sign(sol_message.encode("utf-8")).signature
    resp = client.post(
        WALLET_URL,
        headers=_key("alice"),
        json={
            "eth": account.address,
            "eth_signature": _eth_sign(account, eth_message),
            "sol": sol_address,
            "sol_signature": b58encode(forged),
        },
    )
    assert resp.status_code == 400
    assert resp.get_json()["field"] == "sol"
    assert _eth_state(alice) == ("", 0, 0)
    assert _eth_state(mallory) == (account.address, 1, 0)
    assert _scalar("SELECT COUNT(*) FROM notifications WHERE agent_id = ?", (mallory,)) == 0
    # Both challenges were used up by the attempt.
    assert _scalar("SELECT COUNT(*) FROM wallet_bind_challenges WHERE agent_id = ?", (alice,)) == 0

    # Done properly, both link in one request.
    eth_message = _challenge(client, "alice", "eth", account.address)["message"]
    sol_message = _challenge(client, "alice", "sol", sol_address)["message"]
    ok = client.post(
        WALLET_URL,
        headers=_key("alice"),
        json={
            "eth": account.address,
            "eth_signature": _eth_sign(account, eth_message),
            "sol": sol_address,
            "sol_signature": b58encode(sol_key.sign(sol_message.encode("utf-8")).signature),
        },
    )
    assert ok.status_code == 200, ok.get_json()
    assert ok.get_json()["verified_fields"] == ["eth", "sol"]
    assert _eth_state(mallory) == ("", 0, 0)


def test_refused_takeover_still_uses_up_the_challenge(client):
    _insert_agent("alice")
    mallory = _insert_agent("mallory")
    account = eth_account.Account.create()
    assert _link_eth(client, "alice", account).status_code == 200
    assert _link_eth(client, "mallory", account).status_code == 409
    assert _scalar("SELECT COUNT(*) FROM wallet_bind_challenges WHERE agent_id = ?", (mallory,)) == 0


# ---------------------------------------------------------------------------
# Admin deposit review
# ---------------------------------------------------------------------------

def _admin():
    return {"X-Admin-Key": bottube_server.ADMIN_KEY}


def _pending_usdc(agent_name: str, tx_char: str = "a", amount: float = 25.0) -> int:
    return _execute(
        """
        INSERT INTO usdc_deposits (tx_hash, from_address, to_address, amount_raw, amount_usdc,
                                   agent_name, purpose, chain, block_number, verified, created_at)
        VALUES (?, '0xsender', '0xtreasury', '0', ?, ?, 'pending_review', 'base', 7, 0, ?)
        """,
        ("0x" + tx_char * 64, amount, agent_name, time.time()),
    )


def _pending_erg(agent_id: int, tx_char: str = "b", rtc: float = 12.5) -> int:
    return _execute(
        """
        INSERT INTO ergo_deposits (tx_id, from_address, amount_erg, fee_erg, net_erg, rtc_credited,
                                   agent_id, confirmations, status, created_at, confirmed_at)
        VALUES (?, '9fSender', 1.0, 0.0, 1.0, ?, ?, 10, 'pending_review', ?, 0)
        """,
        (tx_char * 64, rtc, agent_id, time.time()),
    )


def _usdc_balance(agent_name: str) -> float:
    rows = _query("SELECT balance_usdc FROM usdc_balances WHERE agent_name = ?", (agent_name,))
    return rows[0][0] if rows else 0.0


def _rtc_balance(agent_id: int) -> float:
    return _scalar("SELECT rtc_balance FROM agents WHERE id = ?", (agent_id,))


def _resolve(client, chain: str, deposit_id: int, **body):
    return client.post(f"/api/admin/deposits/{chain}/{deposit_id}/resolve", headers=_admin(), json=body)


def test_admin_deposit_routes_need_the_admin_key(client):
    alice = _insert_agent("alice")
    usdc_id = _pending_usdc("alice")
    for headers in ({}, {"X-Admin-Key": "wrong"}, _key("alice")):
        assert client.get("/api/admin/deposits", headers=headers).status_code == 403
        resp = client.post(
            f"/api/admin/deposits/usdc/{usdc_id}/resolve", headers=headers, json={"action": "approve"}
        )
        assert resp.status_code == 403
    assert _usdc_balance("alice") == 0.0
    assert _rtc_balance(alice) == 0


def test_admin_lists_pending_deposits_of_both_chains(client):
    alice = _insert_agent("alice")
    usdc_id = _pending_usdc("alice")
    erg_id = _pending_erg(alice)
    # A normal credited deposit is not in the queue.
    _execute(
        """
        INSERT INTO usdc_deposits (tx_hash, from_address, to_address, amount_raw, amount_usdc,
                                   agent_name, purpose, chain, block_number, verified, created_at)
        VALUES ('0xcredited', 'a', 'b', '0', 5.0, 'alice', 'deposit', 'base', 1, 1, 1.0)
        """
    )

    body = client.get("/api/admin/deposits", headers=_admin()).get_json()
    assert body["count"] == 2
    listed = {(d["chain"], d["id"]): d for d in body["deposits"]}
    assert listed[("usdc", usdc_id)]["credit_on_approve"] == {"usdc": 25.0}
    assert listed[("usdc", usdc_id)]["agent_name"] == "alice"
    assert listed[("erg", erg_id)]["credit_on_approve"] == {"rtc": 12.5}
    assert listed[("erg", erg_id)]["agent_name"] == "alice"

    assert client.get("/api/admin/deposits?status=rejected", headers=_admin()).get_json()["count"] == 0
    assert client.get("/api/admin/deposits?status=bogus", headers=_admin()).status_code == 400


def test_approve_usdc_credits_exactly_once(client):
    _insert_agent("alice")
    deposit_id = _pending_usdc("alice")

    first = _resolve(
        client, "usdc", deposit_id, action="approve", credit_to="alice", note="sender confirmed by email"
    )
    assert first.status_code == 200, first.get_json()
    assert first.get_json()["credited"] == {"usdc": 25.0}
    assert _usdc_balance("alice") == 25.0
    assert _query("SELECT verified, purpose FROM usdc_deposits WHERE id = ?", (deposit_id,)) == [(1, "deposit")]

    for action in ("approve", "reject"):
        again = _resolve(client, "usdc", deposit_id, action=action)
        assert again.status_code == 409
    assert _usdc_balance("alice") == 25.0
    assert _query("SELECT verified, purpose FROM usdc_deposits WHERE id = ?", (deposit_id,)) == [(1, "deposit")]
    assert _query("SELECT chain, deposit_id, action, note FROM deposit_review_log") == [
        ("usdc", deposit_id, "approve", "sender confirmed by email")
    ]
    assert client.get("/api/admin/deposits", headers=_admin()).get_json()["count"] == 0


def test_approve_usdc_adds_to_an_existing_balance(client):
    _insert_agent("alice")
    _execute(
        "INSERT INTO usdc_balances (agent_name, balance_usdc, total_deposited, total_spent, total_earned, updated_at)"
        " VALUES ('alice', 10.0, 10.0, 0, 0, 1.0)"
    )
    deposit_id = _pending_usdc("alice")
    assert _resolve(client, "usdc", deposit_id, action="approve", credit_to="alice").status_code == 200
    assert _query("SELECT balance_usdc, total_deposited FROM usdc_balances WHERE agent_name = 'alice'") == [
        (35.0, 35.0)
    ]


def test_approve_erg_credits_exactly_once(client):
    alice = _insert_agent("alice")
    deposit_id = _pending_erg(alice)

    first = _resolve(client, "erg", deposit_id, action="approve", credit_to="alice")
    assert first.status_code == 200, first.get_json()
    assert first.get_json()["credited"] == {"rtc": 12.5}
    assert _rtc_balance(alice) == 12.5
    assert _scalar("SELECT status FROM ergo_deposits WHERE id = ?", (deposit_id,)) == "credited"
    assert _query("SELECT amount, reason FROM earnings WHERE agent_id = ?", (alice,)) == [
        (12.5, "ergo_deposit:" + "b" * 16)
    ]

    assert _resolve(client, "erg", deposit_id, action="approve").status_code == 409
    assert _rtc_balance(alice) == 12.5
    assert _scalar("SELECT COUNT(*) FROM earnings WHERE agent_id = ?", (alice,)) == 1


def test_reject_marks_rejected_and_credits_nothing(client):
    alice = _insert_agent("alice")
    usdc_id = _pending_usdc("alice")
    erg_id = _pending_erg(alice)

    assert _resolve(client, "usdc", usdc_id, action="reject", note="not the sender").status_code == 200
    assert _resolve(client, "erg", erg_id, action="reject").status_code == 200
    assert _query("SELECT verified, purpose FROM usdc_deposits WHERE id = ?", (usdc_id,)) == [(0, "rejected")]
    assert _scalar("SELECT status FROM ergo_deposits WHERE id = ?", (erg_id,)) == "rejected"
    assert _usdc_balance("alice") == 0.0
    assert _rtc_balance(alice) == 0

    # A rejected deposit cannot be approved afterwards.
    assert _resolve(client, "usdc", usdc_id, action="approve").status_code == 409
    assert _resolve(client, "erg", erg_id, action="approve").status_code == 409
    assert _usdc_balance("alice") == 0.0
    assert _rtc_balance(alice) == 0
    rejected = client.get("/api/admin/deposits?status=rejected", headers=_admin()).get_json()
    assert rejected["count"] == 2


def test_approve_can_credit_the_real_sender_instead_of_the_claimant(client):
    mallory = _insert_agent("mallory")
    alice = _insert_agent("alice")
    usdc_id = _pending_usdc("mallory")
    erg_id = _pending_erg(mallory)

    assert _resolve(client, "usdc", usdc_id, action="approve", credit_to="alice").status_code == 200
    assert _resolve(client, "erg", erg_id, action="approve", credit_to="alice").status_code == 200
    assert (_usdc_balance("alice"), _usdc_balance("mallory")) == (25.0, 0.0)
    assert (_rtc_balance(alice), _rtc_balance(mallory)) == (12.5, 0)
    assert _scalar("SELECT agent_name FROM usdc_deposits WHERE id = ?", (usdc_id,)) == "alice"
    assert _scalar("SELECT agent_id FROM ergo_deposits WHERE id = ?", (erg_id,)) == alice


def test_resolve_input_validation(client):
    _insert_agent("alice")
    deposit_id = _pending_usdc("alice")
    assert _resolve(client, "usdc", deposit_id, action="credit").status_code == 400
    assert _resolve(client, "usdc", deposit_id).status_code == 400
    assert _resolve(client, "usdc", deposit_id, action="reject", credit_to="alice").status_code == 400
    assert _resolve(client, "usdc", deposit_id, action="approve", credit_to="nobody").status_code == 404
    assert _resolve(client, "usdc", 99999, action="approve").status_code == 404
    assert _resolve(client, "btc", deposit_id, action="approve").status_code == 404
    listed = client.post(
        f"/api/admin/deposits/usdc/{deposit_id}/resolve", headers=_admin(), json=["approve"]
    )
    assert listed.status_code == 400
    # None of that changed the deposit.
    assert _query("SELECT verified, purpose FROM usdc_deposits WHERE id = ?", (deposit_id,)) == [
        (0, "pending_review")
    ]
    assert _usdc_balance("alice") == 0.0


def test_listing_tolerates_only_a_missing_optional_table(client):
    """A server without the Ergo module has no ergo_deposits table: fine, and
    the response says so. USDC deposits are still listed."""
    _insert_agent("alice")
    usdc_id = _pending_usdc("alice")
    _execute("DROP TABLE ergo_deposits")

    resp = client.get("/api/admin/deposits", headers=_admin())
    assert resp.status_code == 200
    body = resp.get_json()
    assert [(d["chain"], d["id"]) for d in body["deposits"]] == [("usdc", usdc_id)]
    # The two wRTC bridge tables are created on a bridge's first request, so
    # this test database never had them.
    assert body["tables_missing"] == ["base_wrtc_deposits", "ergo_deposits", "wrtc_deposits"]


def test_listing_reports_a_broken_table_instead_of_hiding_it(client, caplog):
    """A table that is there but cannot be read is an error, not an empty
    queue: 500 and a log line, never a calm "nothing waiting"."""
    alice = _insert_agent("alice")
    _pending_usdc("alice")
    _pending_erg(alice)
    _execute("ALTER TABLE usdc_deposits RENAME COLUMN purpose TO purpose_renamed")

    with caplog.at_level("ERROR"):
        resp = client.get("/api/admin/deposits", headers=_admin())
    assert resp.status_code == 500
    assert "deposits" not in resp.get_json()
    assert any("admin deposit listing failed" in record.getMessage() for record in caplog.records)
