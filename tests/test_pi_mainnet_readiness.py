# SPDX-License-Identifier: MIT
"""PiTube mainnet readiness: one sandbox flag, testnet-only UI gated on it, and a
/pi/complete that verifies Pi's payment record and never strands a paid payment.

Pi field names follow pi-apps/pi-platform-docs platform_API.md (PaymentDTO) and
pi-apps/pi-nodejs (NetworkPassphrase "Pi Network" | "Pi Testnet", Direction
"user_to_app" | "app_to_user"). No test talks to api.minepi.com.
"""

import sqlite3
import time

import pytest
from flask import Flask

import pi_payments as pp


# --------------------------------------------------------------------------- #
# Frontend: the sandbox flag and the testnet-only UI follow PI_SANDBOX
# --------------------------------------------------------------------------- #

TESTNET_ONLY_MARKERS = (
    'id="pi-test-payment"',            # 0.1 Test Pi diagnostic button
    'id="pi-devgen"',                  # DEV: generate without paying
    "/pi/testgen",                     # ?tg= no-pay script
    "[?&]tg=",
    "pi_sandbox=1",                    # URL override of the SDK environment
    "Developer Portal",
    "Test Pi",
    "tester access",
    "test user",
)


def _get_pi_page(client, monkeypatch, sandbox):
    monkeypatch.setattr(pp, "PI_SANDBOX", sandbox)
    resp = client.get("/pi", base_url="https://pitube.ai")
    assert resp.status_code == 200
    return resp.get_data(as_text=True)


def test_pi_page_sandbox_flag_true_on_testnet(client, monkeypatch):
    html = _get_pi_page(client, monkeypatch, True)
    # pi_home.html + base.html (Pi host) both render the flag; both must agree.
    assert html.count("window.PI_SANDBOX = true;") == 2
    assert "window.PI_SANDBOX = false;" not in html


def test_pi_page_sandbox_flag_false_on_mainnet(client, monkeypatch):
    html = _get_pi_page(client, monkeypatch, False)
    assert html.count("window.PI_SANDBOX = false;") == 2
    assert "window.PI_SANDBOX = true;" not in html
    assert "var _SANDBOX = false;" in html
    assert "var _PAY_SANDBOX = false;" in html


def test_testnet_ui_present_on_testnet(client, monkeypatch):
    html = _get_pi_page(client, monkeypatch, True)
    for marker in TESTNET_ONLY_MARKERS:
        assert marker in html, marker


def test_testnet_ui_absent_on_mainnet(client, monkeypatch):
    html = _get_pi_page(client, monkeypatch, False)
    for marker in TESTNET_ONLY_MARKERS:
        assert marker not in html, marker


def test_testgen_route_closed_on_mainnet_even_with_key(monkeypatch):
    app = Flask(__name__)
    app.register_blueprint(pp.pi_pay_bp)
    c = app.test_client()
    monkeypatch.setenv("PI_TEST_GEN_KEY", "dev-key")
    monkeypatch.setattr(pp, "PI_SANDBOX", False)
    r = c.post("/pi/testgen", json={"key": "dev-key", "product": "x", "prompt": "p"})
    assert r.status_code == 403
    assert not pp.pi_test_gen_key_matches("dev-key")
    # Testnet: the key still works (auth passes, then product validation answers).
    monkeypatch.setattr(pp, "PI_SANDBOX", True)
    assert pp.pi_test_gen_key_matches("dev-key")
    assert not pp.pi_test_gen_key_matches("wrong")
    assert not pp.pi_test_gen_key_matches(None)
    r = c.post("/pi/testgen", json={"key": "dev-key", "product": "nope", "prompt": "p"})
    assert r.status_code == 400


# --------------------------------------------------------------------------- #
# /pi/complete hardening
# --------------------------------------------------------------------------- #

class R:
    def __init__(self, code=200, text="ok"):
        self.status_code, self.text = code, text


@pytest.fixture
def pay(tmp_path, monkeypatch):
    db = tmp_path / "pi.db"
    pp.init_pi_payment_tables(str(db))
    monkeypatch.setattr(pp, "PI_API_KEY", "k")
    monkeypatch.setattr(pp, "_db_path", lambda: str(db))
    monkeypatch.setenv("PI_USD_RATE", "0.09")
    app = Flask(__name__)
    app.register_blueprint(pp.pi_pay_bp)
    return app.test_client(), db


