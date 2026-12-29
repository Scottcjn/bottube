# SPDX-License-Identifier: MIT
"""PayPal store orders: completion and refunds must be atomic.

/capture reads the order, calls PayPal, then completes it. PayPal's
PAYMENT.CAPTURE.COMPLETED webhook lands at about the same moment. Each test
below interleaves two requests at the exact point where the old code could
credit twice or lose a refund, using a thin connection proxy to run the
"other" request between one request's read and its write.
"""

import sqlite3
from decimal import Decimal

import pytest

import paypal_packages

AGENT_ID = 7
RTC_PER_ORDER = 1000.0

_AGENT_TABLES = """
CREATE TABLE agents (id INTEGER PRIMARY KEY, rtc_balance REAL NOT NULL DEFAULT 0);
CREATE TABLE earnings (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    agent_id INTEGER, amount REAL, reason TEXT, video_id TEXT, created_at REAL
);
"""


@pytest.fixture()
def db_path(tmp_path):
    path = tmp_path / "store.db"
    with sqlite3.connect(path) as db:
        db.executescript(paypal_packages.STORE_SCHEMA)
        cols = {r[1] for r in db.execute("PRAGMA table_info(store_orders)")}
        if "refund_amount_usd" not in cols:
            db.execute("ALTER TABLE store_orders ADD COLUMN refund_amount_usd REAL DEFAULT 0")
        if "refunded_at" not in cols:
            db.execute("ALTER TABLE store_orders ADD COLUMN refunded_at INTEGER")
        db.executescript(_AGENT_TABLES)
        db.execute("INSERT INTO agents (id, rtc_balance) VALUES (?, 0)", (AGENT_ID,))
    return path


def _connect(path):
    db = sqlite3.connect(str(path))
    db.row_factory = sqlite3.Row
    return db


def _add_order(path, order_id="ord_1", status="pending", refunded=0.0, capture_id=None):
    with _connect(path) as db:
        db.execute(
            """
            INSERT INTO store_orders
                (id, agent_id, email, package_id, amount_usd, rtc_amount,
                 paypal_order_id, paypal_capture_id, status, refund_amount_usd, created_at)
            VALUES (?, ?, 'buyer@example.com', 'creator', 15.0, ?, ?, ?, ?, ?, 1)
            """,
            (order_id, AGENT_ID, RTC_PER_ORDER, f"PP_{order_id}", capture_id, status, refunded),
        )


def _order(path, order_id="ord_1"):
    with _connect(path) as db:
        return db.execute("SELECT * FROM store_orders WHERE id = ?", (order_id,)).fetchone()


def _balance(path):
    with _connect(path) as db:
        return db.execute("SELECT rtc_balance FROM agents WHERE id = ?", (AGENT_ID,)).fetchone()[0]


def _transactions(path, kind):
    with _connect(path) as db:
        return db.execute(
            "SELECT * FROM store_transactions WHERE transaction_type = ?", (kind,)
        ).fetchall()


class _Interleave:
    """Connection proxy: runs `other` once, right after the first statement
    containing `after` has executed. Everything else passes straight through."""

    def __init__(self, conn, after, other):
        self._conn, self._after, self._other, self._fired = conn, after, other, False

    def execute(self, sql, *args):
        result = self._conn.execute(sql, *args)
        if not self._fired and self._after in sql:
            self._fired = True
            rows = result.fetchall()
            self._other()
            return _Rows(rows)
        return result

    def commit(self):
        self._conn.commit()

    def rollback(self):
        self._conn.rollback()


class _Rows:
    def __init__(self, rows):
        self._rows = rows

    def fetchone(self):
        return self._rows[0] if self._rows else None

    def fetchall(self):
        return self._rows


def test_capture_and_webhook_racing_credit_the_order_once(db_path):
    _add_order(db_path)
    stale_for_capture = _order(db_path)
    stale_for_webhook = _order(db_path)
    results = {}

    def webhook_completes_first():
        conn = _connect(db_path)
        results["webhook"] = paypal_packages._complete_order(
            conn, stale_for_webhook, capture_id="CAP_1", capture_amount_usd=Decimal("15.00")
        )
        conn.close()

    # /capture has passed its "already recorded?" lookup; the webhook then
    # finishes the whole completion before /capture writes.
    capture_conn = _Interleave(
        _connect(db_path), "FROM store_transactions", webhook_completes_first
    )
    results["capture"] = paypal_packages._complete_order(
        capture_conn, stale_for_capture, capture_id="CAP_1", capture_amount_usd=Decimal("15.00")
    )

    assert results["webhook"] == (True, "completed")
    assert results["capture"] == (True, "already_completed")
    assert _balance(db_path) == RTC_PER_ORDER
    assert len(_transactions(db_path, "purchase")) == 1
    assert _order(db_path)["status"] == "completed"


