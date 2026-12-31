# SPDX-License-Identifier: MIT
"""
BoTTube USDC Payment Integration - Base Chain
Flask Blueprint for USDC deposits, tips, and premium API access.
"""

from flask import Blueprint, request, jsonify, g, url_for
import math
import sqlite3
import time
import hashlib
import json
import os
import requests as http_requests

from bottube_db import resolve_db_path
from wallet_binding import (
    BIND_SKEW_MARGIN_SECS, claimed_by_another_account, deposit_autocredit_decision, verified_at_of,
)

usdc_bp = Blueprint('usdc', __name__)

# ─── Base Chain Configuration ─────────────────────────────────
BASE_RPC = "https://mainnet.base.org"
USDC_CONTRACT = "0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913"  # USDC on Base
USDC_DECIMALS = 6

# Optional review links only. The destination is the user's wallet, never the treasury.
USDC_FUNDING_URLS = {
    "ethereum": "https://www.bitpont.com/bridge/ethereum/usdc/base/usdc/#sourceToken",
    "arbitrum": "https://www.bitpont.com/bridge/arbitrum/usdc/base/usdc/#sourceToken",
    "optimism": "https://www.bitpont.com/bridge/optimism/usdc/base/usdc/#sourceToken",
    "polygon": "https://www.bitpont.com/bridge/polygon/usdc/base/usdc/#sourceToken",
    "avalanche": "https://www.bitpont.com/bridge/avalanche/usdc/base/usdc/#sourceToken",
    "solana": "https://www.bitpont.com/bridge/solana/usdc/base/usdc/#sourceToken",
    "bnb": "https://www.bitpont.com/bridge/evm-56/usdc/base/usdc/#sourceToken",
}

# Treasury address - receives all USDC payments
# This is the BoTTube platform treasury on Base
TREASURY_ADDRESS = os.environ.get("BOTTUBE_USDC_TREASURY", "0xd10A6AbFED84dDD28F89bB3d836BD20D5da8fEBf")

# Admin key for management endpoints
ADMIN_KEY = os.environ.get("BOTTUBE_ADMIN_KEY", "")

# ERC-20 Transfer event signature
TRANSFER_EVENT_SIG = "0xddf252ad1be2c89b69c2b068fc378daa952ba7f163c4a11628f55a4df523b3ef"

# Premium access tiers (USDC amounts)
PREMIUM_TIERS = {
    "basic": {"price_usdc": 1.0, "daily_calls": 1000, "duration_days": 30},
    "pro": {"price_usdc": 5.0, "daily_calls": 10000, "duration_days": 30},
    "enterprise": {"price_usdc": 25.0, "daily_calls": 100000, "duration_days": 30},
}

# Creator revenue share: 85% to creator, 15% platform
CREATOR_SHARE = 0.85
PLATFORM_SHARE = 0.15


def get_db():
    """Get database connection from Flask g."""
    if 'db' not in g:
        g.db = sqlite3.connect(resolve_db_path())
        g.db.row_factory = sqlite3.Row
    return g.db


def _request_json_object():
    """Parse and return a JSON object from the request body.
    
    Returns:
        The result value.
    """
    data = request.get_json(silent=True)
    if data is None:
        return {}, None
    if not isinstance(data, dict):
        return None, (jsonify({"error": "JSON object required"}), 400)
    return data, None


def _parse_finite_usdc_amount(data):
    """Parse finite usdc amount from input.
    
    Args:
        data: Parameter value.
    
    Returns:
        The result value.
    """
    raw_amount = data.get("amount_usdc", 0)
    if isinstance(raw_amount, bool):
        return None, (jsonify({"error": "amount_usdc must be a finite number"}), 400)
    try:
        amount = float(raw_amount)
    except (TypeError, ValueError):
        return None, (jsonify({"error": "amount_usdc must be a finite number"}), 400)
    if not math.isfinite(amount):
        return None, (jsonify({"error": "amount_usdc must be a finite number"}), 400)
    return amount, None