def _row(db, pid, cols="status, granted"):
    with sqlite3.connect(db) as c:
        return c.execute(f"SELECT {cols} FROM pi_payments WHERE payment_id=?", (pid,)).fetchone()


def _credits(db, pid):
    with sqlite3.connect(db) as c:
        return c.execute("SELECT count(*) FROM pi_regen_credits WHERE payment_id=?", (pid,)).fetchone()[0]


def _no_pi_post(*_a, **_k):
    pytest.fail("must not call Pi /approve or /complete")


TP = {"amount": 0.1, "user_uid": "u1", "metadata": {"product": "test_payment"},
      "direction": "user_to_app", "network": "Pi Testnet",
      "status": {"developer_approved": True, "transaction_verified": True,
                 "developer_completed": False, "cancelled": False, "user_cancelled": False},
      "transaction": {"txid": "tx", "verified": True, "_link": "x"}}


def _tp(**over):
    p = dict(TP)
    p.update(over)
    return p


def test_txid_mismatch_refused_without_calling_pi(pay, monkeypatch):
    c, db = pay
    monkeypatch.setattr(pp, "_pi_get_payment", lambda _i: _tp())
    monkeypatch.setattr(pp.requests, "post", _no_pi_post)
    r = c.post("/pi/complete", json={"payment_id": "p", "txid": "FORGED"})
    assert r.status_code == 400
    assert "txid" in r.get_json()["error"]
    assert _row(db, "p") is None


def test_amount_must_match_stored_amount(pay, monkeypatch):
    c, db = pay
    with sqlite3.connect(db) as k:
        k.execute("INSERT INTO pi_payments (payment_id,pi_uid,product,amount_pi,status,created_at,updated_at)"
                  " VALUES ('p','u1','test_payment',0.1,'approved',?,?)", (time.time(), time.time()))
    monkeypatch.setattr(pp, "_pi_get_payment", lambda _i: _tp(amount=0.2))
    monkeypatch.setattr(pp.requests, "post", _no_pi_post)
    r = c.post("/pi/complete", json={"payment_id": "p", "txid": "tx"})
    assert r.status_code == 400
    assert "amount mismatch" in r.get_json()["error"]
    assert _row(db, "p") == ("approved", 0)


@pytest.mark.parametrize("flag", ["cancelled", "user_cancelled"])
def test_cancelled_payment_refused_on_approve_and_complete(pay, monkeypatch, flag):
    c, db = pay
    st = dict(TP["status"], **{flag: True})
    monkeypatch.setattr(pp, "_pi_get_payment", lambda _i: _tp(status=st))
    monkeypatch.setattr(pp.requests, "post", _no_pi_post)
    assert c.post("/pi/approve", json={"payment_id": "p"}).status_code == 400
    assert c.post("/pi/complete", json={"payment_id": "p", "txid": "tx"}).status_code == 400


def test_app_to_user_payment_refused(pay, monkeypatch):
    c, db = pay
    monkeypatch.setattr(pp, "_pi_get_payment", lambda _i: _tp(direction="app_to_user"))
    monkeypatch.setattr(pp.requests, "post", _no_pi_post)
    assert c.post("/pi/approve", json={"payment_id": "p"}).status_code == 400
    assert c.post("/pi/complete", json={"payment_id": "p", "txid": "tx"}).status_code == 400


def test_mainnet_backend_refuses_testnet_payment(pay, monkeypatch):
    c, db = pay
    monkeypatch.setattr(pp, "PI_SANDBOX", False)
    monkeypatch.setattr(pp, "_pi_get_payment", lambda _i: _tp(network="Pi Testnet"))
    monkeypatch.setattr(pp.requests, "post", _no_pi_post)
    assert c.post("/pi/approve", json={"payment_id": "p"}).status_code == 400
    assert c.post("/pi/complete", json={"payment_id": "p", "txid": "tx"}).status_code == 400


def test_happy_path_still_completes_and_grants(pay, monkeypatch):
    c, db = pay
    monkeypatch.setattr(pp, "_pi_get_payment", lambda _i: _tp())
    posted = []
    monkeypatch.setattr(pp.requests, "post", lambda url, **k: posted.append((url, k.get("json"))) or R())
    r = c.post("/pi/complete", json={"payment_id": "p", "txid": "tx"})
    assert r.status_code == 200 and r.get_json()["status"] == "completed"
    assert posted == [(f"{pp.PI_API_BASE}/payments/p/complete", {"txid": "tx"})]
    assert _row(db, "p", "status, granted, txid") == ("completed", 1, "tx")


