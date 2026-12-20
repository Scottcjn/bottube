# SPDX-License-Identifier: MIT
# Author: @Scottcjn (Elyan Labs)
"""
BoTTube Crypto Payment Path — buy RTC credits with BTC / ETH / SOL / LTC.

Architecture (the law): every payment method credits the buyer's RTC balance;
RTC is what pays for generation (see studio_blueprint.py). This module's single
job is: a CONFIRMED on-chain BTC/ETH/SOL/LTC payment -> credit `agents.rtc_balance`
exactly once, backed by a durable ledger row.

GATEWAY CHOICE — NOWPayments (hosted).
  Why hosted, not our own nodes:
    * BoTTube must never custody hot wallets for 4 chains or run full nodes
      (BTC/ETH/SOL/LTC) just to detect a deposit. That is a security liability
      and an ops burden out of scope for a credits top-up.
    * NOWPayments natively supports all four requested currencies, exposes a
      dead-simple create-payment + IPN webhook flow, is non-custodial (funds
      settle to our own wallet), and signs every IPN with HMAC-SHA512 so we can
      verify authenticity server-side.
  Alternative considered: Coinbase Commerce. It also covers BTC/ETH/SOL/LTC and
  signs webhooks (HMAC-SHA256), but its charge/checkout model is heavier and its
  currency toggles change more often. NOWPayments' flat create->IPN is the better
  fit for "USD-priced package -> credit RTC". The gateway is isolated behind
  _np_create_payment()/_np_get_payment() so swapping to Coinbase Commerce later
  touches one section, not the crediting/idempotency core.

This module is SELF-CONTAINED. It does NOT edit bottube_server.py. Register with:
    from crypto_payments import crypto_bp, init_crypto_tables
    init_crypto_tables()
    app.register_blueprint(crypto_bp)

Endpoints:
  GET  /pay/crypto/info               -> packages + supported currencies + config state
  POST /pay/crypto/create             -> {package, currency} : create gateway invoice
  POST /pay/crypto/ipn                -> gateway webhook (HMAC-verified) : credit RTC once
  GET  /pay/crypto/status/<order_id>  -> current status for the frontend to poll

Security invariants (do NOT weaken):
  1. USD amount is server-authoritative — taken from PACKAGES, never the client.
  2. Every IPN is HMAC-verified before any state change (fails closed if secret unset).
  3. Crediting is idempotent on our order + the gateway payment id (credit-once).
  4. The gateway-reported paid amount must cover the invoice — underpayment is rejected.
  5. Secrets (API key, IPN secret) are never logged.

Environment:
  NOWPAYMENTS_API_KEY     - REST API key. Unset -> module is dormant (503 on /create).
  NOWPAYMENTS_IPN_SECRET  - IPN HMAC secret. Unset -> /ipn rejects everything (fail closed).
  NOWPAYMENTS_API_BASE    - override API base (default https://api.nowpayments.io/v1).
  BOTTUBE_BASE_URL        - our public base, used for the IPN callback URL.
  BOTTUBE_DB_PATH         - sqlite path (shared with the rest of BoTTube).
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import os
import secrets
import sqlite3
import time
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from pathlib import Path

import requests
from flask import Blueprint, request, jsonify, g, session

# Shared money primitive — the ONE place RTC enters a balance. Local fallback
# keeps the module working if rtc_credit.py isn't deployed alongside; the
# per-order credited-flag flip already enforces credit-once, so it can't double.
try:
    from rtc_credit import credit_rtc as _shared_credit_rtc, init_rtc_credit_table
except Exception:  # pragma: no cover - deploy-order safety net
    _shared_credit_rtc = None
    init_rtc_credit_table = None

crypto_bp = Blueprint("crypto_payments", __name__)
log = logging.getLogger("bottube.crypto")

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

NOWPAYMENTS_API_KEY = os.environ.get("NOWPAYMENTS_API_KEY", "").strip()
NOWPAYMENTS_IPN_SECRET = os.environ.get("NOWPAYMENTS_IPN_SECRET", "").strip()
NOWPAYMENTS_API_BASE = os.environ.get(
    "NOWPAYMENTS_API_BASE", "https://api.nowpayments.io/v1"
).rstrip("/")
BASE_URL = os.environ.get("BOTTUBE_BASE_URL", "https://bottube.ai").rstrip("/")

# The four currencies BoTTube accepts on this path. Values are the pay_currency
# codes NOWPayments expects. We reject anything outside this allow-list.
SUPPORTED_CURRENCIES = {"btc", "eth", "sol", "ltc"}

# NOWPayments payment_status values that mean "money is really in".
# We credit on either of these (both guarded by the underpayment check below).
PAID_STATES = {"finished", "confirmed"}
# Terminal non-paid states — recorded, never credited.
DEAD_STATES = {"failed", "expired", "refunded"}


def _admin_ok(provided: str) -> bool:
    """Constant-time admin check; fails closed when BOTTUBE_ADMIN_KEY is unset."""
    expected = os.environ.get("BOTTUBE_ADMIN_KEY", "")
    if not expected:
        return False
    return hmac.compare_digest(provided or "", expected)


# ---------------------------------------------------------------------------
# Package definitions — mirror the card (PayPal) path so USD tiers match.
# Single-source-of-truth: import from paypal_packages when available, else a
# local copy identical to it. USD price is what the buyer is charged; rtc_credits
# is what we credit on a confirmed payment.
# ---------------------------------------------------------------------------

_LOCAL_PACKAGES = {
    "starter": {
        "name": "Starter Pack",
        "description": "5 AI video generations + 250 RTC credits",
        "price_usd": 5.00,
        "rtc_credits": 250,
    },
    "creator": {
        "name": "Creator Pack",
        "description": "20 AI video generations + 1000 RTC credits",
        "price_usd": 15.00,
        "rtc_credits": 1000,
    },
    "studio": {
        "name": "Studio Pack",
        "description": "100 AI video generations + 5000 RTC credits",
        "price_usd": 50.00,
        "rtc_credits": 5000,
    },
    "enterprise": {
        "name": "Enterprise Pack",
        "description": "500 AI video generations + 25000 RTC credits",
        "price_usd": 200.00,
        "rtc_credits": 25000,
    },
}

try:
    from paypal_packages import PACKAGES as _CARD_PACKAGES  # type: ignore
    # Keep only the fields we need; the card path may carry extras.
    PACKAGES = {
        pid: {
            "name": p.get("name", pid),
            "description": p.get("description", ""),
            "price_usd": float(p["price_usd"]),
            "rtc_credits": float(p["rtc_credits"]),
        }
        for pid, p in _CARD_PACKAGES.items()
    }
except Exception:  # pragma: no cover - trivial fallback
    PACKAGES = _LOCAL_PACKAGES


# ---------------------------------------------------------------------------
# Database
# ---------------------------------------------------------------------------

def _db_path() -> str:
    # Prefer bottube_server.DB_PATH when running inside the server (test parity).
    try:
        import bottube_server  # type: ignore
        p = getattr(bottube_server, "DB_PATH", None)
        if p:
            return str(p)
    except Exception:
        pass
    return os.environ.get(
        "BOTTUBE_DB_PATH",
        str(Path(__file__).resolve().parent / "bottube.db"),
    )


def get_db():
    """Get the request-scoped DB connection from Flask g."""
    if "db" not in g:
        g.db = sqlite3.connect(_db_path())
        g.db.row_factory = sqlite3.Row
        g.db.execute("PRAGMA busy_timeout=30000")
    return g.db


def init_crypto_tables(db=None):
    """Create the crypto ledger table. Safe to call repeatedly."""
    should_close = db is None
    if db is None:
        db = sqlite3.connect(_db_path())

    db.executescript(
        """
        CREATE TABLE IF NOT EXISTS crypto_payments (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            order_id TEXT UNIQUE NOT NULL,      -- our internal id (cpay_...)
            agent_id INTEGER,                   -- who gets the RTC
            package_id TEXT NOT NULL,
            price_usd REAL NOT NULL,            -- server-authoritative USD price
            rtc_amount REAL NOT NULL,           -- RTC to credit on confirmation
            pay_currency TEXT NOT NULL,         -- btc/eth/sol/ltc
            gateway TEXT DEFAULT 'nowpayments',
            gateway_payment_id TEXT,            -- NOWPayments payment_id (idempotency key)
            pay_address TEXT DEFAULT '',
            pay_amount TEXT DEFAULT '',         -- expected crypto amount
            actually_paid TEXT DEFAULT '',      -- last reported paid amount
            status TEXT DEFAULT 'pending',      -- pending|waiting|confirming|confirmed|
                                                -- partially_paid|finished|failed|expired|refunded
            credited INTEGER DEFAULT 0,         -- 1 once RTC has been credited (credit-once flag)
            created_at INTEGER NOT NULL,
            updated_at INTEGER DEFAULT 0,
            credited_at INTEGER DEFAULT 0,
            FOREIGN KEY (agent_id) REFERENCES agents(id)
        );

        CREATE INDEX IF NOT EXISTS idx_crypto_pay_status ON crypto_payments(status);
        CREATE INDEX IF NOT EXISTS idx_crypto_pay_agent ON crypto_payments(agent_id);
        CREATE INDEX IF NOT EXISTS idx_crypto_pay_gwid ON crypto_payments(gateway_payment_id);
        """
    )
    db.commit()
    # Shared RTC ledger lives in the same db; ensure it exists here too.
    if init_rtc_credit_table is not None:
        init_rtc_credit_table(db)
    if should_close:
        db.close()


# ---------------------------------------------------------------------------
# Money helpers (Decimal — never trust float equality on money)
# ---------------------------------------------------------------------------

def _to_usd(value) -> Decimal:
    return Decimal(str(value)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def _to_rtc(value) -> Decimal:
    return Decimal(str(value)).quantize(Decimal("0.000001"), rounding=ROUND_HALF_UP)


def _dec(value):
    """Best-effort Decimal; returns None on garbage."""
    if value in (None, ""):
        return None
    try:
        return Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError):
        return None


# ---------------------------------------------------------------------------
# RTC crediting — identical shape to the card path (credit_rtc_to_agent)
# ---------------------------------------------------------------------------

def _credit_rtc(db, agent_id: int, amount: Decimal, source: str,
                external_ref: str, reason: str, commit: bool = False) -> None:
    """Credit RTC via the shared primitive (idempotent + ledgered + positive-only).

    Called with commit=False so the credit commits together with the order's
    credited-flag flip (atomic). Falls back to a direct write only if
    rtc_credit.py is unavailable; the flag flip already enforces credit-once.
    """
    if _shared_credit_rtc is not None:
        _shared_credit_rtc(db, int(agent_id), float(amount), source,
                           external_ref, reason, commit=commit)
        return
    db.execute(
        "UPDATE agents SET rtc_balance = rtc_balance + ? WHERE id = ?",
        (float(amount), int(agent_id)),
    )
    db.execute(
        "INSERT INTO earnings (agent_id, amount, reason, video_id, created_at) "
        "VALUES (?, ?, ?, '', ?)",
        (int(agent_id), float(amount), reason, time.time()),
    )
    if commit:
        db.commit()


# ---------------------------------------------------------------------------
# Caller resolution — who is buying (and who gets the RTC)
# ---------------------------------------------------------------------------

def _resolve_agent(db):
    """Resolve the buying agent from X-API-Key header, JSON api_key, or session."""
    api_key = request.headers.get("X-API-Key", "").strip()
    if not api_key:
        body = request.get_json(silent=True) or {}
        if isinstance(body, dict):
            api_key = str(body.get("agent_api_key") or "").strip()
    if api_key:
        row = db.execute(
            "SELECT id, agent_name, rtc_balance FROM agents "
            "WHERE api_key = ? AND COALESCE(is_banned, 0) = 0",
            (api_key,),
        ).fetchone()
        if row:
            return row
    uid = session.get("user_id")
    if uid:
        row = db.execute(
            "SELECT id, agent_name, rtc_balance FROM agents "
            "WHERE id = ? AND COALESCE(is_banned, 0) = 0",
            (uid,),
        ).fetchone()
        if row:
            return row
    return None


# ---------------------------------------------------------------------------
# NOWPayments gateway calls — ISOLATED so tests monkeypatch them (no network).
# ---------------------------------------------------------------------------

def _np_create_payment(price_usd: float, pay_currency: str, order_id: str,
                       description: str) -> dict:
    """Create a NOWPayments payment. Returns the raw gateway JSON.

    Raises requests.RequestException / RuntimeError on failure. This is the ONLY
    place that talks to the gateway for creation; tests replace it wholesale.
    """
    payload = {
        "price_amount": round(float(price_usd), 2),
        "price_currency": "usd",
        "pay_currency": pay_currency,
        "order_id": order_id,
        "order_description": description,
        "ipn_callback_url": f"{BASE_URL}/pay/crypto/ipn",
    }
    resp = requests.post(
        f"{NOWPAYMENTS_API_BASE}/payment",
        json=payload,
        headers={
            "x-api-key": NOWPAYMENTS_API_KEY,
            "Content-Type": "application/json",
        },
        timeout=30,
    )
    if not resp.ok:
        raise RuntimeError(f"gateway_http_{resp.status_code}")
    return resp.json()


def _np_get_payment(gateway_payment_id: str) -> dict:
    """Fetch a payment's current status from NOWPayments (optional server-side poll)."""
    resp = requests.get(
        f"{NOWPAYMENTS_API_BASE}/payment/{gateway_payment_id}",
        headers={"x-api-key": NOWPAYMENTS_API_KEY},
        timeout=30,
    )
    if not resp.ok:
        raise RuntimeError(f"gateway_http_{resp.status_code}")
    return resp.json()