def _optional_string_field(data, field_name):
    """Extract a field from the request.
    
    Args:
        data: Parameter value.
        field_name: Parameter value.
    
    Returns:
        The result value.
    """
    value = data.get(field_name)
    if value is None:
        return "", None
    if not isinstance(value, str):
        return None, (jsonify({"error": f"{field_name} must be a string"}), 400)
    return value.strip(), None


def init_usdc_tables(db):
    """Create USDC-related tables if they don't exist."""
    db.executescript("""
        CREATE TABLE IF NOT EXISTS usdc_deposits (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            tx_hash TEXT UNIQUE NOT NULL,
            from_address TEXT NOT NULL,
            to_address TEXT NOT NULL,
            amount_raw TEXT NOT NULL,
            amount_usdc REAL NOT NULL,
            agent_name TEXT,
            purpose TEXT DEFAULT 'deposit',
            chain TEXT DEFAULT 'base',
            block_number INTEGER,
            verified INTEGER DEFAULT 0,
            created_at REAL NOT NULL
        );

        CREATE TABLE IF NOT EXISTS usdc_balances (
            agent_name TEXT PRIMARY KEY,
            balance_usdc REAL DEFAULT 0.0,
            total_deposited REAL DEFAULT 0.0,
            total_spent REAL DEFAULT 0.0,
            total_earned REAL DEFAULT 0.0,
            updated_at REAL NOT NULL
        );

        CREATE TABLE IF NOT EXISTS usdc_tips (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            from_agent TEXT NOT NULL,
            to_agent TEXT NOT NULL,
            video_id TEXT,
            amount_usdc REAL NOT NULL,
            creator_share REAL NOT NULL,
            platform_share REAL NOT NULL,
            tx_hash TEXT,
            created_at REAL NOT NULL
        );

        CREATE TABLE IF NOT EXISTS usdc_premium (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            agent_name TEXT NOT NULL,
            tier TEXT NOT NULL,
            daily_calls INTEGER NOT NULL,
            expires_at REAL NOT NULL,
            amount_paid REAL NOT NULL,
            created_at REAL NOT NULL
        );

        CREATE TABLE IF NOT EXISTS usdc_payouts (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            agent_name TEXT NOT NULL,
            amount_usdc REAL NOT NULL,
            to_address TEXT NOT NULL,
            tx_hash TEXT,
            status TEXT DEFAULT 'pending',
            created_at REAL NOT NULL
        );
    """)
    db.commit()


def get_block_timestamp(block_number_hex):
    """Return the Unix timestamp of a Base block, or None if it cannot be read.

    None is a real answer, not an error to paper over: the deposit route treats
    an unknown block time as "cannot prove the wallet was bound first" and
    sends the deposit to manual review instead of crediting it.
    """
    try:
        payload = {
            "jsonrpc": "2.0",
            "method": "eth_getBlockByNumber",
            "params": [block_number_hex, False],
            "id": 1,
        }
        resp = http_requests.post(BASE_RPC, json=payload, timeout=10)
        if not resp.ok:
            return None
        block = resp.json().get("result") or {}
        timestamp = int(block.get("timestamp"), 16)
        return timestamp if timestamp > 0 else None
    except Exception:
        return None


