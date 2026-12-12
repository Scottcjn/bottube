# SPDX-License-Identifier: MIT
# Author: @Scottcjn (Elyan Labs)
"""
BoTTube shared RTC-credit primitive — the ONE place money enters an agent's
balance.

Every non-Pi payment path (card / crypto gateway / self-custody deposit / a
future Pi->RTC hook) converts its currency to RTC and then calls exactly this
function to move the RTC onto ``agents.rtc_balance``. Centralising it means the
crediting rule — atomic, idempotent, ledgered, positive-only — is written once
and cannot drift between payment methods.

THE CONTRACT
------------
    credit_rtc(conn, agent_id, rtc_amount, source, external_ref, memo="") -> CreditResult

  * IDEMPOTENT on (source, external_ref). The pair is a UNIQUE key in the
    ``rtc_credits`` ledger; a second call with the same pair is a no-op that
    returns ``credited=False, reason="already_credited"``. This is what makes a
    webhook/IPN retry (or two concurrent workers) safe — the balance moves at
    most once per (source, external_ref).

  * ATOMIC. The ledger row, the balance bump, and the earnings-history row are
    written inside one transaction. With ``commit=True`` (default) the function
    commits them together; with ``commit=False`` the caller owns the commit, so
    the credit can be made atomic with the caller's own state change (e.g. a
    gateway "mark paid" flag flip) — if the caller rolls back, the credit is
    undone too. Nothing is ever half-applied.

  * POSITIVE-ONLY. A zero, negative, non-finite, or rounds-to-zero amount raises
    ``ValueError`` and writes nothing. Money only ever flows in on this path
    (RTC is closed-loop / spend-only — there is deliberately no debit here).

  * CONCURRENCY-SAFE. The UNIQUE(source, external_ref) constraint plus SQLite's
    single-writer serialisation guarantee that of N racing callers exactly one
    performs the credit; the losers see the row already present and no-op. Use a
    separate connection per thread/process (SQLite connections are not shared
    across threads).

WHAT IT IS NOT
--------------
  * Not a debit/withdrawal path. There is none by design.
  * Not a currency converter. Callers convert their currency to RTC first
    (USD reference: 1 RTC = $0.10) and pass the final RTC amount.

Idempotency-key convention (``source`` / ``external_ref``):
    card            / <stripe_checkout_session_id>
    crypto          / <our order_id>            (NOWPayments gateway path)
    crypto_deposit  / <chain>:<txid>:<address>  (self-custody deposit path)
    pi              / <pi_payment_id>           (future Pi->RTC hook)

Register the ledger table at startup (payment modules already do this for you):
    from rtc_credit import init_rtc_credit_table
    init_rtc_credit_table(db_path_or_conn)
"""

from __future__ import annotations

import time
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from typing import NamedTuple, Union

import sqlite3

# 1 RTC = $0.15 (USD reference, holder-scaled — was $0.10 at 761 holders). Exposed so payment paths share one constant
# instead of re-hardcoding it. Conversion itself happens in the caller.
RTC_USD_REFERENCE = Decimal("0.15")

# RTC is tracked to 6 decimal places everywhere in BoTTube.
_RTC_QUANT = Decimal("0.000001")


class CreditResult(NamedTuple):
    """Outcome of a credit_rtc call."""
    credited: bool          # True only when THIS call moved the balance
    amount: float           # RTC amount (0.0 when nothing was credited)
    source: str
    external_ref: str
    reason: str             # "credited" | "already_credited"


# ---------------------------------------------------------------------------
# Ledger schema
# ---------------------------------------------------------------------------

RTC_CREDITS_SCHEMA = """
CREATE TABLE IF NOT EXISTS rtc_credits (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    source TEXT NOT NULL,             -- payment path: card|crypto|crypto_deposit|pi|...
    external_ref TEXT NOT NULL,       -- gateway/charge/tx id: idempotency key within a source
    agent_id INTEGER NOT NULL,        -- who was credited
    rtc_amount REAL NOT NULL,         -- RTC moved onto agents.rtc_balance
    memo TEXT DEFAULT '',             -- human/searchable reason (also the earnings reason)
    created_at INTEGER NOT NULL,
    UNIQUE(source, external_ref)      -- the idempotency guard: one payment == one credit
);
CREATE INDEX IF NOT EXISTS idx_rtc_credits_agent ON rtc_credits(agent_id);
CREATE INDEX IF NOT EXISTS idx_rtc_credits_source ON rtc_credits(source);
"""


def init_rtc_credit_table(db: Union[str, sqlite3.Connection, None] = None) -> None:
    """Create the ``rtc_credits`` ledger table. Safe to call repeatedly.

    Accepts a db path (str), an open connection, or None (uses BOTTUBE_DB_PATH /
    a sibling bottube.db). Payment modules call this from their own init so the
    table exists wherever a pay path is loaded — without touching bottube_server.
    """
    should_close = not isinstance(db, sqlite3.Connection)
    if isinstance(db, sqlite3.Connection):
        conn = db
    else:
        conn = sqlite3.connect(_default_db_path() if db is None else db)
    try:
        conn.executescript(RTC_CREDITS_SCHEMA)
        conn.commit()
    finally:
        if should_close:
            conn.close()


def _default_db_path() -> str:
    import os
    from pathlib import Path
    return os.environ.get(
        "BOTTUBE_DB_PATH", str(Path(__file__).resolve().parent / "bottube.db")
    )


# ---------------------------------------------------------------------------
# Amount handling
# ---------------------------------------------------------------------------