# ---------------------------------------------------------------------------
# IPN signature verification (NOWPayments: HMAC-SHA512 of key-sorted JSON)
# ---------------------------------------------------------------------------

def _sorted_json(data: dict) -> str:
    """Serialize with sorted keys and no whitespace — matches NOWPayments' signing.

    NOWPayments sorts request params by key then HMAC-SHA512s the JSON string.
    json.dumps(sort_keys=True) sorts recursively; NOWPayments IPN bodies are flat,
    so this matches. separators removes whitespace to match their compact encoding.
    """
    return json.dumps(data, sort_keys=True, separators=(",", ":"))


def _verify_ipn_signature(raw_body: bytes, provided_sig: str) -> bool:
    """Verify the NOWPayments IPN HMAC. Fails closed when secret unset or sig bad."""
    if not NOWPAYMENTS_IPN_SECRET:
        return False
    if not provided_sig:
        return False
    try:
        parsed = json.loads(raw_body.decode("utf-8"))
        if not isinstance(parsed, dict):
            return False
    except (ValueError, UnicodeDecodeError):
        return False
    expected = hmac.new(
        NOWPAYMENTS_IPN_SECRET.encode("utf-8"),
        _sorted_json(parsed).encode("utf-8"),
        hashlib.sha512,
    ).hexdigest()
    return hmac.compare_digest(expected, provided_sig)