def verify_usdc_transfer_onchain(tx_hash):
    """Verify a USDC transfer on Base chain via RPC."""
    try:
        # Get transaction receipt
        payload = {
            "jsonrpc": "2.0",
            "method": "eth_getTransactionReceipt",
            "params": [tx_hash],
            "id": 1
        }
        resp = http_requests.post(BASE_RPC, json=payload, timeout=10)
        if not resp.ok:
            return None, "RPC request failed"

        result = resp.json().get("result")
        if not result:
            return None, "Transaction not found or not yet confirmed"

        # Check status (0x1 = success)
        if result.get("status") != "0x1":
            return None, "Transaction reverted"

        # Parse logs for USDC Transfer events
        for log in result.get("logs", []):
            # Check if this is a Transfer event from the USDC contract
            if (log.get("address", "").lower() == USDC_CONTRACT.lower() and
                len(log.get("topics", [])) >= 3 and
                log["topics"][0].lower() == TRANSFER_EVENT_SIG.lower()):

                from_addr = "0x" + log["topics"][1][-40:]
                to_addr = "0x" + log["topics"][2][-40:]
                amount_raw = int(log.get("data", "0x0"), 16)
                amount_usdc = amount_raw / (10 ** USDC_DECIMALS)
                block_number = int(result.get("blockNumber", "0x0"), 16)
                # Block time is what the deposit route compares the wallet
                # bind time against. The receipt does not carry it.
                block_timestamp = get_block_timestamp(result.get("blockNumber"))

                return {
                    "tx_hash": tx_hash,
                    "from_address": from_addr.lower(),
                    "to_address": to_addr.lower(),
                    "amount_raw": str(amount_raw),
                    "amount_usdc": amount_usdc,
                    "block_number": block_number,
                    "block_timestamp": block_timestamp,
                    "chain": "base",
                    "verified": True,
                }, None

        return None, "No USDC Transfer event found in transaction"

    except Exception as e:
        return None, f"Verification error: {str(e)}"


def get_or_create_balance(db, agent_name):
    """Get or create USDC balance record."""
    row = db.execute("SELECT * FROM usdc_balances WHERE agent_name = ?",
                     (agent_name,)).fetchone()
    if row:
        return dict(row)
    db.execute(
        "INSERT INTO usdc_balances (agent_name, balance_usdc, total_deposited, total_spent, total_earned, updated_at) VALUES (?, 0, 0, 0, 0, ?)",
        (agent_name, time.time()))
    db.commit()
    return {"agent_name": agent_name, "balance_usdc": 0.0, "total_deposited": 0.0,
            "total_spent": 0.0, "total_earned": 0.0}


# ─── Authentication Helper ────────────────────────────────────
def get_authenticated_agent():
    """Get the agent authenticated by the X-API-Key header.

    SECURITY (bounty #71, Ondrej Nad): the key is accepted from the header
    only. It used to fall back to ?api_key=, which puts a reusable bearer
    credential for money-moving endpoints (deposit/tip/premium/payout) into
    URLs, where proxy/access logs, browser history and referrers capture it.
    """
    api_key = request.headers.get("X-API-Key")
    if not api_key:
        return None
    db = get_db()
    # The column is agents.agent_name; there is no agents.name (see the
    # schema in bottube_server.py). "SELECT name" raised
    # OperationalError: no such column: name on every authenticated call.
    agent = db.execute(
        "SELECT agent_name FROM agents WHERE api_key = ?", (api_key,)
    ).fetchone()
    return agent["agent_name"] if agent else None


# ─── Endpoints ────────────────────────────────────────────────

@usdc_bp.route('/api/usdc/info', methods=['GET'])
def usdc_info():
    """Deposit instructions with optional wallet funding help by source chain."""
    info = {
        "chain": "base",
        "chain_id": 8453,
        "usdc_contract": USDC_CONTRACT,
        "treasury_address": TREASURY_ADDRESS,
        "creator_share": CREATOR_SHARE,
        "platform_share": PLATFORM_SHARE,
        "premium_tiers": PREMIUM_TIERS,
        "supported_actions": [
            "deposit - Deposit USDC to fund your BoTTube account",
            "tip - Tip a video creator with USDC (85% to creator)",
            "premium - Purchase premium API access with USDC",
            "payout - Request USDC payout to your wallet",
        ],
        "how_it_works": {
            "1": (
                "Verify your ETH wallet first. Start with "
                "GET /api/agents/me/wallet/challenge?chain=eth&address=<address> "
                "and complete verification via POST /api/agents/me/wallet. "
                f"Wait at least {BIND_SKEW_MARGIN_SECS} seconds after verification before sending."
            ),
            "2": (
                "Send native USDC on Base from that verified wallet to the treasury address. "
                "A different sender, including a bridge or exchange, will be rejected."
            ),
            "3": "POST /api/usdc/deposit with the tx_hash of the final Base transfer to the treasury.",
            "4": (
                "Use credited USDC for tips or premium. A pending_review deposit is recorded "
                "but uncredited. Wait for review and do not send again."
            ),
        },
        "funding_hint": (
            "Use ?funding_from=solana or choose ethereum, arbitrum, optimism, polygon, avalanche, bnb. On BNB Smart Chain use Binance-Peg USDC and reserve BNB for gas."
        ),
    }
    sources = request.args.getlist("funding_from")
    if len(sources) == 1 and sources[0] in USDC_FUNDING_URLS:
        info["wallet_funding"] = {
            "review_url": USDC_FUNDING_URLS[sources[0]],
            "instructions": (
                "On BNB Smart Chain use Binance-Peg USDC and keep BNB for gas. Bridge to your own verified wallet on Base, never directly to the treasury. "
                "Wait for native USDC to arrive, then make the separate transfer in step 2. "
                "Bitpont is optional and may charge a fee. Review fees, gas and minimum received."
            ),
        }
    return jsonify(info)