def test_pi_already_completed_is_granted_without_reposting(pay, monkeypatch):
    c, db = pay
    st = dict(TP["status"], developer_completed=True)
    monkeypatch.setattr(pp, "_pi_get_payment", lambda _i: _tp(status=st))
    monkeypatch.setattr(pp.requests, "post", _no_pi_post)
    r = c.post("/pi/complete", json={"payment_id": "p", "txid": "tx"})
    assert r.status_code == 200 and _row(db, "p") == ("completed", 1)
    r2 = c.post("/pi/complete", json={"payment_id": "p", "txid": "tx"})
    assert r2.status_code == 200 and r2.get_json().get("duplicate") is True


def test_lost_answer_then_4xx_is_reconciled_by_rereading_pi(pay, monkeypatch):
    c, db = pay
    reads = {"n": 0}

    def get(_i):
        reads["n"] += 1
        return _tp(status=dict(TP["status"], developer_completed=reads["n"] >= 2))

    monkeypatch.setattr(pp, "_pi_get_payment", get)
    monkeypatch.setattr(pp.requests, "post", lambda *a, **k: R(400, "already_completed"))
    assert c.post("/pi/complete", json={"payment_id": "p", "txid": "tx"}).status_code == 200
    assert _row(db, "p") == ("completed", 1)


def test_reports_completed_requires_matching_txid():
    done = _tp(status=dict(TP["status"], developer_completed=True))
    assert pp._pi_reports_completed(done, "tx")
    assert not pp._pi_reports_completed(done, "other")
    assert not pp._pi_reports_completed(_tp(transaction=None,
                                            status=dict(TP["status"], developer_completed=True)), "tx")
    assert not pp._pi_reports_completed(_tp(), "tx")


def test_real_4xx_releases_claim(pay, monkeypatch):
    c, db = pay
    monkeypatch.setattr(pp, "_pi_get_payment", lambda _i: _tp())
    monkeypatch.setattr(pp.requests, "post", lambda *a, **k: R(400, "bad"))
    assert c.post("/pi/complete", json={"payment_id": "p", "txid": "tx"}).status_code == 502
    assert _row(db, "p") == ("approved", 0)


def test_internal_error_releases_claim_and_stale_completing_is_reclaimed(pay, monkeypatch):
    c, db = pay
    monkeypatch.setattr(pp, "_pi_get_payment", lambda _i: _tp())

    def boom(*_a, **_k):
        raise RuntimeError("sqlite said no")

    monkeypatch.setattr(pp.requests, "post", boom)
    assert c.post("/pi/complete", json={"payment_id": "p", "txid": "tx"}).status_code == 500
    assert _row(db, "p") == ("approved", 0)
    # Hard kill mid-flight leaves 'completing' behind; once stale it is re-claimable.
    with sqlite3.connect(db) as k:
        k.execute("UPDATE pi_payments SET status='completing', updated_at=updated_at-999 WHERE payment_id='p'")
    monkeypatch.setattr(pp.requests, "post", lambda *a, **k: R())
    assert c.post("/pi/complete", json={"payment_id": "p", "txid": "tx"}).status_code == 200
    assert _row(db, "p") == ("completed", 1)


def test_fresh_completing_still_answers_202(pay, monkeypatch):
    c, db = pay
    monkeypatch.setattr(pp, "_pi_get_payment", lambda _i: _tp())
    monkeypatch.setattr(pp.requests, "post", _no_pi_post)
    with sqlite3.connect(db) as k:
        k.execute("INSERT INTO pi_payments (payment_id,pi_uid,product,amount_pi,status,created_at,updated_at)"
                  " VALUES ('p','u1','test_payment',0.1,'completing',?,?)", (time.time(), time.time()))
    assert c.post("/pi/complete", json={"payment_id": "p", "txid": "tx"}).status_code == 202


def _video_payment(price, **over):
    p = {"amount": price, "user_uid": "u1", "network": "Pi Network", "direction": "user_to_app",
         "metadata": {"product": "video_wan25", "prompt": "a cat", "duration": 5},
         "status": {"developer_approved": True, "transaction_verified": True,
                    "developer_completed": False, "cancelled": False, "user_cancelled": False},
         "transaction": {"txid": "tx", "verified": True}}
    p.update(over)
    return p


