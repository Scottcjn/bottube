# SPDX-License-Identifier: MIT
"""
Tests for the optional Nano (XNO) network in x402_payment.py.

The Nano node is faked by monkeypatching x402_payment._nano_rpc (or the
HTTP post underneath it); no real node is contacted.
"""

import json
import sys
import types
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

try:
    import flask  # noqa: F401
except ImportError:
    # Same minimal stub as test_x402_payment.py, only used when Flask is absent.
    flask_stub = types.ModuleType("flask")
    flask_stub.Blueprint = lambda *a, **kw: types.SimpleNamespace(route=lambda *a, **kw: lambda f: f)
    flask_stub.request = types.SimpleNamespace(method="GET", full_path="/", headers={}, args={})
    flask_stub.jsonify = lambda d: d
    flask_stub.g = types.SimpleNamespace()
    sys.modules.setdefault("flask", flask_stub)

import x402_payment


PAYEE = "nano_3" + "x" * 59
OTHER = "nano_1" + "y" * 59
SENDER = "nano_1" + "z" * 59
BLOCK_HASH = "AB" * 32
RATE = "3"
FINGERPRINT = "GET:/x402/api/search?q=retro"
PRICE = x402_payment.PRICING["search"]  # 0.0001 USD
# 0.0001 USD / 3 USD per XNO = 3.33...e25 raw, rounded up.
QUOTE_RAW = 33333333333333333333333334


@pytest.fixture(autouse=True)
def nano_env(monkeypatch, tmp_path):
    monkeypatch.setattr(x402_payment, "_REPLAY_DB_PATH", tmp_path / "x402.db")
    x402_payment._payment_cache.clear()
    x402_payment._nano_used_hashes.clear()
    monkeypatch.setenv("NANO_RPC", "http://nano-node.invalid:7076")
    monkeypatch.setenv("BOTTUBE_NANO_ADDRESS", PAYEE)
    monkeypatch.setenv("NANO_USD_RATE", RATE)
    yield
    x402_payment._payment_cache.clear()
    x402_payment._nano_used_hashes.clear()


def _block_info(**overrides):
    info = {
        "block_account": SENDER,
        "amount": str(QUOTE_RAW),
        "confirmed": "true",
        "subtype": "send",
        "contents": {"type": "state", "link_as_account": PAYEE},
    }
    info.update(overrides)
    return info


@pytest.fixture
def fake_node(monkeypatch):
    node = types.SimpleNamespace(calls=[], info=_block_info(), error=None)

    def fake_rpc(rpc_url, action, params, **kwargs):
        node.calls.append((rpc_url, action, dict(params)))
        if node.error is not None:
            raise node.error
        return node.info

    monkeypatch.setattr(x402_payment, "_nano_rpc", fake_rpc)
    return node


def _receipt(block_hash=BLOCK_HASH, **extra):
    data = {"tx_hash": block_hash, "network": "nano"}
    data.update(extra)
    return json.dumps(data)


def _verify(receipt, fingerprint=FINGERPRINT):
    return x402_payment._verify_payment(receipt, PRICE, request_fingerprint=fingerprint)


# -- Off unless fully configured --

@pytest.mark.parametrize("missing", ["NANO_RPC", "BOTTUBE_NANO_ADDRESS", "NANO_USD_RATE"])
def test_nano_is_off_when_any_env_var_is_missing(monkeypatch, fake_node, missing):
    monkeypatch.delenv(missing)

    assert x402_payment._nano_config() is None
    assert x402_payment._nano_accept_entry(PRICE, "search") is None
    assert _verify(_receipt()) == (False, "unsupported_network:nano", None)
    assert fake_node.calls == []


@pytest.mark.parametrize("rate", ["0", "-1", "abc", "NaN", "Infinity"])
def test_nano_is_off_for_unusable_rate(monkeypatch, rate):
    monkeypatch.setenv("NANO_USD_RATE", rate)
    assert x402_payment._nano_config() is None