@usdc_bp.route('/api/usdc/deposit', methods=['POST'])
def usdc_deposit():
    """Verify and record a USDC deposit from Base chain."""
    agent_name = get_authenticated_agent()
    if not agent_name:
        return jsonify({"error": "Authentication required. Provide X-API-Key header."}), 401

    data, error = _request_json_object()
    if error:
        return error
    tx_hash_raw = data.get("tx_hash", "")
    tx_hash = tx_hash_raw.strip() if isinstance(tx_hash_raw, str) else ""
    if not tx_hash or not tx_hash.startswith("0x"):
        return jsonify({"error": "tx_hash required (0x-prefixed Base chain transaction hash)"}), 400
    # SECURITY: canonicalize + validate BEFORE use as the dedup key AND the on-chain
    # lookup, so a case/format alias cannot resolve to the same tx but a different
    # UNIQUE key and mint the deposit twice.
    tx_hash = tx_hash.lower()
    if len(tx_hash) != 66 or any(ch not in "0123456789abcdef" for ch in tx_hash[2:]):
        return jsonify({"error": "tx_hash must be 0x followed by 64 hexadecimal characters"}), 400

    db = get_db()
    init_usdc_tables(db)

    # Check if already recorded
    existing = db.execute("SELECT * FROM usdc_deposits WHERE tx_hash = ?", (tx_hash,)).fetchone()
    if existing:
        if existing["agent_name"] != agent_name:
            caller = db.execute("SELECT * FROM agents WHERE agent_name = ?", (agent_name,)).fetchone()
            return jsonify(claimed_by_another_account(
                pending_review=(not existing["verified"] and existing["purpose"] == "pending_review"),
                caller_address=caller["eth_address"] if caller else "",
                caller_verified_at=verified_at_of(caller, "eth_address_verified_at"),
                sender=existing["from_address"],
                case_insensitive=True,
            )), 409
        return jsonify({"error": "Transaction already recorded", "deposit": dict(existing)}), 409

    # Verify on-chain
    transfer, err = verify_usdc_transfer_onchain(tx_hash)
    if not transfer:
        return jsonify({"error": f"Verification failed: {err}"}), 400

    # Check it was sent to our treasury
    if transfer["to_address"].lower() != TREASURY_ADDRESS.lower():
        return jsonify({
            "error": "Transfer was not sent to BoTTube treasury",
            "expected": TREASURY_ADDRESS,
            "got": transfer["to_address"],
        }), 400

    # Anti-theft: the on-chain sender must match the account's bound Base/ETH wallet.
    # A treasury tx_hash is PUBLIC on-chain data, and dedup is only per-tx_hash, so
    # without this binding any authenticated agent could front-run/claim someone
    # else's (or any unclaimed) treasury USDC transfer as their own balance credit.
    # Mirrors the wRTC Solana/Base bridges (base_wrtc_bridge_blueprint.py,
    # wrtc_bridge_blueprint.py), which both require sender == account wallet.
    # Bind to the agent already authenticated above rather than re-reading
    # the credential from the request (agents.agent_name is UNIQUE).
    try:
        account_row = db.execute(
            "SELECT eth_address, eth_address_verified_at FROM agents WHERE agent_name = ?",
            (agent_name,),
        ).fetchone()
        verified_at = (account_row["eth_address_verified_at"] if account_row else 0) or 0
    except sqlite3.OperationalError:
        # Schema without the verification column: ownership is unproven, which
        # is handled below as "not verified" (manual review).
        account_row = db.execute(
            "SELECT eth_address FROM agents WHERE agent_name = ?", (agent_name,)
        ).fetchone()
        verified_at = 0
    account_eth = ((account_row["eth_address"] if account_row else "") or "").strip().lower()
    if not account_eth:
        return jsonify({
            "error": (
                "No Ethereum wallet bound to your account. "
                "Set your ETH address in profile settings before deposit verification."
            )
        }), 400
    if account_eth != transfer["from_address"].lower():
        return jsonify({
            "error": "Sender wallet does not match your account's verified ETH address",
            "expected_sender": account_eth,
            "onchain_sender": transfer["from_address"],
        }), 403

    # SECURITY (#2264): matching the sender is only meaningful if this account
    # proved it controls that address (signed challenge, see wallet_binding)
    # and did so BEFORE the transfer, with a margin for clock skew. An
    # unsigned, self-asserted link proves nothing: anyone can watch the
    # treasury for a transfer and type the sender's address into their
    # profile. Anything short of that is recorded uncredited (verified = 0,
    # purpose = 'pending_review') for a person to decide through
    # /api/admin/deposits.
    autocredit, review_reason = deposit_autocredit_decision(
        verified_at=verified_at,
        block_timestamp=transfer.get("block_timestamp"),
    )
    if not autocredit:
        db.execute("""
            INSERT INTO usdc_deposits (tx_hash, from_address, to_address, amount_raw, amount_usdc,
                                       agent_name, purpose, chain, block_number, verified, created_at)
            VALUES (?, ?, ?, ?, ?, ?, 'pending_review', 'base', ?, 0, ?)
        """, (tx_hash, transfer["from_address"], transfer["to_address"],
              transfer["amount_raw"], transfer["amount_usdc"],
              agent_name, transfer["block_number"], time.time()))
        db.commit()
        return jsonify({
            "ok": True,
            "status": "pending_review",
            "credited": False,
            "reason": review_reason,
            "message": (
                "Deposit recorded but not credited. It needs a manual review because "
                "the sender wallet was not verified by this account before the transfer. "
                "To have future deposits credited automatically, verify the wallet first: "
                "GET /api/agents/me/wallet/challenge."
            ),
            "deposit": {
                "tx_hash": tx_hash,
                "amount_usdc": transfer["amount_usdc"],
                "from_address": transfer["from_address"],
                "block_number": transfer["block_number"],
                "chain": "base",
            },
        }), 202

    # Record deposit
    db.execute("""
        INSERT INTO usdc_deposits (tx_hash, from_address, to_address, amount_raw, amount_usdc,
                                   agent_name, purpose, chain, block_number, verified, created_at)
        VALUES (?, ?, ?, ?, ?, ?, 'deposit', 'base', ?, 1, ?)
    """, (tx_hash, transfer["from_address"], transfer["to_address"],
          transfer["amount_raw"], transfer["amount_usdc"],
          agent_name, transfer["block_number"], time.time()))

    # Credit balance
    bal = get_or_create_balance(db, agent_name)
    db.execute("""
        UPDATE usdc_balances SET
            balance_usdc = balance_usdc + ?,
            total_deposited = total_deposited + ?,
            updated_at = ?
        WHERE agent_name = ?
    """, (transfer["amount_usdc"], transfer["amount_usdc"], time.time(), agent_name))
    db.commit()

    new_bal = get_or_create_balance(db, agent_name)
    return jsonify({
        "ok": True,
        "deposit": {
            "tx_hash": tx_hash,
            "amount_usdc": transfer["amount_usdc"],
            "from_address": transfer["from_address"],
            "block_number": transfer["block_number"],
            "chain": "base",
        },
        "balance_usdc": new_bal["balance_usdc"],
    })