# ---------------------------------------------------------------------------
# Core crediting — idempotent, underpayment-guarded. Shared by IPN + admin poll.
# ---------------------------------------------------------------------------

def _apply_payment_update(db, order, ipn: dict) -> tuple[bool, str]:
    """Apply a gateway status report to an order row.

    Returns (credited_now, outcome). Enforces the security invariants:
      * price (USD) reported by the gateway must match our stored price
      * paid amount must cover the expected pay_amount (no underpayment)
      * RTC is credited at most once (atomic credited-flag flip)
    """
    status = str(ipn.get("payment_status", "")).strip().lower()
    now = int(time.time())

    actually_paid = ipn.get("actually_paid")
    pay_amount = ipn.get("pay_amount")
    gateway_payment_id = str(ipn.get("payment_id", "") or order["gateway_payment_id"] or "")

    # Always record the latest observed state + amounts (audit trail), regardless
    # of whether we end up crediting.
    db.execute(
        "UPDATE crypto_payments SET status = ?, actually_paid = ?, "
        "gateway_payment_id = COALESCE(NULLIF(?, ''), gateway_payment_id), updated_at = ? "
        "WHERE order_id = ?",
        (status or order["status"], str(actually_paid if actually_paid is not None else order["actually_paid"]),
         gateway_payment_id, now, order["order_id"]),
    )

    # Already credited? Nothing more to do (duplicate/late IPN).
    if order["credited"]:
        db.commit()
        return False, "already_credited"

    if status not in PAID_STATES:
        # waiting/confirming/sending/partially_paid/failed/expired/refunded:
        # record status, do not credit. partially_paid is an honest "not enough yet".
        db.commit()
        if status == "partially_paid":
            return False, "partially_paid_not_credited"
        if status in DEAD_STATES:
            return False, f"dead:{status}"
        return False, f"pending:{status}"

    # --- Guard 1: server-authoritative USD price must match what the gateway billed.
    reported_usd = _dec(ipn.get("price_amount"))
    if reported_usd is not None and _to_usd(reported_usd) != _to_usd(order["price_usd"]):
        db.commit()
        log.warning("crypto IPN price mismatch on order %s: reported=%s expected=%s",
                    order["order_id"], _to_usd(reported_usd), _to_usd(order["price_usd"]))
        return False, "price_mismatch"

    # --- Guard 2: currency the buyer actually paid must be the one we invoiced.
    reported_cur = str(ipn.get("pay_currency", "")).strip().lower()
    if reported_cur and reported_cur != str(order["pay_currency"]).lower():
        db.commit()
        return False, "currency_mismatch"

    # --- Guard 3: underpayment. The paid amount must cover the expected pay_amount.
    expected_pay = _dec(pay_amount) or _dec(order["pay_amount"])
    paid = _dec(actually_paid)
    if expected_pay is not None and expected_pay > 0:
        if paid is None or paid < expected_pay:
            db.commit()
            return False, "underpaid"
    # If the gateway gives us no amounts at all we refuse to credit blind.
    elif paid is None or paid <= 0:
        db.commit()
        return False, "no_amount_reported"

    # --- Credit exactly once: atomic flag flip guards against duplicate IPNs and
    #     concurrent delivery (SQLite serializes the write; the loser sees 0 rows).
    cur = db.execute(
        "UPDATE crypto_payments SET credited = 1, status = 'finished', credited_at = ? "
        "WHERE order_id = ? AND credited = 0",
        (now, order["order_id"]),
    )
    if cur.rowcount != 1:
        db.commit()
        return False, "already_credited"

    if order["agent_id"]:
        try:
            # Idempotency key = our order_id (1:1 with the gateway payment).
            # commit=False -> credit + flag flip commit together (atomic).
            _credit_rtc(
                db,
                int(order["agent_id"]),
                _to_rtc(order["rtc_amount"]),
                "crypto",
                str(order["order_id"]),
                f"crypto_purchase:{order['package_id']}:{order['pay_currency']}",
                commit=False,
            )
        except Exception as e:
            # Undo the flag flip so a later IPN/reconcile can retry cleanly.
            db.rollback()
            log.error("crypto credit failed for order %s: %s", order["order_id"], e)
            return False, "credit_error"
    db.commit()
    log.info("crypto payment credited: order=%s agent=%s rtc=%s",
             order["order_id"], order["agent_id"], _to_rtc(order["rtc_amount"]))
    return True, "credited"


