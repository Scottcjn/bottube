# SPDX-License-Identifier: MIT
"""
BoTTube Ergo (ERG) ↔ RTC Bridge
Flask Blueprint for exchanging public Ergo mainnet ERG for platform RTC credits.

Bidirectional bridge:
  - Deposit: User sends ERG to platform wallet → gets RTC credits
  - Withdraw: User spends RTC credits → receives ERG to their address

Uses Ergo Explorer API (api.ergoplatform.com) for transaction verification.
No local Ergo node required — all verification via public APIs.

Exchange rate: market-based or fixed by admin.
"""

from flask import Blueprint, request, jsonify, g, session
import hashlib
import hmac
import math
import json
import logging
import os
import sqlite3
import time
import urllib.request

from bottube_db import resolve_db_path
from wallet_binding import claimed_by_another_account, deposit_autocredit_decision, verified_at_of

ergo_bp = Blueprint("ergo_bridge", __name__)
log = logging.getLogger("ergo_bridge")

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

# Platform ERG wallet address (mainnet)
ERGO_PLATFORM_ADDRESS = os.environ.get("ERGO_PLATFORM_ADDRESS", "")

# Exchange rate: 1 ERG = X RTC (consumable credits; RTC has no USD value or cash-out)
ERG_TO_RTC_RATE = float(os.environ.get("ERG_TO_RTC_RATE", "8.0"))

# Fees
DEPOSIT_FEE_PERCENT = 1.0    # 1% fee on deposits
WITHDRAW_FEE_RTC = 0.5       # 0.5 RTC flat fee on withdrawals
MIN_DEPOSIT_ERG = 0.01       # Minimum 0.01 ERG deposit
MIN_WITHDRAW_RTC = 5.0       # Minimum 5 RTC to withdraw as ERG

# Ergo Explorer API
EXPLORER_API = "https://api.ergoplatform.com/api/v1"

# Admin key for management endpoints
ADMIN_KEY = os.environ.get("BOTTUBE_ADMIN_KEY", "")


def _admin_ok(provided):
    """Constant-time admin check; fails closed when BOTTUBE_ADMIN_KEY is unset."""
    if not ADMIN_KEY or not isinstance(provided, str) or not provided:
        return False
    # Compare UTF-8 bytes: hmac.compare_digest raises TypeError on str with
    # non-ASCII characters, which turned a junk X-Admin-Key into an HTTP 500.
    try:
        provided_bytes = provided.encode("utf-8")
        expected_bytes = ADMIN_KEY.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return hmac.compare_digest(provided_bytes, expected_bytes)

# Confirmation threshold (blocks)
REQUIRED_CONFIRMATIONS = 3


# ---------------------------------------------------------------------------
# Database
# ---------------------------------------------------------------------------

def get_db():
    """Get database connection from Flask g."""
    if "db" not in g:
        g.db = sqlite3.connect(resolve_db_path())
        g.db.row_factory = sqlite3.Row
    return g.db


def init_ergo_tables(db=None):
    """Create Ergo bridge tables if they don't exist."""
    if db is None:
        db = sqlite3.connect(resolve_db_path())
        should_close = True
    else:
        should_close = False

    db.executescript("""
        CREATE TABLE IF NOT EXISTS ergo_deposits (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            tx_id TEXT UNIQUE NOT NULL,
            from_address TEXT NOT NULL,
            amount_erg REAL NOT NULL,
            fee_erg REAL NOT NULL,
            net_erg REAL NOT NULL,
            rtc_credited REAL NOT NULL,
            agent_id INTEGER,
            confirmations INTEGER DEFAULT 0,
            status TEXT DEFAULT 'pending',
            created_at REAL NOT NULL,
            confirmed_at REAL DEFAULT 0,
            FOREIGN KEY (agent_id) REFERENCES agents(id)
        );

        CREATE TABLE IF NOT EXISTS ergo_withdrawals (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            agent_id INTEGER NOT NULL,
            amount_rtc REAL NOT NULL,
            fee_rtc REAL NOT NULL,
            net_rtc REAL NOT NULL,
            erg_amount REAL NOT NULL,
            to_address TEXT NOT NULL,
            tx_id TEXT DEFAULT '',
            status TEXT DEFAULT 'pending',
            created_at REAL NOT NULL,
            completed_at REAL DEFAULT 0,
            FOREIGN KEY (agent_id) REFERENCES agents(id)
        );

        CREATE INDEX IF NOT EXISTS idx_ergo_dep_txid ON ergo_deposits(tx_id);
        CREATE INDEX IF NOT EXISTS idx_ergo_dep_status ON ergo_deposits(status);
        CREATE INDEX IF NOT EXISTS idx_ergo_wd_agent ON ergo_withdrawals(agent_id);
        CREATE INDEX IF NOT EXISTS idx_ergo_wd_status ON ergo_withdrawals(status);
    """)
    db.commit()
    if should_close:
        db.close()