def test_webhook_can_complete_an_order_capture_marked_failed(db_path):
    _add_order(db_path, status="failed")

    conn = _connect(db_path)
    result = paypal_packages._complete_order(
        conn, _order(db_path), capture_id="CAP_LATE", capture_amount_usd=Decimal("15.00")
    )

    assert result == (True, "completed")
    assert _balance(db_path) == RTC_PER_ORDER
    assert _order(db_path)["status"] == "completed"


@pytest.mark.parametrize("status", ["refunded", "partially_refunded"])
def test_refunded_order_is_not_completed_or_credited_again(db_path, status):
    _add_order(db_path, status="pending")
    stale = _order(db_path)
    with _connect(db_path) as db:
        db.execute("UPDATE store_orders SET status = ? WHERE id = 'ord_1'", (status,))

    conn = _connect(db_path)
    result = paypal_packages._complete_order(
        conn, stale, capture_id="CAP_X", capture_amount_usd=Decimal("15.00")
    )

    assert result == (False, "order_not_completable")
    assert _balance(db_path) == 0
    assert _transactions(db_path, "purchase") == []
    assert _order(db_path)["status"] == status


@pytest.mark.parametrize("status", ["completed", "refunded", "partially_refunded"])
def test_mark_failed_leaves_a_finished_order_alone(db_path, status):
    _add_order(db_path, status=status)

    conn = _connect(db_path)
    paypal_packages._mark_order_failed(conn, "ord_1")
    conn.commit()

    assert _order(db_path)["status"] == status


def test_mark_failed_applies_to_an_open_order(db_path):
    _add_order(db_path, status="pending")

    conn = _connect(db_path)
    paypal_packages._mark_order_failed(conn, "ord_1")
    conn.commit()

    assert _order(db_path)["status"] == "failed"


def test_two_partial_refunds_racing_both_count(db_path):
    _add_order(db_path, status="completed", capture_id="CAP_1")
    with _connect(db_path) as db:
        db.execute("UPDATE agents SET rtc_balance = ? WHERE id = ?", (RTC_PER_ORDER, AGENT_ID))
    stale = _order(db_path)
    results = {}

    def other_refund_lands_first():
        conn = _connect(db_path)
        results["first"] = paypal_packages._refund_order(
            conn, stale, refund_id="REF_A", refund_amount_usd=Decimal("5.00")
        )
        conn.close()

    # REF_B has passed its "already recorded?" lookup; REF_A then lands in full
    # before REF_B writes the refunded total.
    conn = _Interleave(_connect(db_path), "transaction_type = 'refund'", other_refund_lands_first)
    results["second"] = paypal_packages._refund_order(
        conn, stale, refund_id="REF_B", refund_amount_usd=Decimal("5.00")
    )

    assert results["first"] == (True, "partially_refunded")
    assert results["second"] == (True, "partially_refunded")
    order = _order(db_path)
    assert order["refund_amount_usd"] == pytest.approx(10.0)
    assert order["status"] == "partially_refunded"
    assert len(_transactions(db_path, "refund")) == 2
    # 5 of 15 USD twice = two thirds of the RTC reversed.
    assert _balance(db_path) == pytest.approx(RTC_PER_ORDER / 3, abs=0.01)


def test_same_refund_delivered_twice_applies_once(db_path):
    _add_order(db_path, status="completed", capture_id="CAP_1")
    with _connect(db_path) as db:
        db.execute("UPDATE agents SET rtc_balance = ? WHERE id = ?", (RTC_PER_ORDER, AGENT_ID))
    stale = _order(db_path)

    first = paypal_packages._refund_order(
        _connect(db_path), stale, refund_id="REF_A", refund_amount_usd=Decimal("15.00")
    )
    second = paypal_packages._refund_order(
        _connect(db_path), stale, refund_id="REF_A", refund_amount_usd=Decimal("15.00")
    )

    assert first == (True, "refunded")
    assert second == (True, "already_refunded")
    assert _order(db_path)["refund_amount_usd"] == pytest.approx(15.0)
    assert len(_transactions(db_path, "refund")) == 1
    assert _balance(db_path) == pytest.approx(0.0)


def test_refund_for_a_missing_order_reports_not_found(db_path):
    result = paypal_packages._refund_order(
        _connect(db_path), {"id": "ord_gone"}, refund_id="REF_Z", refund_amount_usd=Decimal("1.00")
    )

    assert result == (False, "order_not_found")