def test_nano_is_off_for_malformed_payee(monkeypatch):
    monkeypatch.setenv("BOTTUBE_NANO_ADDRESS", "0xd10A6AbFED84dDD28F89bB3d836BD20D5da8fEBf")
    assert x402_payment._nano_config() is None


# -- Quote --

def test_quote_rounds_up_to_whole_raw():
    assert x402_payment._nano_quote_raw("0.0001", x402_payment.Decimal("3")) == QUOTE_RAW


def test_quote_is_exact_when_division_is_exact():
    assert x402_payment._nano_quote_raw("0.001", x402_payment.Decimal("0.8")) == 1250 * 10 ** 24


# -- 402 answer --

def _call_paywalled(monkeypatch, headers):
    monkeypatch.setattr(
        x402_payment,
        "request",
        types.SimpleNamespace(headers=headers, method="GET", full_path="/x402/api/search?q=retro"),
    )
    monkeypatch.setattr(x402_payment, "jsonify", lambda body: body)
    monkeypatch.setattr(x402_payment, "g", types.SimpleNamespace())

    @x402_payment.require_payment("search")
    def view():
        return types.SimpleNamespace(headers={})

    return view()


def test_402_answer_lists_nano_beside_usdc(monkeypatch):
    body, status = _call_paywalled(monkeypatch, {})

    assert status == 402
    accepts = body["payment"]["accepts"]
    assert [entry["network"] for entry in accepts] == x402_payment._supported_networks() + ["nano"]
    nano = accepts[-1]
    assert nano["asset"] == "XNO"
    assert nano["amount_raw"] == str(QUOTE_RAW)
    assert nano["recipient"] == PAYEE
    assert all(entry["asset"] == "USDC" for entry in accepts[:-1])


def test_402_answer_unchanged_when_nano_is_off(monkeypatch):
    monkeypatch.delenv("NANO_RPC")
    body, status = _call_paywalled(monkeypatch, {})

    assert status == 402
    assert "accepts" not in body["payment"]
    assert body["payment"]["currency"] == "USDC"


def test_paid_nano_request_reports_xno_currency(monkeypatch, fake_node):
    resp = _call_paywalled(monkeypatch, {"X-PAYMENT": _receipt()})

    assert resp.headers["X-Payment-Verified"] == "true"
    assert resp.headers["X-Payment-Currency"] == "XNO"
    assert resp.headers["X-Payment-Network"] == "nano"


# -- Verification --

def test_valid_nano_payment_is_accepted(fake_node):
    verified, reason, payment = _verify(_receipt(block_hash=BLOCK_HASH.lower(), recipient=PAYEE))

    assert (verified, reason) == (True, "verified")
    assert payment["tx_hash"] == BLOCK_HASH
    assert payment["network"] == "nano"
    assert payment["currency"] == "XNO"
    assert payment["amount_raw"] == QUOTE_RAW
    assert fake_node.calls == [
        ("http://nano-node.invalid:7076", "block_info", {"hash": BLOCK_HASH, "json_block": "true"})
    ]


def test_caip2_nano_mainnet_receipt_is_the_nano_network(fake_node):
    verified, reason, payment = _verify(_receipt(network="nano:mainnet"))

    assert (verified, reason) == (True, "verified")
    assert payment["network"] == "nano"


@pytest.mark.parametrize("network", ["nano:testnet", "nano:live", "nano:beta"])
def test_other_nano_network_ids_are_refused(fake_node, network):
    assert _verify(_receipt(network=network)) == (False, "unsupported_network:" + network, None)
    assert fake_node.calls == []


def test_legacy_xrb_prefix_matches_payee(fake_node):
    fake_node.info = _block_info(contents={"link_as_account": "xrb_" + PAYEE[5:]})
    assert _verify(_receipt())[0:2] == (True, "verified")