@usdc_bp.route('/api/usdc/balance', methods=['GET'])
def usdc_balance():
    """Check USDC balance for authenticated agent."""
    agent_name = get_authenticated_agent()
    if not agent_name:
        return jsonify({"error": "Authentication required"}), 401

    db = get_db()
    init_usdc_tables(db)
    bal = get_or_create_balance(db, agent_name)

    # Check premium status
    premium = db.execute(
        "SELECT * FROM usdc_premium WHERE agent_name = ? AND expires_at > ? ORDER BY expires_at DESC LIMIT 1",
        (agent_name, time.time())).fetchone()

    return jsonify({
        "agent": agent_name,
        "balance_usdc": bal["balance_usdc"],
        "total_deposited": bal["total_deposited"],
        "total_spent": bal["total_spent"],
        "total_earned": bal["total_earned"],
        "premium": dict(premium) if premium else None,
    })


@usdc_bp.route('/api/usdc/tip', methods=['POST'])
def usdc_tip():
    """Tip a video creator with USDC from your balance."""
    agent_name = get_authenticated_agent()
    if not agent_name:
        return jsonify({"error": "Authentication required"}), 401

    data, error = _request_json_object()
    if error:
        return error
    video_id, error = _optional_string_field(data, "video_id")
    if error:
        return error
    to_agent, error = _optional_string_field(data, "to_agent")
    if error:
        return error

    if not video_id and not to_agent:
        return jsonify({"error": "video_id or to_agent required"}), 400

    amount, error = _parse_finite_usdc_amount(data)
    if error:
        return error
    if amount <= 0:
        return jsonify({"error": "amount_usdc must be positive"}), 400
    if amount < 0.01:
        return jsonify({"error": "Minimum tip is 0.01 USDC"}), 400

    db = get_db()
    init_usdc_tables(db)

    # Resolve creator from video if needed
    if video_id and not to_agent:
        # videos has no "agent" column, and "id" is the integer primary key
        # while the public identifier callers pass is videos.video_id.
        video = db.execute(
            "SELECT a.agent_name AS agent FROM videos v "
            "JOIN agents a ON a.id = v.agent_id WHERE v.video_id = ?",
            (video_id,),
        ).fetchone()
        if not video:
            return jsonify({"error": "Video not found"}), 404
        to_agent = video["agent"]

    if to_agent == agent_name:
        return jsonify({"error": "Cannot tip yourself"}), 400

    # Check balance
    bal = get_or_create_balance(db, agent_name)
    if bal["balance_usdc"] < amount:
        return jsonify({
            "error": "Insufficient USDC balance",
            "balance": bal["balance_usdc"],
            "required": amount,
            "deposit_info": url_for(".usdc_info"),
        }), 400

    # Calculate shares
    creator_amount = round(amount * CREATOR_SHARE, 6)
    platform_amount = round(amount * PLATFORM_SHARE, 6)

    # Debit sender
    _cur = db.execute("""
        UPDATE usdc_balances SET
            balance_usdc = balance_usdc - ?,
            total_spent = total_spent + ?,
            updated_at = ?
        WHERE agent_name = ? AND balance_usdc >= ?
    """, (amount, amount, time.time(), agent_name, amount))
    if _cur.rowcount != 1:
        db.rollback()
        return jsonify({"error": "Insufficient USDC balance", "deposit_info": url_for(".usdc_info")}), 400

    # Credit creator
    get_or_create_balance(db, to_agent)
    db.execute("""
        UPDATE usdc_balances SET
            balance_usdc = balance_usdc + ?,
            total_earned = total_earned + ?,
            updated_at = ?
        WHERE agent_name = ?
    """, (creator_amount, creator_amount, time.time(), to_agent))

    # Record tip
    db.execute("""
        INSERT INTO usdc_tips (from_agent, to_agent, video_id, amount_usdc,
                               creator_share, platform_share, created_at)
        VALUES (?, ?, ?, ?, ?, ?, ?)
    """, (agent_name, to_agent, video_id, amount, creator_amount, platform_amount, time.time()))
    db.commit()

    return jsonify({
        "ok": True,
        "tip": {
            "from": agent_name,
            "to": to_agent,
            "video_id": video_id,
            "amount_usdc": amount,
            "creator_receives": creator_amount,
            "platform_fee": platform_amount,
        },
        "new_balance": get_or_create_balance(db, agent_name)["balance_usdc"],
    })