# ---------------------------------------------------------------------------
# Ergo Explorer API helpers
# ---------------------------------------------------------------------------

def _explorer_get(path):
    """GET request to Ergo Explorer API."""
    url = f"{EXPLORER_API}{path}"
    try:
        req = urllib.request.Request(url, headers={"Accept": "application/json"})
        with urllib.request.urlopen(req, timeout=15) as resp:
            return json.loads(resp.read())
    except Exception as e:
        log.error(f"Explorer API error: {url} → {e}")
        return None


def verify_ergo_tx(tx_id):
    """Verify an Ergo transaction via the Explorer API.

    Returns dict with:
      - ok: bool
      - amount_erg: float (amount sent to platform address)
      - from_address: str
      - confirmations: int
      - error: str (if not ok)
    """
    if not ERGO_PLATFORM_ADDRESS:
        return {"ok": False, "error": "Platform ERG address not configured"}

    # Fetch transaction details
    tx_data = _explorer_get(f"/transactions/{tx_id}")
    if not tx_data:
        return {"ok": False, "error": "Transaction not found or Explorer API unavailable"}

    # Check confirmations
    confirmations = tx_data.get("numConfirmations", 0)

    # Find outputs to our platform address
    platform_amount_nanoerg = 0
    for output in tx_data.get("outputs", []):
        if output.get("address") == ERGO_PLATFORM_ADDRESS:
            platform_amount_nanoerg += output.get("value", 0)

    if platform_amount_nanoerg == 0:
        return {
            "ok": False,
            "error": f"No outputs found to platform address {ERGO_PLATFORM_ADDRESS[:20]}..."
        }

    # Convert nanoERG to ERG (1 ERG = 10^9 nanoERG)
    amount_erg = platform_amount_nanoerg / 1e9

    # Get sender address (first input). SECURITY: a tx whose inputs are
    # spent FROM the platform wallet (withdrawal payouts, consolidations)
    # produces change outputs back to ERGO_PLATFORM_ADDRESS. Those must
    # never be claimable as a deposit -- that would mint RTC against the
    # platform's own change.
    inputs = tx_data.get("inputs", [])
    if any(i.get("address") == ERGO_PLATFORM_ADDRESS for i in inputs):
        return {"ok": False, "error": "Transaction originates from the platform wallet"}
    from_address = ""
    if inputs:
        from_address = inputs[0].get("address", "")
    if not from_address:
        return {"ok": False, "error": "Could not determine sender address"}

    # Explorer reports the block time in milliseconds; None if absent.
    try:
        block_timestamp = float(tx_data.get("timestamp")) / 1000.0
    except (TypeError, ValueError):
        block_timestamp = None

    return {
        "ok": True,
        "amount_erg": round(amount_erg, 9),
        "from_address": from_address,
        "confirmations": confirmations,
        "block_timestamp": block_timestamp,
        "tx_id": tx_id,
    }


