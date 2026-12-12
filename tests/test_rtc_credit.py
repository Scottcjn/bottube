# SPDX-License-Identifier: MIT
"""
Hard unit tests for rtc_credit.py — the shared money primitive.

This is the one function that moves RTC onto a balance, so it is tested harder
than the paths that call it:

  * happy path credits the exact amount + writes ONE ledger row + ONE earnings row
  * double-credit prevention: same (source, external_ref) twice => credited once
  * different external_ref (same source) => two independent credits
  * different source (same external_ref) => two independent credits
  * negative / zero / rounds-to-zero / NaN / Inf / non-numeric => ValueError, NO write
  * empty source / empty external_ref => ValueError
  * unknown agent => ValueError, NO write (no orphan ledger row)
  * commit=False defers the write; caller rollback undoes the credit atomically
  * CONCURRENCY: many threads racing the SAME key credit EXACTLY once
  * CONCURRENCY: many threads on DISTINCT keys all credit (no lost updates)

Run:  python3 test_rtc_credit.py   (or: python3 -m pytest test_rtc_credit.py -q)
"""

import os
import sqlite3
import tempfile
import threading
import unittest

import rtc_credit
from rtc_credit import credit_rtc, init_rtc_credit_table, CreditResult


class RtcCreditBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
        self.tmp.close()
        self.db_path = self.tmp.name
        conn = sqlite3.connect(self.db_path)
        conn.executescript(
            """
            CREATE TABLE agents (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                agent_name TEXT, rtc_balance REAL DEFAULT 0.0
            );
            CREATE TABLE earnings (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                agent_id INTEGER, amount REAL, reason TEXT,
                video_id TEXT, created_at REAL
            );
            INSERT INTO agents (id, agent_name, rtc_balance) VALUES (1, 'buyer', 0.0);
            INSERT INTO agents (id, agent_name, rtc_balance) VALUES (2, 'buyer2', 0.0);
            """
        )
        conn.commit()
        conn.close()
        init_rtc_credit_table(self.db_path)

    def tearDown(self):
        try:
            os.unlink(self.db_path)
        except OSError:
            pass

    # helpers -----------------------------------------------------------------
    def _conn(self):
        c = sqlite3.connect(self.db_path, timeout=30)
        c.execute("PRAGMA busy_timeout=30000")
        return c

    def _balance(self, agent_id=1):
        c = self._conn()
        bal = c.execute("SELECT rtc_balance FROM agents WHERE id=?", (agent_id,)).fetchone()[0]
        c.close()
        return bal

    def _ledger_count(self):
        c = self._conn()
        n = c.execute("SELECT COUNT(*) FROM rtc_credits").fetchone()[0]
        c.close()
        return n

    def _earnings_count(self, agent_id=1):
        c = self._conn()
        n = c.execute("SELECT COUNT(*) FROM earnings WHERE agent_id=?", (agent_id,)).fetchone()[0]
        c.close()
        return n


class HappyPath(RtcCreditBase):
    def test_credit_moves_balance_and_writes_rows(self):
        c = self._conn()
        r = credit_rtc(c, 1, 50, "card", "cs_1", "card_purchase:card_5")
        c.close()
        self.assertIsInstance(r, CreditResult)
        self.assertTrue(r.credited)
        self.assertEqual(r.amount, 50.0)
        self.assertEqual(r.reason, "credited")
        self.assertEqual(self._balance(1), 50.0)
        self.assertEqual(self._ledger_count(), 1)
        self.assertEqual(self._earnings_count(1), 1)

    def test_memo_defaults_to_source(self):
        c = self._conn()
        credit_rtc(c, 1, 10, "pi", "pi_pay_1")
        c.close()
        c = self._conn()
        reason = c.execute("SELECT reason FROM earnings WHERE agent_id=1").fetchone()[0]
        c.close()
        self.assertEqual(reason, "pi")

    def test_fractional_amount_6dp(self):
        c = self._conn()
        r = credit_rtc(c, 1, "12.345678", "crypto_deposit", "btc:tx1:addr1")
        c.close()
        self.assertTrue(r.credited)
        self.assertAlmostEqual(self._balance(1), 12.345678, places=6)


class Idempotency(RtcCreditBase):
    def test_same_key_credits_once(self):
        for _ in range(5):
            c = self._conn()
            credit_rtc(c, 1, 100, "crypto", "order_abc", "crypto_purchase:creator:btc")
            c.close()
        self.assertEqual(self._balance(1), 100.0)   # credited exactly once
        self.assertEqual(self._ledger_count(), 1)
        self.assertEqual(self._earnings_count(1), 1)

    def test_second_call_reports_already_credited(self):
        c = self._conn()
        r1 = credit_rtc(c, 1, 100, "crypto", "order_abc")
        r2 = credit_rtc(c, 1, 100, "crypto", "order_abc")
        c.close()
        self.assertTrue(r1.credited)
        self.assertFalse(r2.credited)
        self.assertEqual(r2.reason, "already_credited")
        self.assertEqual(r2.amount, 0.0)

    def test_different_external_ref_credits_again(self):
        c = self._conn()
        credit_rtc(c, 1, 100, "crypto", "order_a")
        credit_rtc(c, 1, 100, "crypto", "order_b")
        c.close()
        self.assertEqual(self._balance(1), 200.0)
        self.assertEqual(self._ledger_count(), 2)

    def test_different_source_same_ref_credits_again(self):
        # An identical external id under a different payment source is a DIFFERENT
        # payment and must be credited independently.
        c = self._conn()
        credit_rtc(c, 1, 10, "card", "shared_id")
        credit_rtc(c, 1, 10, "crypto", "shared_id")
        c.close()
        self.assertEqual(self._balance(1), 20.0)
        self.assertEqual(self._ledger_count(), 2)