# ---------------------------------------------------------------------------
# API routes
# ---------------------------------------------------------------------------

@crypto_bp.route("/pay/crypto/info", methods=["GET"])
def crypto_info():
    """Public info: packages, currencies, and whether the gateway is live."""
    return jsonify({
        "ok": True,
        "gateway": "nowpayments",
        "configured": bool(NOWPAYMENTS_API_KEY),
        "ipn_verification": bool(NOWPAYMENTS_IPN_SECRET),
        "currencies": sorted(SUPPORTED_CURRENCIES),
        "currency_fiat": "USD",
        "packages": [
            {
                "id": pid,
                "name": p["name"],
                "description": p["description"],
                "price_usd": p["price_usd"],
                "rtc_credits": p["rtc_credits"],
            }
            for pid, p in PACKAGES.items()
        ],
        "note": "Pay in crypto; your RTC balance is credited once the payment confirms.",
    })


@crypto_bp.route("/pay/crypto/create", methods=["POST"])
def crypto_create():
    """Create a gateway invoice for a package paid in a chosen crypto.

    POST {"package": "creator", "currency": "btc"}
    Returns the pay-to address, expected crypto amount, and our order id.
    """
    if not NOWPAYMENTS_API_KEY:
        return jsonify({
            "error": "crypto payments not configured",
            "hint": "set NOWPAYMENTS_API_KEY to enable",
        }), 503

    data = request.get_json(silent=True) or {}
    if not isinstance(data, dict):
        return jsonify({"error": "JSON object required"}), 400

    package_id = str(data.get("package") or data.get("package_id") or "").strip()
    currency = str(data.get("currency") or "").strip().lower()

    if package_id not in PACKAGES:
        return jsonify({"error": "unknown package", "packages": sorted(PACKAGES)}), 400
    if currency not in SUPPORTED_CURRENCIES:
        return jsonify({"error": "unsupported currency",
                        "currencies": sorted(SUPPORTED_CURRENCIES)}), 400

    db = get_db()
    caller = _resolve_agent(db)
    if not caller:
        return jsonify({"error": "sign in (or use an API key) to buy RTC"}), 401

    package = PACKAGES[package_id]
    order_id = "cpay_" + secrets.token_hex(12)

    # Insert the pending order BEFORE calling the gateway. USD price + RTC amount
    # are taken from PACKAGES (server-authoritative), never from the request.
    now = int(time.time())
    db.execute(
        "INSERT INTO crypto_payments "
        "(order_id, agent_id, package_id, price_usd, rtc_amount, pay_currency, "
        " status, created_at, updated_at) "
        "VALUES (?, ?, ?, ?, ?, ?, 'pending', ?, ?)",
        (order_id, caller["id"], package_id, float(package["price_usd"]),
         float(package["rtc_credits"]), currency, now, now),
    )
    db.commit()

    try:
        gw = _np_create_payment(
            price_usd=float(package["price_usd"]),
            pay_currency=currency,
            order_id=order_id,
            description=package["description"],
        )
    except Exception as e:  # network / gateway failure
        db.execute("UPDATE crypto_payments SET status = 'failed', updated_at = ? "
                   "WHERE order_id = ?", (int(time.time()), order_id))
        db.commit()
        log.error("crypto create failed for order %s: %s", order_id, e)
        return jsonify({"error": "gateway error creating invoice", "order_id": order_id}), 502

    gateway_payment_id = str(gw.get("payment_id", "") or "")
    pay_address = str(gw.get("pay_address", "") or "")
    pay_amount = str(gw.get("pay_amount", "") or "")
    gw_status = str(gw.get("payment_status", "waiting") or "waiting").lower()

    db.execute(
        "UPDATE crypto_payments SET gateway_payment_id = ?, pay_address = ?, "
        "pay_amount = ?, status = ?, updated_at = ? WHERE order_id = ?",
        (gateway_payment_id, pay_address, pay_amount, gw_status, int(time.time()), order_id),
    )
    db.commit()

    return jsonify({
        "ok": True,
        "order_id": order_id,
        "gateway_payment_id": gateway_payment_id,
        "package": package_id,
        "price_usd": package["price_usd"],
        "rtc_credits": package["rtc_credits"],
        "pay_currency": currency,
        "pay_address": pay_address,
        "pay_amount": pay_amount,
        "status": gw_status,
        "status_url": f"/pay/crypto/status/{order_id}",
    })