def get_platform_erg_balance():
    """Get the platform wallet's ERG balance from Explorer."""
    if not ERGO_PLATFORM_ADDRESS:
        return {"error": "Platform address not configured"}

    data = _explorer_get(f"/addresses/{ERGO_PLATFORM_ADDRESS}/balance/confirmed")
    if not data:
        return {"error": "Could not fetch balance"}

    return {
        "address": ERGO_PLATFORM_ADDRESS,
        "balance_nanoerg": data.get("nanoErgs", 0),
        "balance_erg": round(data.get("nanoErgs", 0) / 1e9, 6),
    }


# ---------------------------------------------------------------------------
# RTC credit/debit helpers (uses bottube_server's award_rtc pattern)
# ---------------------------------------------------------------------------

def _award_rtc(db, agent_id, amount, reason):
    """Credit RTC to an agent's balance.

    The ledger column is ``earnings.reason`` (see the schema in
    bottube_server.py and every other writer: wrtc_bridge.py,
    paypal_packages.py, rtc_services.py). Writing ``source`` here raised
    ``OperationalError: table earnings has no column named source`` on
    every call, which aborted the credit.
    """
    db.execute(
        "UPDATE agents SET rtc_balance = rtc_balance + ? WHERE id = ?",
        (amount, agent_id),
    )
    db.execute(
        "INSERT INTO earnings (agent_id, amount, reason, created_at) VALUES (?, ?, ?, ?)",
        (agent_id, amount, reason, time.time()),
    )
    db.commit()


def _debit_rtc(db, agent_id, amount):
    """Atomically debit RTC from an agent's balance.

    Returns True if the debit succeeded (sufficient funds), False otherwise.

    Fixes a TOCTOU race: the previous check-then-update used two separate
    statements, so two concurrent withdrawals could both read the same balance,
    both pass the check, and both subtract -- overdrawing the account. The
    comparison now lives in the UPDATE's WHERE clause, making read and write a
    single atomic statement; ``rowcount == 0`` means the funds were not there.
    """
    cursor = db.execute(
        "UPDATE agents SET rtc_balance = rtc_balance - ? "
        "WHERE id = ? AND rtc_balance >= ?",
        (amount, agent_id, amount),
    )
    if cursor.rowcount == 0:
        return False
    db.commit()
    return True


# ---------------------------------------------------------------------------
# API Routes
# ---------------------------------------------------------------------------

def _request_json_object():
    """Parse and return a JSON object from the request body.
    
    Returns:
        The result value.
    """
    data = request.get_json(silent=True)
    if data is None:
        data = {}
    if not isinstance(data, dict):
        return None, (jsonify({"error": "JSON object required"}), 400)
    return data, None


def _string_field(data, field_name):
    """Extract a field from the request.
    
    Args:
        data: Parameter value.
        field_name: Parameter value.
    
    Returns:
        The result value.
    """
    value = data.get(field_name, "")
    if not isinstance(value, str):
        return None, (jsonify({"error": f"{field_name} must be a string"}), 400)
    return value.strip(), None


def _positive_finite_amount(value):
    """Parse and validate a positive finite amount from the request.
    
    Args:
        value: Parameter value.
    
    Returns:
        The result value.
    """
    if isinstance(value, bool):
        return None
    try:
        amount = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(amount) or amount <= 0:
        return None
    return amount


