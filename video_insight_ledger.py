# SPDX-License-Identifier: Apache-2.0
"""SQLite ledger recovery for Video Insight, with no Flask dependency."""
import sqlite3
import threading
import time

MICRO_RTC = 1_000_000
STALE_PENDING_SECONDS = 180
RECOVERY_BATCH = 50
MAX_RETRY_INTERVAL_SECONDS = 60 * 60
ESCROW_ACCOUNT = "video_insight_escrow"
REVENUE_ACCOUNT = "video_insight_revenue"

REFUNDED_NOW = "refunded_now"
ALREADY_REFUNDED = "already_refunded"
REFUND_PENDING = "refund_pending"

_recovery_lock = threading.Lock()


def connect(db_path):
    conn = sqlite3.connect(str(db_path), timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout=30000")
    return conn


def safe_log(event, op_id=None, exc=None):
    # Exception strings can contain credentials, URLs, or other secrets.
    klass = type(exc).__name__ if exc is not None else "none"
    print(
        f"[video-insight] event={event} op_id={op_id or 'none'} "
        f"error_class={klass}",
        flush=True,
    )


def _begin(conn):
    conn.execute("BEGIN IMMEDIATE")


def _retry_interval(attempts):
    attempts = max(1, int(attempts or 0))
    return min(60 * (2 ** (attempts - 1)), MAX_RETRY_INTERVAL_SECONDS)


def _record_refund_failure(db_path, op_id, error_code, attempted_at):
    """Persist a failed attempt without hiding or terminalizing the operation."""
    conn = None
    try:
        conn = connect(db_path)
        _begin(conn)
        changed = conn.execute(
            "UPDATE video_insight_ops "
            "SET status='refund_pending', updated_at=?, error=?, "
            "refund_attempts=refund_attempts+1, last_attempt_at=? "
            "WHERE id=? AND status IN ('pending','refund_pending')",
            (attempted_at, str(error_code)[:80], attempted_at, op_id),
        )
        conn.commit()
        return changed.rowcount == 1
    except sqlite3.Error as exc:
        if conn is not None:
            conn.rollback()
        safe_log("record_refund_failure_failed", op_id, exc)
        return False
    finally:
        if conn is not None:
            conn.close()


def _durable_refund_outcome(db_path, op_id):
    conn = None
    try:
        conn = connect(db_path)
        row = conn.execute(
            "SELECT status FROM video_insight_ops WHERE id=?", (op_id,)
        ).fetchone()
        if row is None or row["status"] == "refunded":
            return ALREADY_REFUNDED
    except sqlite3.Error as exc:
        safe_log("refund_status_read_failed", op_id, exc)
    finally:
        if conn is not None:
            conn.close()
    return REFUND_PENDING


def refund_op(db_path, op_id, now=None, error_code="refund_failed"):
    """Reverse escrow exactly once and report the durable refund outcome."""
    attempted_at = time.time() if now is None else float(now)
    conn = None
    try:
        conn = connect(db_path)
        _begin(conn)
        op = conn.execute(
            "SELECT agent_id,price_rtc,status FROM video_insight_ops WHERE id=?",
            (op_id,),
        ).fetchone()
        if op is None or op["status"] == "refunded":
            conn.rollback()
            return ALREADY_REFUNDED
        if op["status"] not in ("pending", "refund_pending"):
            conn.rollback()
            return REFUND_PENDING
        changed = conn.execute(
            "UPDATE video_insight_ops SET status='refunded',updated_at=?,error=NULL,"
            "refund_attempts=refund_attempts+1,last_attempt_at=? "
            "WHERE id=? AND status IN ('pending','refund_pending')",
            (attempted_at, attempted_at, op_id),
        )
        if changed.rowcount != 1:
            raise sqlite3.IntegrityError("refund transition lost")
        debit = conn.execute(
            "UPDATE system_accounts SET balance_micrortc=balance_micrortc-? "
            "WHERE name=? AND balance_micrortc>=?",
            (op["price_rtc"], ESCROW_ACCOUNT, op["price_rtc"]),
        )
        credit = conn.execute(
            "UPDATE agents SET rtc_balance=ROUND(rtc_balance+?,6) WHERE id=?",
            (op["price_rtc"] / MICRO_RTC, op["agent_id"]),
        )
        if debit.rowcount != 1 or credit.rowcount != 1:
            raise sqlite3.IntegrityError("refund transfer failed")
        conn.commit()
        return REFUNDED_NOW
    except sqlite3.Error as exc:
        if conn is not None:
            conn.rollback()
        safe_log("refund_failed", op_id, exc)
    finally:
        if conn is not None:
            conn.close()

    _record_refund_failure(db_path, op_id, error_code, attempted_at)
    return _durable_refund_outcome(db_path, op_id)


def _eligible_rows(db_path, now, limit):
    cutoff = now - STALE_PENDING_SECONDS
    conn = connect(db_path)
    try:
        candidates = conn.execute(
            "SELECT id,status,refund_attempts,last_attempt_at,created_at "
            "FROM video_insight_ops WHERE "
            "(status='pending' AND created_at<=?) OR status='refund_pending' "
            "ORDER BY CASE status WHEN 'refund_pending' THEN 0 ELSE 1 END,"
            "created_at,id",
            (cutoff,),
        )
        rows = []
        for row in candidates:
            if row["status"] == "refund_pending":
                last = row["last_attempt_at"]
                if last is not None and last + _retry_interval(row["refund_attempts"]) > now:
                    continue
            rows.append(row)
            if len(rows) >= limit:
                break
        return rows
    finally:
        conn.close()


def recover_batch(db_path, now=None, limit=RECOVERY_BATCH):
    """Attempt one bounded batch and return the number of eligible rows handled."""
    current = time.time() if now is None else float(now)
    bounded_limit = min(max(int(limit), 0), RECOVERY_BATCH)
    if bounded_limit == 0:
        return 0
    try:
        rows = _eligible_rows(db_path, current, bounded_limit)
    except sqlite3.Error as exc:
        safe_log("recovery_scan_failed", exc=exc)
        return 0
    for row in rows:
        reason = "stale_pending" if row["status"] == "pending" else "refund_retry"
        refund_op(db_path, row["id"], now=current, error_code=reason)
    return len(rows)


def recover_until_idle(db_path, now=None, batch_size=RECOVERY_BATCH):
    """Serialize and drain successive batches until no eligible row remains."""
    handled = 0
    with _recovery_lock:
        while True:
            count = recover_batch(db_path, now=now, limit=batch_size)
            handled += count
            if count == 0:
                return handled