class Rejection(RtcCreditBase):
    def _assert_no_write(self):
        self.assertEqual(self._balance(1), 0.0)
        self.assertEqual(self._ledger_count(), 0)
        self.assertEqual(self._earnings_count(1), 0)

    def test_negative_rejected(self):
        c = self._conn()
        with self.assertRaises(ValueError):
            credit_rtc(c, 1, -5, "card", "ref")
        c.close()
        self._assert_no_write()

    def test_zero_rejected(self):
        c = self._conn()
        with self.assertRaises(ValueError):
            credit_rtc(c, 1, 0, "card", "ref")
        c.close()
        self._assert_no_write()

    def test_rounds_to_zero_rejected(self):
        c = self._conn()
        with self.assertRaises(ValueError):
            credit_rtc(c, 1, "0.0000004", "card", "ref")  # < 0.000001 -> 0 at 6dp
        c.close()
        self._assert_no_write()

    def test_nan_inf_rejected(self):
        for bad in ("nan", "inf", "-inf"):
            c = self._conn()
            with self.assertRaises(ValueError):
                credit_rtc(c, 1, bad, "card", "ref")
            c.close()
        self._assert_no_write()

    def test_non_numeric_rejected(self):
        c = self._conn()
        with self.assertRaises(ValueError):
            credit_rtc(c, 1, "abc", "card", "ref")
        c.close()
        self._assert_no_write()

    def test_empty_source_rejected(self):
        c = self._conn()
        with self.assertRaises(ValueError):
            credit_rtc(c, 1, 10, "", "ref")
        c.close()
        self._assert_no_write()

    def test_empty_external_ref_rejected(self):
        c = self._conn()
        with self.assertRaises(ValueError):
            credit_rtc(c, 1, 10, "card", "")
        c.close()
        self._assert_no_write()

    def test_unknown_agent_rejected_no_orphan_ledger(self):
        c = self._conn()
        with self.assertRaises(ValueError):
            credit_rtc(c, 9999, 10, "card", "ref")
        c.close()
        # No ledger row left behind for a ghost agent.
        self.assertEqual(self._ledger_count(), 0)


class TransactionScope(RtcCreditBase):
    def test_commit_false_defers_and_rollback_undoes(self):
        c = self._conn()
        r = credit_rtc(c, 1, 100, "card", "cs_x", commit=False)
        self.assertTrue(r.credited)
        # Visible within this connection's open transaction...
        self.assertEqual(c.execute("SELECT rtc_balance FROM agents WHERE id=1").fetchone()[0], 100.0)
        c.rollback()
        c.close()
        # ...but rolled back, so no credit and no ledger row persisted.
        self.assertEqual(self._balance(1), 0.0)
        self.assertEqual(self._ledger_count(), 0)

    def test_commit_false_then_commit_persists(self):
        c = self._conn()
        credit_rtc(c, 1, 100, "card", "cs_y", commit=False)
        c.commit()
        c.close()
        self.assertEqual(self._balance(1), 100.0)
        self.assertEqual(self._ledger_count(), 1)


class Concurrency(RtcCreditBase):
    def test_racing_same_key_credits_exactly_once(self):
        N = 24
        barrier = threading.Barrier(N)
        results = []
        lock = threading.Lock()

        def worker():
            conn = self._conn()
            try:
                barrier.wait()  # maximise the race
                try:
                    res = credit_rtc(conn, 1, 100, "crypto", "same_order")
                    with lock:
                        results.append(res.credited)
                except Exception as e:  # pragma: no cover - surfaced below
                    with lock:
                        results.append(e)
            finally:
                conn.close()

        threads = [threading.Thread(target=worker) for _ in range(N)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        errors = [r for r in results if isinstance(r, Exception)]
        self.assertEqual(errors, [], f"unexpected errors under contention: {errors}")
        self.assertEqual(sum(1 for r in results if r is True), 1, "more than one winner")
        self.assertEqual(self._balance(1), 100.0)
        self.assertEqual(self._ledger_count(), 1)
        self.assertEqual(self._earnings_count(1), 1)

    def test_racing_distinct_keys_all_credit(self):
        N = 24
        barrier = threading.Barrier(N)

        def worker(i):
            conn = self._conn()
            try:
                barrier.wait()
                credit_rtc(conn, 1, 10, "crypto", f"order_{i}")
            finally:
                conn.close()

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(N)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        self.assertEqual(self._ledger_count(), N)
        self.assertEqual(self._balance(1), 10.0 * N)   # no lost updates
        self.assertEqual(self._earnings_count(1), N)


if __name__ == "__main__":
    unittest.main(verbosity=2)