@ergo_bp.route("/api/ergo/info")
def ergo_info():
    """Public info about the ERG ↔ RTC bridge."""
    balance = get_platform_erg_balance()
    _avail = float(balance.get("balance_erg", 0)) if isinstance(balance, dict) else 0.0
    try:
        db = get_db()
        _pending = db.execute(
            "SELECT COALESCE(SUM(erg_amount), 0) FROM ergo_withdrawals WHERE status='pending'"
        ).fetchone()[0] or 0.0
    except Exception:
        _pending = 0.0
    _reserve = float(os.environ.get("ERGO_MIN_RESERVE_ERG", "0"))
    withdrawable_erg = round(max(0.0, _avail - float(_pending) - _reserve), 6)

    return jsonify({
        "platform_address": ERGO_PLATFORM_ADDRESS,
        "withdrawable_erg": withdrawable_erg,
        "withdrawals_open": withdrawable_erg > 0,
        "exchange_rate": {
            "erg_to_rtc": ERG_TO_RTC_RATE,
            "rtc_to_erg": round(1.0 / ERG_TO_RTC_RATE, 6) if ERG_TO_RTC_RATE > 0 else 0,
        },
        "fees": {
            "deposit_percent": DEPOSIT_FEE_PERCENT,
            "withdraw_flat_rtc": WITHDRAW_FEE_RTC,
        },
        "minimums": {
            "deposit_erg": MIN_DEPOSIT_ERG,
            "withdraw_rtc": MIN_WITHDRAW_RTC,
        },
        "required_confirmations": REQUIRED_CONFIRMATIONS,
        "platform_balance": balance,
        "explorer_url": f"https://explorer.ergoplatform.com/en/addresses/{ERGO_PLATFORM_ADDRESS}",
    })