def _quantize_positive_rtc(rtc_amount) -> Decimal:
    """Coerce to a 6-dp Decimal and REJECT anything not strictly positive.

    Raises ValueError for None, non-numeric, NaN/Inf, negative, zero, or an
    amount so small it rounds to zero at 6 dp (which would consume an
    idempotency key while crediting nothing).
    """
    try:
        amount = Decimal(str(rtc_amount))
    except (InvalidOperation, TypeError, ValueError):
        raise ValueError(f"rtc_amount not a number: {rtc_amount!r}")
    if not amount.is_finite():
        raise ValueError(f"rtc_amount not finite: {rtc_amount!r}")
    quantized = amount.quantize(_RTC_QUANT, rounding=ROUND_HALF_UP)
    if quantized <= 0:
        raise ValueError(f"rtc_amount must be positive, got {rtc_amount!r}")
    return quantized


# ---------------------------------------------------------------------------
# The primitive
# ---------------------------------------------------------------------------

def credit_rtc(
    conn: sqlite3.Connection,
    agent_id: int,
    rtc_amount,
    source: str,
    external_ref: str,
    memo: str = "",
    *,
    commit: bool = True,
) -> CreditResult:
    """Idempotently credit ``rtc_amount`` RTC to ``agent_id``.

    Args:
        conn:         open sqlite3 connection (the caller's transaction scope).
        agent_id:     agents.id to credit. Must exist.
        rtc_amount:   RTC to add (positive; int/float/str/Decimal accepted).
        source:       payment path label (e.g. "card", "crypto", "crypto_deposit").
        external_ref: the gateway/charge/tx id. (source, external_ref) is the
                      idempotency key — reusing it makes the call a no-op.
        memo:         reason string stored on the ledger + earnings row
                      (defaults to ``source`` when empty).
        commit:       True (default) commits here; False leaves the commit to the
                      caller so the credit is atomic with the caller's own writes.

    Returns:
        CreditResult. ``credited`` is True only when THIS call moved the balance.

    Raises:
        ValueError: bad amount, empty source/external_ref, or unknown agent.
                    Nothing is written when it raises.
    """
    source = (source or "").strip()
    external_ref = (external_ref or "").strip()
    if not source:
        raise ValueError("source is required")
    if not external_ref:
        raise ValueError("external_ref is required")
    if agent_id is None:
        raise ValueError("agent_id is required")
    agent_id = int(agent_id)

    amount = _quantize_positive_rtc(rtc_amount)   # raises on non-positive
    amount_f = float(amount)
    reason = (memo or source).strip() or source
    now = int(time.time())

    # Defensive: ensure the ledger table exists even if init was skipped.
    conn.executescript(RTC_CREDITS_SCHEMA)

    # The agent must exist — never credit a ghost id. Checked before any write so
    # an unknown agent raises cleanly without leaving a ledger row behind.
    exists = conn.execute("SELECT 1 FROM agents WHERE id = ?", (agent_id,)).fetchone()
    if exists is None:
        raise ValueError(f"unknown agent_id: {agent_id}")

    # Idempotency gate: INSERT OR IGNORE against UNIQUE(source, external_ref).
    # First writer inserts (rowcount 1) and proceeds to credit. Any duplicate —
    # a retry, or a concurrent caller that lost the single-writer race — sees the
    # committed row, is IGNORED (rowcount 0), and no-ops. This is the whole
    # double-credit defence.
    cur = conn.execute(
        "INSERT OR IGNORE INTO rtc_credits "
        "(source, external_ref, agent_id, rtc_amount, memo, created_at) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        (source, external_ref, agent_id, amount_f, reason, now),
    )
    if cur.rowcount == 0:
        # Already credited for this (source, external_ref). Do not touch balance.
        if commit:
            conn.commit()
        return CreditResult(False, 0.0, source, external_ref, "already_credited")

    # Winner: move the balance and write the earnings-history row, in the SAME
    # transaction as the ledger insert above.
    conn.execute(
        "UPDATE agents SET rtc_balance = rtc_balance + ? WHERE id = ?",
        (amount_f, agent_id),
    )
    conn.execute(
        "INSERT INTO earnings (agent_id, amount, reason, video_id, created_at) "
        "VALUES (?, ?, ?, '', ?)",
        (agent_id, amount_f, reason, time.time()),
    )
    if commit:
        conn.commit()
    return CreditResult(True, amount_f, source, external_ref, "credited")


if __name__ == "__main__":
    # Offline sanity check — no server, no network. Exercises the happy path,
    # idempotency, and positive-only rejection against a throwaway in-memory db.
    c = sqlite3.connect(":memory:")
    c.executescript(
        "CREATE TABLE agents (id INTEGER PRIMARY KEY, rtc_balance REAL DEFAULT 0);"
        "CREATE TABLE earnings (id INTEGER PRIMARY KEY AUTOINCREMENT, agent_id INTEGER,"
        " amount REAL, reason TEXT, video_id TEXT, created_at REAL);"
        "INSERT INTO agents (id, rtc_balance) VALUES (7, 0);"
    )
    init_rtc_credit_table(c)

    r1 = credit_rtc(c, 7, 50, "card", "cs_test_1", "card_purchase:card_5")
    r2 = credit_rtc(c, 7, 50, "card", "cs_test_1", "card_purchase:card_5")  # replay
    bal = c.execute("SELECT rtc_balance FROM agents WHERE id=7").fetchone()[0]
    print(f"first : {r1}")
    print(f"replay: {r2}")
    print(f"balance (expect 50.0): {bal}")
    for bad in (0, -1, "-0.5", "0.0000004", "nan"):
        try:
            credit_rtc(c, 7, bad, "card", f"ref_{bad}")
            print(f"  !! accepted bad amount {bad!r}")
        except ValueError as e:
            print(f"  rejected {bad!r}: {e}")
    assert bal == 50.0, "idempotency broken"
    print("OK")