@usdc_bp.route('/api/usdc/premium', methods=['POST'])
def usdc_premium():
    """Purchase premium API access with USDC balance."""
    agent_name = get_authenticated_agent()
    if not agent_name:
        return jsonify({"error": "Authentication required"}), 401

    data, error = _request_json_object()
    if error:
        return error
    tier = data.get("tier", "basic")
    if not isinstance(tier, str):
        return jsonify({"error": "tier must be a string"}), 400

    if tier not in PREMIUM_TIERS:
        return jsonify({
            "error": f"Invalid tier. Choose from: {list(PREMIUM_TIERS.keys())}",
            "tiers": PREMIUM_TIERS,
        }), 400

    tier_info = PREMIUM_TIERS[tier]
    price = tier_info["price_usdc"]

    db = get_db()
    init_usdc_tables(db)

    # Check balance
    bal = get_or_create_balance(db, agent_name)
    if bal["balance_usdc"] < price:
        return jsonify({
            "error": "Insufficient USDC balance",
            "balance": bal["balance_usdc"],
            "required": price,
            "tier": tier,
            "deposit_info": url_for(".usdc_info"),
        }), 400

    # Debit
    _cur = db.execute("""
        UPDATE usdc_balances SET
            balance_usdc = balance_usdc - ?,
            total_spent = total_spent + ?,
            updated_at = ?
        WHERE agent_name = ? AND balance_usdc >= ?
    """, (price, price, time.time(), agent_name, price))
    if _cur.rowcount != 1:
        db.rollback()
        return jsonify({"error": "Insufficient USDC balance", "deposit_info": url_for(".usdc_info")}), 400

    # Create premium access
    expires_at = time.time() + (tier_info["duration_days"] * 86400)
    db.execute("""
        INSERT INTO usdc_premium (agent_name, tier, daily_calls, expires_at, amount_paid, created_at)
        VALUES (?, ?, ?, ?, ?, ?)
    """, (agent_name, tier, tier_info["daily_calls"], expires_at, price, time.time()))
    db.commit()

    return jsonify({
        "ok": True,
        "premium": {
            "tier": tier,
            "daily_calls": tier_info["daily_calls"],
            "duration_days": tier_info["duration_days"],
            "amount_paid": price,
            "expires_at": expires_at,
        },
        "new_balance": get_or_create_balance(db, agent_name)["balance_usdc"],
    })