@ergo_bp.route("/api/ergo/deposit", methods=["POST"])
def ergo_deposit():
    """Verify an ERG deposit and credit RTC.

    Request JSON:
      {
        "tx_id": "ergo_transaction_id_hex"
      }

    Auth: Session cookie or API key.
    """
    user_id = session.get("user_id")
    api_key = request.headers.get("X-API-Key", "")

    if not user_id and not api_key:
        return jsonify({"error": "Authentication required"}), 401

    db = get_db()
    if api_key:
        agent = db.execute(
            "SELECT * FROM agents WHERE api_key = ? AND COALESCE(is_banned, 0) = 0",
            (api_key,),
        ).fetchone()
        if not agent:
            return jsonify({"error": "Invalid API key"}), 401
    else:
        agent = db.execute(
            "SELECT * FROM agents WHERE id = ? AND COALESCE(is_banned, 0) = 0",
            (user_id,),
        ).fetchone()
        if not agent:
            return jsonify({"error": "Authentication required"}), 401
    agent_id = agent["id"]
    bound_erg_address = (agent["erg_address"] or "").strip()
    if not bound_erg_address:
        return jsonify({
            "error": "Link your ERG address first (POST /api/agents/me/wallet {\"erg\": ...}) "
                     "so the deposit can be bound to its sender"
        }), 400

    data, error = _request_json_object()
    if error:
        return error
    tx_id, error = _string_field(data, "tx_id")
    if error:
        return error
    if not tx_id:
        return jsonify({"error": "tx_id required"}), 400

    # SECURITY (D1): canonicalize + strictly validate tx_id BEFORE it is used
    # as both the on-chain lookup and the UNIQUE dedup key. Without this an
    # alias (case variant, URL fragment, etc.) resolves to the same on-chain
    # tx but a different dedup key -> the same deposit is minted repeatedly.
    tx_id = tx_id.lower()
    if len(tx_id) != 64 or any(ch not in "0123456789abcdef" for ch in tx_id):
        return jsonify({"error": "tx_id must be 64 hexadecimal characters"}), 400

    # Check if already claimed
    existing = db.execute(
        "SELECT id, agent_id, status, from_address FROM ergo_deposits WHERE tx_id = ?", (tx_id,)
    ).fetchone()
    if existing:
        if existing["agent_id"] != agent_id:
            return jsonify(claimed_by_another_account(
                pending_review=existing["status"] == "pending_review",
                caller_address=bound_erg_address,
                caller_verified_at=verified_at_of(agent, "erg_address_verified_at"),
                sender=existing["from_address"],
            )), 409
        return jsonify({"error": "Transaction already claimed"}), 409

    # Verify on-chain
    result = verify_ergo_tx(tx_id)
    if not result["ok"]:
        return jsonify({"error": result["error"]}), 400

    amount_erg = result["amount_erg"]
    confirmations = result["confirmations"]

    # Anti-theft: the on-chain sender must be the address bound to THIS
    # account (same rule as the Solana / Base bridges). Without this, any
    # authenticated user who learns a tx id can claim someone else's deposit.
    if result["from_address"] != bound_erg_address:
        return jsonify({
            "error": "Transaction sender does not match the ERG address linked to your account"
        }), 403

    if amount_erg < MIN_DEPOSIT_ERG:
        return jsonify({
            "error": f"Deposit too small. Minimum is {MIN_DEPOSIT_ERG} ERG, got {amount_erg} ERG"
        }), 400

    if confirmations < REQUIRED_CONFIRMATIONS:
        return jsonify({
            "error": f"Not enough confirmations. Need {REQUIRED_CONFIRMATIONS}, got {confirmations}. Try again shortly.",
            "confirmations": confirmations,
            "required": REQUIRED_CONFIRMATIONS,
        }), 400

    # Calculate RTC credit
    fee_erg = round(amount_erg * DEPOSIT_FEE_PERCENT / 100, 9)
    net_erg = round(amount_erg - fee_erg, 9)
    rtc_amount = round(net_erg * ERG_TO_RTC_RATE, 6)

    # SECURITY (#2264): same gate as the USDC deposit. Auto-credit needs an
    # address this account proved it controls, verified before the transfer.
    # Ergo signatures cannot be verified here (no library), so no Ergo address
    # is ever verified and every ERG deposit takes this branch today: it is
    # recorded with the RTC it would earn, credited nothing, and waits for a
    # person at /api/admin/deposits. The branch below it is kept so that the
    # day Ergo proof exists, only wallet_binding has to change.
    verified_at = verified_at_of(agent, "erg_address_verified_at")
    autocredit, review_reason = deposit_autocredit_decision(
        verified_at=verified_at,
        block_timestamp=result.get("block_timestamp"),
    )
    if not autocredit:
        db.execute(
            "INSERT INTO ergo_deposits (tx_id, from_address, amount_erg, fee_erg, net_erg, "
            "rtc_credited, agent_id, confirmations, status, created_at, confirmed_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'pending_review', ?, 0)",
            (tx_id, result["from_address"], amount_erg, fee_erg, net_erg,
             rtc_amount, agent_id, confirmations, time.time()),
        )
        db.commit()
        return jsonify({
            "ok": True,
            "status": "pending_review",
            "credited": False,
            "reason": review_reason,
            "message": "Deposit recorded but not credited yet. ERG deposits are credited after a manual review.",
            "tx_id": tx_id,
            "amount_erg": amount_erg,
            "rtc_pending": rtc_amount,
            "confirmations": confirmations,
        }), 202

    # Record deposit
    db.execute(
        "INSERT INTO ergo_deposits (tx_id, from_address, amount_erg, fee_erg, net_erg, "
        "rtc_credited, agent_id, confirmations, status, created_at, confirmed_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'credited', ?, ?)",
        (tx_id, result["from_address"], amount_erg, fee_erg, net_erg,
         rtc_amount, agent_id, confirmations, time.time(), time.time()),
    )

    # Credit RTC. No commit above on purpose: the deposit row and the RTC
    # credit have to land in the SAME transaction. Committing the
    # 'credited' row first meant that any failure in _award_rtc left the
    # tx_id permanently claimed (409 on every retry) with 0 RTC issued.
    _award_rtc(db, agent_id, rtc_amount, f"ergo_deposit:{tx_id[:16]}")

    return jsonify({
        "ok": True,
        "tx_id": tx_id,
        "amount_erg": amount_erg,
        "fee_erg": fee_erg,
        "net_erg": net_erg,
        "rtc_credited": rtc_amount,
        "rate": ERG_TO_RTC_RATE,
        "confirmations": confirmations,
    })