def test_paid_but_unfulfillable_is_settled_at_pi_once_and_said_plainly(pay, monkeypatch):
    c, db = pay
    monkeypatch.setattr(pp, "PI_SANDBOX", False)
    monkeypatch.setattr(pp, "PI_GENERATION_ENABLED", False)   # switched off after approve
    price = pp.pi_price_for("video_wan25", 5)
    state = {"completed": False}
    monkeypatch.setattr(pp, "_pi_get_payment", lambda _i: _video_payment(
        price, status=dict(_video_payment(price)["status"], developer_completed=state["completed"])))
    monkeypatch.setattr(pp, "_find_or_create_agent_for_pi_uid", lambda *a, **k: 7)
    posted = []

    def post(url, **_k):
        posted.append(url)
        state["completed"] = True
        return R()

    monkeypatch.setattr(pp.requests, "post", post)
    r = c.post("/pi/complete", json={"payment_id": "p", "txid": "tx"})
    body = r.get_json()
    assert r.status_code == 200 and body["fulfilled"] is False
    assert "support" not in body["note"].lower() and "do not pay again" in body["note"]
    assert posted == [f"{pp.PI_API_BASE}/payments/p/complete"]
    assert _row(db, "p", "status, granted, generation_status") == ("completed", 0, "unfulfilled")
    # No regen credit: /pi/regen would ignore the product lock.
    assert _credits(db, "p") == 0
    r2 = c.post("/pi/complete", json={"payment_id": "p", "txid": "tx"})
    assert r2.status_code == 200 and r2.get_json()["fulfilled"] is False
    assert len(posted) == 1


def test_unpaid_disabled_product_still_503(pay, monkeypatch):
    c, db = pay
    monkeypatch.setattr(pp, "PI_SANDBOX", False)
    monkeypatch.setattr(pp, "PI_GENERATION_ENABLED", False)
    price = pp.pi_price_for("video_wan25", 5)
    monkeypatch.setattr(pp, "_pi_get_payment", lambda _i: _video_payment(price, transaction=None))
    monkeypatch.setattr(pp.requests, "post", _no_pi_post)
    assert c.post("/pi/complete", json={"payment_id": "p", "txid": "tx"}).status_code == 503


def test_ungranted_row_is_reclaimed_and_message_is_honest(pay, monkeypatch):
    c, db = pay
    price = pp.pi_price_for("video_wan25", 5)
    state = {"completed": False, "queue": ""}
    monkeypatch.setattr(pp, "_enabled_products", lambda: {"video_wan25", "test_payment"})
    monkeypatch.setattr(pp, "_pi_get_payment", lambda _i: _video_payment(
        price, network="Pi Testnet",
        status=dict(_video_payment(price)["status"], developer_completed=state["completed"])))
    monkeypatch.setattr(pp, "_find_or_create_agent_for_pi_uid", lambda *a, **k: 7)

    def queue(conn, *_a, **_k):
        if state["queue"]:
            conn.execute("UPDATE pi_payments SET job_id=?, granted=1, generation_status='queued' "
                         "WHERE payment_id='p'", (state["queue"],))
        return state["queue"], bool(state["queue"])

    monkeypatch.setattr(pp, "_queue_generation", queue)
    posted = []

    def post(url, **_k):
        posted.append(url)
        state["completed"] = True
        return R()

    monkeypatch.setattr(pp.requests, "post", post)
    r = c.post("/pi/complete", json={"payment_id": "p", "txid": "tx"})
    assert r.status_code == 500
    assert "support notified" not in r.get_json()["error"]
    assert r.get_json()["status"] == "completed_ungranted"
    assert _row(db, "p", "status, granted, job_id") == ("completed", 0, "")
    # Retry: the row is re-claimable, Pi already holds it completed, so no re-post.
    state["queue"] = "job-1"
    r2 = c.post("/pi/complete", json={"payment_id": "p", "txid": "tx"})
    assert r2.status_code == 200 and r2.get_json()["job_id"] == "job-1"
    assert len(posted) == 1
    assert _row(db, "p", "status, granted, job_id") == ("completed", 1, "job-1")


# --------------------------------------------------------------------------- #
# Together with #2410: generation is sold on either network
# --------------------------------------------------------------------------- #