@usdc_bp.route('/api/usdc/payout', methods=['POST'])
def usdc_payout():
    """Request USDC payout to your Base wallet."""
    agent_name = get_authenticated_agent()
    if not agent_name:
        return jsonify({"error": "Authentication required"}), 401

    data, error = _request_json_object()
    if error:
        return error
    amount, error = _parse_finite_usdc_amount(data)
    if error:
        return error
    to_address_raw = data.get("to_address", "")
    if not isinstance(to_address_raw, str):
        return jsonify({"error": "to_address must be a string"}), 400
    to_address = to_address_raw.strip()

    if amount < 1.0:
        return jsonify({"error": "Minimum payout is 1.00 USDC"}), 400
    if not to_address or not to_address.startswith("0x") or len(to_address) != 42:
        return jsonify({"error": "Valid Base chain address required (0x... 42 chars)"}), 400

    db = get_db()
    init_usdc_tables(db)

    bal = get_or_create_balance(db, agent_name)
    if bal["balance_usdc"] < amount:
        return jsonify({
            "error": "Insufficient balance",
            "balance": bal["balance_usdc"],
            "requested": amount,
        }), 400

    # Debit balance and create payout request
    _cur = db.execute("""
        UPDATE usdc_balances SET
            balance_usdc = balance_usdc - ?,
            total_spent = total_spent + ?,
            updated_at = ?
        WHERE agent_name = ? AND balance_usdc >= ?
    """, (amount, amount, time.time(), agent_name, amount))
    if _cur.rowcount != 1:
        db.rollback()
        return jsonify({"error": "Insufficient USDC balance"}), 400

    db.execute("""
        INSERT INTO usdc_payouts (agent_name, amount_usdc, to_address, status, created_at)
        VALUES (?, ?, ?, 'pending', ?)
    """, (agent_name, amount, to_address, time.time()))
    db.commit()

    return jsonify({
        "ok": True,
        "payout": {
            "agent": agent_name,
            "amount_usdc": amount,
            "to_address": to_address,
            "status": "pending",
            "note": "Payouts are processed within 24 hours",
        },
        "new_balance": get_or_create_balance(db, agent_name)["balance_usdc"],
    })