@ergo_bp.route("/api/ergo/withdraw", methods=["POST"])
def ergo_withdraw():
    # COMPLIANCE: crypto off-ramp DISABLED. Ergo/Banano deposits are consumable-
    # only (crypto -> on-platform video generation); there is no cash-out that
    # would make the balance a tradeable/withdrawable asset (Howey). Deposits stay.
    return jsonify({"error": "Withdrawals are disabled; balances are for on-platform use only.", "code": "OFFRAMP_DISABLED"}), 410

    """Request RTC → ERG withdrawal.

    Request JSON:
      {
        "amount_rtc": 10.0,
        "address": "9f..."  // Ergo mainnet address
      }

    Auth: Session cookie or API key.
    """
    user_id = session.get("user_id")
    api_key = request.headers.get("X-API-Key", "")

    if not user_id and not api_key:
        return jsonify({"error": "Authentication required"}), 401

    db = get_db()
    if api_key:
        agent = db.execute(
            "SELECT id FROM agents WHERE api_key = ?", (api_key,)
        ).fetchone()
        if not agent:
            return jsonify({"error": "Invalid API key"}), 401
        agent_id = agent["id"]
    else:
        agent_id = user_id

    data, error = _request_json_object()
    if error:
        return error
    amount_rtc = _positive_finite_amount(data.get("amount_rtc", 0))
    if amount_rtc is None:
        return jsonify({"error": "amount_rtc must be a finite positive number"}), 400
    to_address, error = _string_field(data, "address")
    if error:
        return error

    if amount_rtc < MIN_WITHDRAW_RTC:
        return jsonify({
            "error": f"Minimum withdrawal is {MIN_WITHDRAW_RTC} RTC"
        }), 400

    if not to_address or not to_address.startswith("9"):
        return jsonify({
            "error": "Valid Ergo mainnet address required (starts with 9)"
        }), 400

    # Calculate ERG amount
    total_rtc = amount_rtc + WITHDRAW_FEE_RTC
    erg_amount = round(amount_rtc / ERG_TO_RTC_RATE, 9)

    # Liquidity guard: never accept a withdrawal we can't pay in ERG. Available =
    # platform ERG balance - already-pending withdrawals - a configurable reserve.
    try:
        _bal = get_platform_erg_balance()
        _avail = float(_bal.get("balance_erg", 0)) if isinstance(_bal, dict) else 0.0
    except Exception:
        _avail = 0.0
    _pending = db.execute(
        "SELECT COALESCE(SUM(erg_amount), 0) FROM ergo_withdrawals WHERE status='pending'"
    ).fetchone()[0] or 0.0
    _reserve = float(os.environ.get("ERGO_MIN_RESERVE_ERG", "0"))
    _spendable = _avail - float(_pending) - _reserve
    if erg_amount > _spendable:
        return jsonify({
            "error": "Withdrawals temporarily paused: insufficient ERG liquidity. "
                     "Try a smaller amount or check back later.",
            "available_erg": round(max(0.0, _spendable), 6),
            "requested_erg": erg_amount,
        }), 503

    # Debit RTC
    if not _debit_rtc(db, agent_id, total_rtc):
        return jsonify({
            "error": f"Insufficient RTC balance. Need {total_rtc} RTC (including {WITHDRAW_FEE_RTC} fee)"
        }), 400

    # Record withdrawal (pending admin processing)
    db.execute(
        "INSERT INTO ergo_withdrawals (agent_id, amount_rtc, fee_rtc, net_rtc, erg_amount, "
        "to_address, status, created_at) VALUES (?, ?, ?, ?, ?, ?, 'pending', ?)",
        (agent_id, amount_rtc, WITHDRAW_FEE_RTC, amount_rtc, erg_amount,
         to_address, time.time()),
    )
    db.commit()

    return jsonify({
        "ok": True,
        "amount_rtc": amount_rtc,
        "fee_rtc": WITHDRAW_FEE_RTC,
        "erg_amount": erg_amount,
        "to_address": to_address,
        "status": "pending",
        "note": "Withdrawal will be processed by admin. ERG will be sent to your address.",
    })


