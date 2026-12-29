# SPDX-License-Identifier: MIT
"""A Pi payment id must name exactly one payment, at Pi and in our own table.

The id is used twice: in the Pi API URL and as the primary key of pi_payments.
These tests pin that both uses always refer to the same payment, and that one
Pi transaction can settle only one payment.
"""

import sqlite3

import pytest
from flask import Flask

import pi_payments

TXID = "a" * 64


class _Ok:
    status_code = 200
    text = "ok"


def _pi_record(identifier=None, txid="", completed=False):
    record = {
        "metadata": {"product": "test_payment"},
        "amount": 0.1,
        "user_uid": "pi-user-1",
        "status": {"developer_completed": completed},
    }
    if identifier is not None:
        record["identifier"] = identifier
    if txid:
        record["transaction"] = {"txid": txid, "verified": True}
    return record


@pytest.fixture()
def pi(tmp_path, monkeypatch):
    db_path = tmp_path / "pi-payments.db"
    pi_payments.init_pi_payment_tables(str(db_path))
    monkeypatch.setattr(pi_payments, "PI_API_KEY", "test-key")
    monkeypatch.setattr(pi_payments, "_db_path", lambda: str(db_path))
    lookups, posts = [], []
    records = {}

    def get_payment(payment_id):
        lookups.append(payment_id)
        return records[payment_id]

    def post(url, **_kwargs):
        posts.append(url)
        return _Ok()

    monkeypatch.setattr(pi_payments, "_pi_get_payment", get_payment)
    monkeypatch.setattr(pi_payments.requests, "post", post)
    app = Flask(__name__)
    app.register_blueprint(pi_payments.pi_pay_bp)

    class Ctx:
        client = app.test_client()

        @staticmethod
        def rows():
            with sqlite3.connect(db_path) as db:
                return db.execute(
                    "SELECT payment_id, status, granted FROM pi_payments ORDER BY payment_id"
                ).fetchall()

    Ctx.records, Ctx.lookups, Ctx.posts = records, lookups, posts
    return Ctx


BAD_IDS = [
    "payment-1#2",
    "payment-1?x=2",
    "payment-1/",
    "../payments/payment-1",
    "payment-1%232",
    "payment 1",
    "p" * 129,
]


@pytest.mark.parametrize("bad_id", BAD_IDS)
def test_complete_refuses_a_malformed_payment_id_before_asking_pi(pi, bad_id):
    resp = pi.client.post("/pi/complete", json={"payment_id": bad_id, "txid": TXID})

    assert resp.status_code == 400
    assert pi.lookups == [] and pi.posts == []
    assert pi.rows() == []


@pytest.mark.parametrize("bad_txid", ["tx#1", "tx/1", "tx 1", "t" * 129])
def test_complete_refuses_a_malformed_txid_before_asking_pi(pi, bad_txid):
    resp = pi.client.post("/pi/complete", json={"payment_id": "payment-1", "txid": bad_txid})

    assert resp.status_code == 400
    assert pi.lookups == [] and pi.posts == []


@pytest.mark.parametrize("bad_id", BAD_IDS)
def test_approve_refuses_a_malformed_payment_id_before_asking_pi(pi, bad_id):
    resp = pi.client.post("/pi/approve", json={"payment_id": bad_id})

    assert resp.status_code == 400
    assert pi.lookups == [] and pi.posts == []


@pytest.mark.parametrize("bad_id", ["payment-1#2", "payment-1?x=2", 7, ["payment-1"]])
def test_regen_refuses_a_malformed_payment_id(pi, bad_id):
    resp = pi.client.post("/pi/regen", json={"payment_id": bad_id})

    assert resp.status_code == 400


def test_complete_refuses_a_record_for_a_different_payment(pi):
    pi.records["payment-2"] = _pi_record(identifier="payment-1", txid=TXID, completed=True)

    resp = pi.client.post("/pi/complete", json={"payment_id": "payment-2", "txid": TXID})

    assert resp.status_code == 400
    assert "different payment" in resp.get_json()["error"]
    assert pi.rows() == [] and pi.posts == []


def test_approve_refuses_a_record_for_a_different_payment(pi):
    pi.records["payment-2"] = _pi_record(identifier="payment-1")

    resp = pi.client.post("/pi/approve", json={"payment_id": "payment-2"})

    assert resp.status_code == 400
    assert pi.rows() == [] and pi.posts == []


def test_one_pi_transaction_settles_only_one_payment(pi):
    pi.records["payment-1"] = _pi_record(identifier="payment-1", txid=TXID, completed=True)
    # A second id whose Pi record reports the very same, already settled, transaction.
    pi.records["payment-2"] = _pi_record(txid=TXID, completed=True)

    first = pi.client.post("/pi/complete", json={"payment_id": "payment-1", "txid": TXID})
    second = pi.client.post("/pi/complete", json={"payment_id": "payment-2", "txid": TXID})

    assert first.status_code == 200 and first.get_json()["status"] == "completed"
    assert second.status_code == 409
    assert pi.rows() == [("payment-1", "completed", 1)]


def test_completing_the_same_payment_again_is_a_duplicate_not_a_conflict(pi):
    pi.records["payment-1"] = _pi_record(identifier="payment-1", txid=TXID, completed=True)
    body = {"payment_id": "payment-1", "txid": TXID}

    first = pi.client.post("/pi/complete", json=body)
    again = pi.client.post("/pi/complete", json=body)

    assert first.status_code == 200
    assert again.status_code == 200 and again.get_json().get("duplicate") is True
    assert pi.rows() == [("payment-1", "completed", 1)]


def test_a_claimed_txid_on_an_unfinished_payment_does_not_block_the_real_one(pi, monkeypatch):
    # Someone posts another payment with the victim's txid as a browser hint; Pi
    # has no transaction for it and refuses to complete it.
    pi.records["payment-x"] = _pi_record(identifier="payment-x")

    class _Refused:
        status_code = 400
        text = "no transaction"

    monkeypatch.setattr(pi_payments.requests, "post", lambda *_a, **_k: _Refused())
    squat = pi.client.post("/pi/complete", json={"payment_id": "payment-x", "txid": TXID})
    assert squat.status_code >= 400

    pi.records["payment-1"] = _pi_record(identifier="payment-1", txid=TXID, completed=True)
    real = pi.client.post("/pi/complete", json={"payment_id": "payment-1", "txid": TXID})

    assert real.status_code == 200 and real.get_json()["status"] == "completed"