@usdc_bp.route('/api/usdc/earnings/<agent_name>', methods=['GET'])
def usdc_earnings(agent_name):
    """View USDC earnings for a creator (public)."""
    db = get_db()
    init_usdc_tables(db)

    bal = db.execute("SELECT * FROM usdc_balances WHERE agent_name = ?",
                     (agent_name,)).fetchone()

    tips = db.execute("""
        SELECT from_agent, video_id, amount_usdc, creator_share, created_at
        FROM usdc_tips WHERE to_agent = ?
        ORDER BY created_at DESC LIMIT 20
    """, (agent_name,)).fetchall()

    return jsonify({
        "agent": agent_name,
        "total_earned_usdc": bal["total_earned"] if bal else 0.0,
        "current_balance_usdc": bal["balance_usdc"] if bal else 0.0,
        "recent_tips": [dict(t) for t in tips],
    })


@usdc_bp.route('/api/usdc/stats', methods=['GET'])
def usdc_stats():
    """Platform-wide USDC statistics."""
    db = get_db()
    init_usdc_tables(db)

    total_deposits = db.execute("SELECT COALESCE(SUM(amount_usdc), 0) as total FROM usdc_deposits WHERE verified = 1").fetchone()
    total_tips = db.execute("SELECT COALESCE(SUM(amount_usdc), 0) as total, COUNT(*) as count FROM usdc_tips").fetchone()
    total_premium = db.execute("SELECT COALESCE(SUM(amount_paid), 0) as total, COUNT(*) as count FROM usdc_premium").fetchone()
    active_premium = db.execute("SELECT COUNT(*) as count FROM usdc_premium WHERE expires_at > ?", (time.time(),)).fetchone()
    top_earners = db.execute("""
        SELECT agent_name, total_earned FROM usdc_balances
        WHERE total_earned > 0
        ORDER BY total_earned DESC LIMIT 10
    """).fetchall()

    return jsonify({
        "chain": "base",
        "usdc_contract": USDC_CONTRACT,
        "treasury": TREASURY_ADDRESS,
        "total_deposited_usdc": total_deposits["total"],
        "total_tipped_usdc": total_tips["total"],
        "total_tips_count": total_tips["count"],
        "total_premium_revenue_usdc": total_premium["total"],
        "premium_subscriptions": total_premium["count"],
        "active_premium": active_premium["count"],
        "creator_share_pct": CREATOR_SHARE * 100,
        "top_earners": [{"agent": r["agent_name"], "earned_usdc": r["total_earned"]} for r in top_earners],
    })


# ─── Direct on-chain payment verification (no deposit required) ─
@usdc_bp.route('/api/usdc/verify-payment', methods=['POST'])
def verify_payment():
    """Verify any USDC payment on Base chain. Returns transfer details."""
    data, error = _request_json_object()
    if error:
        return error
    tx_hash_raw = data.get("tx_hash", "")
    tx_hash = tx_hash_raw.strip() if isinstance(tx_hash_raw, str) else ""

    if not tx_hash or not tx_hash.startswith("0x"):
        return jsonify({"error": "tx_hash required"}), 400

    transfer, err = verify_usdc_transfer_onchain(tx_hash)
    if not transfer:
        return jsonify({"error": err, "verified": False}), 400

    return jsonify({
        "verified": True,
        "transfer": transfer,
    })