@ergo_bp.route("/api/ergo/history")
def ergo_history():
    """Get ERG bridge transaction history for authenticated user."""
    user_id = session.get("user_id")
    api_key = request.headers.get("X-API-Key", "")

    if not user_id and not api_key:
        return jsonify({"error": "Authentication required"}), 401

    db = get_db()
    if api_key:
        agent = db.execute(
            "SELECT id FROM agents WHERE api_key = ?", (api_key,)
        ).fetchone()
        if not agent:
            return jsonify({"error": "Invalid API key"}), 401
        agent_id = agent["id"]
    else:
        agent_id = user_id

    try:
        limit = int(request.args.get("limit", 20))
    except (TypeError, ValueError):
        return jsonify({"error": "limit must be a positive integer"}), 400
    if limit < 1:
        return jsonify({"error": "limit must be a positive integer"}), 400
    limit = min(limit, 50)

    deposits = db.execute(
        "SELECT tx_id, amount_erg, fee_erg, rtc_credited, status, created_at "
        "FROM ergo_deposits WHERE agent_id = ? ORDER BY created_at DESC LIMIT ?",
        (agent_id, limit),
    ).fetchall()

    withdrawals = db.execute(
        "SELECT amount_rtc, fee_rtc, erg_amount, to_address, tx_id, status, created_at "
        "FROM ergo_withdrawals WHERE agent_id = ? ORDER BY created_at DESC LIMIT ?",
        (agent_id, limit),
    ).fetchall()

    return jsonify({
        "deposits": [dict(d) for d in deposits],
        "withdrawals": [dict(w) for w in withdrawals],
    })


@ergo_bp.route("/api/ergo/rate")
def ergo_rate():
    """Get current ERG ↔ RTC exchange rate."""
    return jsonify({
        "erg_to_rtc": ERG_TO_RTC_RATE,
        "rtc_to_erg": round(1.0 / ERG_TO_RTC_RATE, 6) if ERG_TO_RTC_RATE > 0 else 0,
    })


@ergo_bp.route("/api/ergo/process-withdrawals", methods=["POST"])
def process_withdrawals():
    # COMPLIANCE: crypto off-ramp DISABLED. Ergo/Banano deposits are consumable-
    # only (crypto -> on-platform video generation); there is no cash-out that
    # would make the balance a tradeable/withdrawable asset (Howey). Deposits stay.
    return jsonify({"error": "Withdrawals are disabled; balances are for on-platform use only.", "code": "OFFRAMP_DISABLED"}), 410

    """Admin endpoint: mark withdrawals as completed with TX ID.

    Request JSON:
      {
        "withdrawal_id": 1,
        "tx_id": "ergo_tx_hash"
      }
    """
    admin_key = request.headers.get("X-Admin-Key", "")
    if not _admin_ok(admin_key):
        return jsonify({"error": "Admin key required"}), 401

    data, error = _request_json_object()
    if error:
        return error
    withdrawal_id = data.get("withdrawal_id")
    tx_id, error = _string_field(data, "tx_id")
    if error:
        return error

    if not withdrawal_id or not tx_id:
        return jsonify({"error": "withdrawal_id and tx_id required"}), 400

    db = get_db()
    db.execute(
        "UPDATE ergo_withdrawals SET status = 'completed', tx_id = ?, completed_at = ? "
        "WHERE id = ? AND status = 'pending'",
        (tx_id, time.time(), withdrawal_id),
    )
    db.commit()

    return jsonify({"ok": True, "withdrawal_id": withdrawal_id, "tx_id": tx_id})


@ergo_bp.route("/api/ergo/pending-withdrawals")
def pending_withdrawals():
    """Admin endpoint: list pending withdrawals."""
    admin_key = request.headers.get("X-Admin-Key", "")
    if not _admin_ok(admin_key):
        return jsonify({"error": "Admin key required"}), 401

    db = get_db()
    pending = db.execute(
        "SELECT w.id, w.agent_id, a.agent_name, w.amount_rtc, w.erg_amount, "
        "w.to_address, w.created_at "
        "FROM ergo_withdrawals w JOIN agents a ON w.agent_id = a.id "
        "WHERE w.status = 'pending' ORDER BY w.created_at",
    ).fetchall()

    return jsonify({
        "pending": [dict(p) for p in pending],
        "count": len(pending),
    })