@pytest.mark.parametrize(
    ("overrides", "reason"),
    [
        ({"contents": {"link_as_account": OTHER}}, "recipient_transfer_not_found"),
        ({"amount": str(QUOTE_RAW - 1)}, "insufficient_amount"),
        ({"confirmed": "false"}, "block_not_confirmed"),
        ({"subtype": "receive"}, "block_not_send"),
        ({"contents": None}, "block_contents_missing"),
    ],
)
def test_bad_block_is_refused(fake_node, overrides, reason):
    fake_node.info = _block_info(**overrides)
    assert _verify(_receipt()) == (False, reason, None)


def test_claimed_recipient_mismatch_is_refused_before_rpc(fake_node):
    assert _verify(_receipt(recipient=OTHER)) == (False, "recipient_mismatch", None)
    assert fake_node.calls == []


@pytest.mark.parametrize(
    "block_hash",
    ["", "AB" * 31 + "A", "AB" * 32 + "A", "G" * 64, "0x" + "AB" * 32, "AB" * 16 + " " + "AB" * 16],
)
def test_bad_block_hash_is_refused_before_rpc(fake_node, block_hash):
    assert _verify(_receipt(block_hash=block_hash)) == (False, "invalid_block_hash", None)
    assert fake_node.calls == []


@pytest.mark.parametrize("error", [RuntimeError("Block not found"), TimeoutError("timed out")])
def test_rpc_error_or_timeout_is_refused(fake_node, error):
    fake_node.error = error
    verified, reason, payment = _verify(_receipt())

    assert verified is False
    assert reason.startswith("verification_error:")
    assert payment is None


def test_node_error_body_is_refused(monkeypatch):
    posts = []

    class FakeResponse:
        ok = True

        def json(self):
            return {"error": "Block not found"}

    def fake_post(url, json=None, timeout=None):
        posts.append((url, json, timeout))
        return FakeResponse()

    monkeypatch.setattr(x402_payment.http_requests, "post", fake_post)

    assert _verify(_receipt()) == (False, "verification_error:Block not found", None)
    assert posts == [
        (
            "http://nano-node.invalid:7076",
            {"hash": BLOCK_HASH, "json_block": "true", "action": "block_info"},
            x402_payment.NANO_RPC_TIMEOUT,
        )
    ]


# -- Replay --

def test_reused_block_hash_is_refused(fake_node):
    assert _verify(_receipt())[0:2] == (True, "verified")
    assert _verify(_receipt()) == (False, "payment_already_consumed", None)
    assert _verify(_receipt(), fingerprint="GET:/x402/api/videos") == (
        False,
        "payment_already_consumed",
        None,
    )
    assert len(fake_node.calls) == 1


def test_replay_is_refused_across_hash_case(fake_node):
    assert _verify(_receipt(block_hash=BLOCK_HASH.lower()))[0:2] == (True, "verified")
    assert _verify(_receipt(block_hash=BLOCK_HASH.upper())) == (
        False,
        "payment_already_consumed",
        None,
    )


def test_spent_block_stays_spent_after_a_restart(fake_node):
    assert _verify(_receipt())[0:2] == (True, "verified")
    # A restart or another worker: the in-process set is empty, the durable
    # replay store still holds the block hash.
    x402_payment._nano_used_hashes.clear()
    assert _verify(_receipt(), fingerprint="GET:/x402/api/videos") == (
        False,
        "payment_already_consumed",
        None,
    )


def test_replay_store_failure_refuses_and_releases_the_hash(monkeypatch, tmp_path, fake_node):
    monkeypatch.setattr(
        x402_payment, "_REPLAY_DB_PATH", tmp_path / "missing-dir" / "x402.db"
    )
    assert _verify(_receipt()) == (False, "replay_store_unavailable", None)
    assert BLOCK_HASH.upper() not in x402_payment._nano_used_hashes


def test_failed_verification_does_not_burn_the_hash(fake_node):
    fake_node.info = _block_info(confirmed="false")
    assert _verify(_receipt()) == (False, "block_not_confirmed", None)

    fake_node.info = _block_info()
    assert _verify(_receipt())[0:2] == (True, "verified")