@pytest.mark.parametrize("sandbox", [True, False])
def test_generation_is_sold_on_either_network(monkeypatch, sandbox):
    monkeypatch.setattr(pp, "PI_SANDBOX", sandbox)
    monkeypatch.setattr(pp, "PI_GENERATION_ENABLED", True)
    monkeypatch.setenv("FAL_KEY", "x")
    assert {"test_payment", "video_wan25", "audio_sfx"} <= pp._enabled_products()
    monkeypatch.setattr(pp, "PI_GENERATION_ENABLED", False)
    assert pp._enabled_products() == {"test_payment"}


def test_testnet_server_refuses_mainnet_payment_before_it_is_signed(pay, monkeypatch):
    c, db = pay
    monkeypatch.setattr(pp, "PI_SANDBOX", True)
    monkeypatch.setattr(pp, "_pi_get_payment", lambda _i: _tp(network="Pi Network", transaction=None))
    monkeypatch.setattr(pp.requests, "post", _no_pi_post)
    r = c.post("/pi/approve", json={"payment_id": "p"})
    assert r.status_code == 400 and "Testnet" in r.get_json()["error"]
    # Already paid: never strand it, settle it.
    monkeypatch.setattr(pp, "_pi_get_payment", lambda _i: _tp(network="Pi Network"))
    monkeypatch.setattr(pp.requests, "post", lambda *a, **k: R())
    assert c.post("/pi/complete", json={"payment_id": "p", "txid": "tx"}).status_code == 200


@pytest.mark.parametrize("pi_took_it", [True, False])
def test_timeout_on_complete_rereads_pi(pay, monkeypatch, pi_took_it):
    """The SDK stops calling once Pi has the payment completed, so a lost answer must
    be settled in the same request."""
    c, db = pay
    state = {"completed": False}

    def post(*_a, **_k):
        state["completed"] = pi_took_it
        raise pp.requests.Timeout("answer lost")

    monkeypatch.setattr(pp, "_pi_get_payment", lambda _i: _tp(
        status=dict(TP["status"], developer_completed=state["completed"])))
    monkeypatch.setattr(pp.requests, "post", post)
    r = c.post("/pi/complete", json={"payment_id": "p", "txid": "tx"})
    if pi_took_it:
        assert r.status_code == 200 and _row(db, "p") == ("completed", 1)
    else:
        assert r.status_code == 502 and "do not pay again" in r.get_json()["error"]
        assert _row(db, "p") == ("approved", 0)


@pytest.mark.parametrize("why", ["product removed", "row lost, price moved"])
def test_paid_payment_is_settled_even_when_we_cannot_match_it(pay, monkeypatch, why):
    c, db = pay
    monkeypatch.setattr(pp, "PI_GENERATION_ENABLED", True)     # the model itself is on sale
    monkeypatch.setenv("FAL_KEY", "x")
    price = pp.pi_price_for("video_wan25", 5)
    if why == "product removed":
        with sqlite3.connect(db) as k:
            k.execute("INSERT INTO pi_payments (payment_id,pi_uid,product,amount_pi,status,created_at,updated_at)"
                      " VALUES ('p','u1','video_wan25',?,'approved',?,?)", (price, time.time(), time.time()))
        monkeypatch.delitem(pp.PI_PRODUCTS, "video_wan25")
    else:
        price += 1
    monkeypatch.setattr(pp, "_pi_get_payment", lambda _i: _video_payment(price, transaction=None))
    monkeypatch.setattr(pp.requests, "post", _no_pi_post)
    assert c.post("/pi/complete", json={"payment_id": "p", "txid": "tx"}).status_code == 400   # not paid
    monkeypatch.setattr(pp, "_pi_get_payment", lambda _i: _video_payment(price))
    posted = []
    monkeypatch.setattr(pp.requests, "post", lambda url, **k: posted.append(url) or R())
    r = c.post("/pi/complete", json={"payment_id": "p", "txid": "tx"})
    assert r.status_code == 200 and r.get_json()["fulfilled"] is False
    assert len(posted) == 1
    assert _row(db, "p", "status, granted, generation_status") == ("completed", 0, "unfulfilled")


def test_late_approve_does_not_rewind_a_completed_payment(pay, monkeypatch):
    c, db = pay
    monkeypatch.setattr(pp, "_pi_get_payment", lambda _i: _tp())
    monkeypatch.setattr(pp.requests, "post", lambda *a, **k: R())
    assert c.post("/pi/complete", json={"payment_id": "p", "txid": "tx"}).status_code == 200
    assert c.post("/pi/approve", json={"payment_id": "p"}).status_code == 200
    assert _row(db, "p") == ("completed", 1)