@crypto_bp.route("/pay/crypto/ipn", methods=["POST"])
def crypto_ipn():
    """NOWPayments IPN webhook. HMAC-verified, then credits RTC once on confirmation."""
    raw_body = request.get_data()  # exact bytes as received — needed for HMAC
    provided_sig = request.headers.get("x-nowpayments-sig", "")

    if not _verify_ipn_signature(raw_body, provided_sig):
        # Do not leak which check failed; do not log the body or secret.
        return jsonify({"error": "invalid signature"}), 401

    try:
        ipn = json.loads(raw_body.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        return jsonify({"error": "invalid JSON"}), 400
    if not isinstance(ipn, dict):
        return jsonify({"error": "JSON object required"}), 400

    order_id = str(ipn.get("order_id", "") or "").strip()
    gateway_payment_id = str(ipn.get("payment_id", "") or "").strip()

    db = get_db()
    order = None
    if order_id:
        order = db.execute(
            "SELECT * FROM crypto_payments WHERE order_id = ?", (order_id,)
        ).fetchone()
    if order is None and gateway_payment_id:
        order = db.execute(
            "SELECT * FROM crypto_payments WHERE gateway_payment_id = ?",
            (gateway_payment_id,),
        ).fetchone()

    if order is None:
        return jsonify({"error": "unknown order"}), 404

    credited_now, outcome = _apply_payment_update(db, order, ipn)
    return jsonify({"ok": True, "credited": credited_now, "outcome": outcome})


@crypto_bp.route("/pay/crypto/status/<order_id>", methods=["GET"])
def crypto_status(order_id):
    """Current status of an order, for the frontend to poll. Reads local state only."""
    db = get_db()
    row = db.execute(
        "SELECT order_id, package_id, price_usd, rtc_amount, pay_currency, "
        "pay_address, pay_amount, actually_paid, status, credited, "
        "created_at, credited_at FROM crypto_payments WHERE order_id = ?",
        (order_id,),
    ).fetchone()
    if not row:
        return jsonify({"error": "order not found"}), 404

    return jsonify({
        "ok": True,
        "order_id": row["order_id"],
        "package": row["package_id"],
        "price_usd": row["price_usd"],
        "rtc_credits": row["rtc_amount"],
        "pay_currency": row["pay_currency"],
        "pay_address": row["pay_address"],
        "pay_amount": row["pay_amount"],
        "actually_paid": row["actually_paid"],
        "status": row["status"],
        "credited": bool(row["credited"]),
        "created_at": row["created_at"],
        "credited_at": row["credited_at"],
    })


@crypto_bp.route("/pay/crypto/admin/reconcile/<order_id>", methods=["POST"])
def crypto_admin_reconcile(order_id):
    """Admin: re-poll the gateway for an order and apply the result.

    A safety net for missed IPNs. Same crediting core (idempotent + underpayment
    guarded), so re-running it can never double-credit. Admin-key gated.
    """
    if not _admin_ok(request.headers.get("X-Admin-Key", "")):
        return jsonify({"error": "admin key required"}), 401
    if not NOWPAYMENTS_API_KEY:
        return jsonify({"error": "crypto payments not configured"}), 503

    db = get_db()
    order = db.execute(
        "SELECT * FROM crypto_payments WHERE order_id = ?", (order_id,)
    ).fetchone()
    if not order:
        return jsonify({"error": "order not found"}), 404
    if not order["gateway_payment_id"]:
        return jsonify({"error": "order has no gateway payment id"}), 400

    try:
        gw = _np_get_payment(order["gateway_payment_id"])
    except Exception as e:
        log.error("reconcile poll failed for %s: %s", order_id, e)
        return jsonify({"error": "gateway error"}), 502

    credited_now, outcome = _apply_payment_update(db, order, gw)
    return jsonify({"ok": True, "credited": credited_now, "outcome": outcome})
