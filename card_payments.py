#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
# Author: @Scottcjn (Elyan Labs)
"""
BoTTube Credit-Card Payment Path (Stripe)

A self-contained Flask blueprint that lets a BoTTube user buy RTC credits with a
credit card. It is a SIBLING of the Pi / PayPal / Banano flows: every payment
method credits the user's ``agents.rtc_balance``, and RTC is what pays for
generation (see studio_blueprint.py). This module NEVER spends RTC — it only
CREDITS it after a verified card charge.

Architecture (the law):
    card charge (Stripe)  ->  credit agents.rtc_balance  ->  RTC pays for gen

Flow:
    1. Signed-in user picks a package on the frontend.
    2. POST /pay/card/create -> we create a Stripe Checkout Session for the
       SERVER-AUTHORITATIVE price of that package, bind it to the caller's agent
       id, and return the hosted checkout URL (+ client secret if present).
    3. User pays on Stripe's hosted page (no card data touches us).
    4. Stripe calls POST /pay/card/webhook. We verify the signature, and on
       checkout.session.completed / payment_intent.succeeded we credit the
       bound agent's rtc_balance EXACTLY ONCE (idempotent on the session id).

Dormancy:
    If the ``stripe`` library is missing OR ``STRIPE_SECRET_KEY`` is unset, the
    money-moving endpoints return 503 (mirrors how the Pi flow guards on
    PI_API_KEY). /packages still works so a frontend can render the store.

Environment:
    STRIPE_SECRET_KEY      - Stripe secret key (sk_...). Unset => module dormant.
    STRIPE_WEBHOOK_SECRET  - Stripe webhook signing secret (whsec_...). Required
                             to accept webhooks; unset => webhook rejects all.
    BOTTUBE_BASE_URL       - public base URL for success/cancel redirects.
    BOTTUBE_DB_PATH        - sqlite db path (shared BoTTube db).
    CARD_PKG_<ID>_USD / CARD_PKG_<ID>_RTC - per-package price/credit overrides.

Security posture (do NOT weaken):
    * server-authoritative amounts — the client only names a package id.
    * Stripe webhook signature is verified before any credit.
    * crediting is idempotent — one paid session == one credit, enforced by an
      atomic status flip in the card_payments ledger.
    * payer->agent binding happens at authenticated create-time, never from
      client-supplied data at webhook-time.
    * the secret key is never logged.
"""
from __future__ import annotations

import json
import os
import time
import uuid
import sqlite3
from decimal import Decimal, ROUND_HALF_UP
from pathlib import Path

from flask import Blueprint, request, jsonify, session

# Shared money primitive — the ONE place RTC enters a balance (idempotent +
# ledgered + positive-only). A local fallback keeps the module working if
# rtc_credit.py is somehow not deployed alongside; the module's own
# session-status flip already guarantees credit-once, so the fallback is safe.
try:
    from rtc_credit import credit_rtc as _shared_credit_rtc, init_rtc_credit_table
except Exception:  # pragma: no cover - deploy-order safety net
    _shared_credit_rtc = None
    init_rtc_credit_table = None

card_bp = Blueprint("card", __name__, url_prefix="/pay/card")

# ---------------------------------------------------------------------------
# CONFIGURATION
# ---------------------------------------------------------------------------

def _secret_key() -> str:
    # read live each call so tests / rotation take effect without reimport
    return os.environ.get("STRIPE_SECRET_KEY", "").strip()


def _webhook_secret() -> str:
    return os.environ.get("STRIPE_WEBHOOK_SECRET", "").strip()


BASE_URL = os.environ.get("BOTTUBE_BASE_URL", "https://bottube.ai").rstrip("/")
SUCCESS_URL = f"{BASE_URL}/studio?card=success&session_id={{CHECKOUT_SESSION_ID}}"
CANCEL_URL = f"{BASE_URL}/studio?card=cancelled"

# ---------------------------------------------------------------------------
# PACKAGE DEFINITIONS (server-authoritative, env-overridable)
# ---------------------------------------------------------------------------
# Baseline reference: 1 RTC ~= $0.10, so $5 -> 50 RTC at par. Higher tiers add a
# small bonus (more RTC per dollar) to reward larger top-ups.
_PACKAGE_DEFAULTS = {
    "card_test": {"name": "Card Top-Up $0.50 (test)", "usd": 0.50, "rtc": 3.0, "bonus_rtc": 0.0},
    "card_5":  {"name": "Card Top-Up $5",  "usd": 5.00,  "rtc": 33.0,  "bonus_rtc": 0.0},
    "card_10": {"name": "Card Top-Up $10", "usd": 10.00, "rtc": 70.0, "bonus_rtc": 3.0},
    "card_25": {"name": "Card Top-Up $25", "usd": 25.00, "rtc": 180.0, "bonus_rtc": 13.0},
}


def _load_packages() -> dict:
    """Build the package table, applying CARD_PKG_<ID>_USD / _RTC env overrides.

    The <ID> in the env var is the package id upper-cased with the ``card_``
    prefix stripped, e.g. CARD_PKG_10_USD overrides package ``card_10``.
    """
    pkgs = {}
    for pkg_id, base in _PACKAGE_DEFAULTS.items():
        suffix = pkg_id.replace("card_", "").upper()
        usd = base["usd"]
        rtc = base["rtc"]
        try:
            usd = float(os.environ.get(f"CARD_PKG_{suffix}_USD", usd))
        except (TypeError, ValueError):
            usd = base["usd"]
        try:
            rtc = float(os.environ.get(f"CARD_PKG_{suffix}_RTC", rtc))
        except (TypeError, ValueError):
            rtc = base["rtc"]
        pkgs[pkg_id] = {
            "id": pkg_id,
            "name": base["name"],
            "price_usd": round(usd, 2),
            "rtc_credits": round(rtc, 6),
            "bonus_rtc": round(base["bonus_rtc"], 6),
        }
    return pkgs


def _get_package(pkg_id: str):
    return _load_packages().get(pkg_id)


# ---------------------------------------------------------------------------
# STRIPE (lazy import so the module loads even when stripe isn't installed)
# ---------------------------------------------------------------------------

def _get_stripe():
    """Return a configured ``stripe`` module, or None if unavailable.

    Kept as a function so it reads STRIPE_SECRET_KEY live and so tests can inject
    a fake ``stripe`` into sys.modules.
    """
    key = _secret_key()
    if not key:
        return None
    try:
        import stripe  # type: ignore
    except Exception:
        return None
    stripe.api_key = key
    return stripe


def _is_live() -> bool:
    return _get_stripe() is not None

# ---------------------------------------------------------------------------
# DATABASE
# ---------------------------------------------------------------------------

CARD_SCHEMA = """
CREATE TABLE IF NOT EXISTS card_payments (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id TEXT UNIQUE NOT NULL,   -- Stripe Checkout Session id (idempotency key)
    payment_intent_id TEXT DEFAULT '', -- Stripe PaymentIntent id (secondary key)
    stripe_event_id TEXT DEFAULT '',   -- event id that finalized the credit
    agent_id INTEGER NOT NULL,         -- bound at authenticated create-time
    package_id TEXT NOT NULL,
    amount_usd REAL NOT NULL,          -- server-authoritative price
    rtc_amount REAL NOT NULL,          -- server-authoritative credit (incl bonus)
    status TEXT NOT NULL DEFAULT 'pending',  -- pending, completed, failed
    created_at INTEGER NOT NULL,
    completed_at INTEGER
);
CREATE INDEX IF NOT EXISTS idx_card_payments_agent ON card_payments(agent_id);
CREATE INDEX IF NOT EXISTS idx_card_payments_status ON card_payments(status);
CREATE INDEX IF NOT EXISTS idx_card_payments_pi ON card_payments(payment_intent_id);
CREATE TABLE IF NOT EXISTS card_refunds (
    refund_id TEXT PRIMARY KEY,        -- Stripe refund id (process-once gate)
    session_id TEXT NOT NULL,
    agent_id INTEGER NOT NULL,
    usd_refunded REAL NOT NULL,
    rtc_debited REAL NOT NULL DEFAULT 0,  -- may be < proportional (balance floored at 0)
    stripe_event_id TEXT DEFAULT '',
    created_at INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_card_refunds_session ON card_refunds(session_id);
"""


def _db_path() -> str:
    base = os.environ.get("BOTTUBE_BASE_DIR", str(Path(__file__).resolve().parent))
    return os.environ.get("BOTTUBE_DB_PATH", str(Path(base) / "bottube.db"))


def init_card_tables(db_path: str = None):
    """Create the card_payments ledger table. Call once at startup."""
    if db_path is None:
        db_path = _db_path()
    conn = sqlite3.connect(db_path)
    try:
        conn.executescript(CARD_SCHEMA)
        conn.commit()
        # Shared RTC ledger lives in the same db; create it here so it exists
        # wherever the card path is loaded (without touching bottube_server).
        if init_rtc_credit_table is not None:
            init_rtc_credit_table(conn)
    finally:
        conn.close()


def _conn():
    c = sqlite3.connect(_db_path(), timeout=30)
    c.row_factory = sqlite3.Row
    c.execute("PRAGMA busy_timeout=30000")
    return c

# ---------------------------------------------------------------------------
# HELPERS
# ---------------------------------------------------------------------------

def _to_usd(value) -> Decimal:
    return Decimal(str(value)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def _resolve_caller(conn):
    """Identify the BoTTube agent behind the request (mirrors studio_blueprint).

    Order: X-API-Key header, then agent_api_key in the JSON body, then the
    logged-in session's user_id. Banned agents are ignored. Returns a row with
    (id, agent_name, rtc_balance) or None.
    """
    api_key = request.headers.get("X-API-Key", "")
    if not api_key:
        api_key = ((request.get_json(silent=True) or {}).get("agent_api_key") or "").strip()
    if api_key:
        row = conn.execute(
            "SELECT id, agent_name, rtc_balance FROM agents "
            "WHERE api_key=? AND COALESCE(is_banned,0)=0",
            (api_key,),
        ).fetchone()
        if row:
            return row
    uid = session.get("user_id")
    if uid:
        row = conn.execute(
            "SELECT id, agent_name, rtc_balance FROM agents "
            "WHERE id=? AND COALESCE(is_banned,0)=0",
            (uid,),
        ).fetchone()
        if row:
            return row
    return None


def credit_rtc_to_agent(conn, agent_id: int, amount: float, source: str,
                        external_ref: str, reason: str, commit: bool = True) -> None:
    """Credit RTC via the shared primitive (idempotent + ledgered + positive-only).

    Falls back to a direct balance+earnings write only if rtc_credit.py is not
    importable (deploy-order safety); the caller's session-status flip already
    enforces credit-once, so the fallback cannot double-credit.
    """
    if _shared_credit_rtc is not None:
        _shared_credit_rtc(conn, int(agent_id), float(amount), source,
                           external_ref, reason, commit=commit)
        return
    conn.execute(
        "UPDATE agents SET rtc_balance = rtc_balance + ? WHERE id = ?",
        (float(amount), int(agent_id)),
    )
    conn.execute(
        "INSERT INTO earnings (agent_id, amount, reason, video_id, created_at) "
        "VALUES (?, ?, ?, '', ?)",
        (int(agent_id), float(amount), reason, time.time()),
    )
    if commit:
        conn.commit()


def _credit_session_once(conn, ledger_row, event_id: str) -> tuple[bool, str]:
    """Idempotently credit a paid checkout session EXACTLY ONCE.

    The atomic UPDATE ... WHERE status != 'completed' is the idempotency gate:
    on SQLite's single-writer model, only the first caller sees rowcount == 1
    and performs the credit; every replay sees rowcount == 0 and no-ops. The
    status flip and the RTC credit are committed together (credit_rtc runs with
    commit=False) so they are atomic — a credit failure rolls back the flip too,
    leaving the session re-processable on Stripe's next retry.
    """
    if ledger_row["status"] == "completed":
        return True, "already_completed"

    cur = conn.execute(
        "UPDATE card_payments "
        "SET status='completed', completed_at=?, stripe_event_id=? "
        "WHERE session_id=? AND status != 'completed'",
        (int(time.time()), event_id, ledger_row["session_id"]),
    )
    if cur.rowcount == 0:
        # Someone else (a concurrent/duplicate event) won the race.
        conn.commit()
        return True, "already_completed"

    try:
        credit_rtc_to_agent(
            conn,
            int(ledger_row["agent_id"]),
            float(ledger_row["rtc_amount"]),
            "card",
            ledger_row["session_id"],
            f"card_purchase:{ledger_row['package_id']}",
            commit=False,
        )
    except Exception as e:
        # Undo the status flip so this session can be retried, never half-applied.
        conn.rollback()
        print(f"[card] credit failed for session {ledger_row['session_id']}: "
              f"{type(e).__name__}", flush=True)
        return False, "credit_error"

    conn.commit()
    return True, "completed"


def debit_rtc_for_refund(conn, agent_id: int, amount: float, reason: str) -> float:
    """Debit up to ``amount`` RTC from an agent, flooring the balance at zero.

    The user may have already spent the credits, so the debit is capped at the
    current balance — RTC balances never go negative. Returns the RTC actually
    debited. Caller owns the commit.
    """
    row = conn.execute(
        "SELECT rtc_balance FROM agents WHERE id=?", (int(agent_id),)
    ).fetchone()
    if row is None:
        return 0.0
    debit = round(min(float(row["rtc_balance"]), float(amount)), 6)
    if debit <= 0:
        return 0.0
    conn.execute(
        "UPDATE agents SET rtc_balance = rtc_balance - ? WHERE id = ?",
        (debit, int(agent_id)),
    )
    conn.execute(
        "INSERT INTO earnings (agent_id, amount, reason, video_id, created_at) "
        "VALUES (?, ?, ?, '', ?)",
        (int(agent_id), -debit, reason, time.time()),
    )
    return debit


def _handle_charge_refunded(charge: dict, event_id: str):
    """charge.refunded: claw back RTC for the refunded USD, exactly once.

    Policy: RTC is debited proportionally to the USD refunded (full refund =
    full package RTC, half refund = half), floored at a zero balance. Each
    Stripe refund id is processed once — the card_refunds PRIMARY KEY is the
    idempotency gate, mirroring the credit path's status-flip gate.
    """
    pi_id = charge.get("payment_intent", "") or ""
    if not pi_id:
        return jsonify({"ok": True, "ignored": "no_payment_intent"})

    conn = _conn()
    try:
        row = conn.execute(
            "SELECT * FROM card_payments WHERE payment_intent_id=?", (pi_id,)
        ).fetchone()
        if row is None:
            # Not one of our card top-ups. Ack so Stripe stops retrying.
            return jsonify({"ok": True, "ignored": "unknown_payment"})

        expected_cents = int(_to_usd(row["amount_usd"]) * 100)
        refunds = ((charge.get("refunds") or {}).get("data")) or []
        if not refunds:
            # Thin payload (no embedded refund list): fall back to the charge's
            # cumulative amount_refunded and debit only the not-yet-seen delta,
            # keyed by event id so replays of this event stay idempotent.
            total_cents = int(charge.get("amount_refunded") or 0)
            prior_usd = conn.execute(
                "SELECT COALESCE(SUM(usd_refunded), 0) FROM card_refunds "
                "WHERE session_id=?", (row["session_id"],)
            ).fetchone()[0]
            delta = total_cents - int(round(float(prior_usd) * 100))
            if delta > 0:
                refunds = [{"id": f"evt_{event_id}", "amount": delta,
                            "status": "succeeded"}]

        results = []
        for refund in refunds:
            r_id = refund.get("id", "")
            r_cents = int(refund.get("amount") or 0)
            if not r_id or r_cents <= 0:
                continue
            if refund.get("status") not in (None, "succeeded"):
                results.append({"refund": r_id, "status": "skipped_not_succeeded"})
                continue
            # PRIMARY KEY insert = process-once gate (same transaction as the
            # debit, so a mid-flight failure rolls both back and Stripe's retry
            # reprocesses cleanly).
            try:
                conn.execute(
                    "INSERT INTO card_refunds "
                    "(refund_id, session_id, agent_id, usd_refunded, "
                    " stripe_event_id, created_at) "
                    "VALUES (?, ?, ?, ?, ?, ?)",
                    (r_id, row["session_id"], int(row["agent_id"]),
                     r_cents / 100.0, event_id, int(time.time())),
                )
            except sqlite3.IntegrityError:
                results.append({"refund": r_id, "status": "already_processed"})
                continue

            rtc_share = (round(float(row["rtc_amount"]) * (r_cents / expected_cents), 6)
                         if expected_cents else 0.0)
            debited = debit_rtc_for_refund(
                conn, int(row["agent_id"]), rtc_share,
                f"card_refund:{row['package_id']}:{r_id}",
            )
            conn.execute(
                "UPDATE card_refunds SET rtc_debited=? WHERE refund_id=?",
                (debited, r_id),
            )
            conn.commit()
            print(f"[card] refund {r_id} on {row['session_id']}: "
                  f"${r_cents / 100.0:.2f} -> debited {debited} RTC "
                  f"(owed {rtc_share})", flush=True)
            results.append({"refund": r_id, "status": "debited",
                            "rtc_debited": debited})
        return jsonify({"ok": True, "refunds": results})
    finally:
        conn.close()

# ---------------------------------------------------------------------------
# API ENDPOINTS
# ---------------------------------------------------------------------------

@card_bp.route("/packages", methods=["GET"])
def list_packages():
    """List card packages + the caller's current RTC balance.

    GET /pay/card/packages
    """
    conn = _conn()
    try:
        caller = _resolve_caller(conn)
        balance = round(caller["rtc_balance"], 6) if caller else None
    finally:
        conn.close()

    pkgs = _load_packages()
    return jsonify({
        "ok": True,
        "enabled": _is_live(),
        "currency": "USD",
        "payment_method": "card",
        "signed_in": caller is not None,
        "rtc_balance": balance,
        "packages": list(pkgs.values()),
    })


@card_bp.route("/create", methods=["POST"])
def create_checkout():
    """Create a Stripe Checkout Session for a chosen package.

    POST /pay/card/create   { "package_id": "card_10" }

    Returns the hosted checkout URL (and client secret if the Session provides
    one). The price is looked up SERVER-SIDE from package_id — the client cannot
    set the amount.
    """
    stripe = _get_stripe()
    if stripe is None:
        return jsonify({"error": "card payments not configured", "code": "DORMANT"}), 503

    data = request.get_json(silent=True) or {}
    if not isinstance(data, dict):
        return jsonify({"error": "JSON object required"}), 400

    package_id = (data.get("package_id") or "").strip()
    if not package_id:
        return jsonify({"error": "package_id required"}), 400

    package = _get_package(package_id)
    if package is None:
        return jsonify({"error": f"unknown package: {package_id}"}), 400

    conn = _conn()
    try:
        caller = _resolve_caller(conn)
        if not caller:
            return jsonify({"error": "sign in (or use an API key) to buy RTC"}), 401
        agent_id = int(caller["id"])

        internal_ref = "card_" + uuid.uuid4().hex
        amount_cents = int(_to_usd(package["price_usd"]) * 100)

        try:
            checkout = stripe.checkout.Session.create(
                mode="payment",
                success_url=SUCCESS_URL,
                cancel_url=CANCEL_URL,
                client_reference_id=internal_ref,
                # metadata is authoritative binding; webhook re-reads from the
                # LEDGER (not metadata) so a forged metadata can't redirect credit.
                metadata={
                    "internal_ref": internal_ref,
                    "agent_id": str(agent_id),
                    "package_id": package_id,
                },
                line_items=[{
                    "quantity": 1,
                    "price_data": {
                        "currency": "usd",
                        "unit_amount": amount_cents,
                        "product_data": {
                            "name": package["name"],
                            "description": f"{package['rtc_credits']} RTC credits for BoTTube",
                        },
                    },
                }],
            )
        except Exception as e:
            # Never echo internal Stripe error text that might include secrets.
            print(f"[card] checkout create failed for agent {agent_id}: {type(e).__name__}", flush=True)
            return jsonify({"error": "could not start checkout"}), 502

        session_id = getattr(checkout, "id", None) or checkout["id"]
        checkout_url = getattr(checkout, "url", None) or checkout.get("url")
        client_secret = getattr(checkout, "client_secret", None)
        if client_secret is None and isinstance(checkout, dict):
            client_secret = checkout.get("client_secret")

        conn.execute(
            "INSERT INTO card_payments "
            "(session_id, agent_id, package_id, amount_usd, rtc_amount, status, created_at) "
            "VALUES (?, ?, ?, ?, ?, 'pending', ?)",
            (session_id, agent_id, package_id, package["price_usd"],
             package["rtc_credits"], int(time.time())),
        )
        conn.commit()
    finally:
        conn.close()

    return jsonify({
        "ok": True,
        "session_id": session_id,
        "checkout_url": checkout_url,
        "client_secret": client_secret,
        "package": {
            "id": package_id,
            "name": package["name"],
            "price_usd": package["price_usd"],
            "rtc_credits": package["rtc_credits"],
        },
    })


@card_bp.route("/webhook", methods=["POST"])
def stripe_webhook():
    """Stripe webhook: verify signature, then credit RTC exactly once.

    POST /pay/card/webhook

    Handles checkout.session.completed and payment_intent.succeeded (credit),
    plus charge.refunded (proportional RTC claw-back, floored at zero). The
    signature MUST verify against STRIPE_WEBHOOK_SECRET before we touch balances.
    """
    stripe = _get_stripe()
    if stripe is None:
        return jsonify({"error": "card payments not configured", "code": "DORMANT"}), 503

    webhook_secret = _webhook_secret()
    if not webhook_secret:
        return jsonify({"error": "webhook not configured"}), 503

    sig_header = request.headers.get("Stripe-Signature", "")
    if not sig_header:
        return jsonify({"error": "missing signature"}), 400

    payload = request.get_data()  # raw bytes — required for signature verification
    try:
        event = stripe.Webhook.construct_event(payload, sig_header, webhook_secret)
    except Exception:
        # Bad signature or malformed payload — reject without processing.
        return jsonify({"error": "invalid signature"}), 400

    # stripe-python >= 10 returns an Event that is NOT a dict subclass (and has
    # no .get) — normalize to a plain dict so every access below is uniform.
    # Signature is already verified, so re-parsing the raw payload is safe and
    # version-proof.
    if not isinstance(event, dict):
        try:
            event = json.loads(payload.decode("utf-8"))
        except Exception:
            return jsonify({"error": "malformed payload"}), 400

    event_type = event.get("type", "")
    event_id = event.get("id", "")
    obj = (event.get("data", {}) or {}).get("object", {}) or {}

    # Resolve the checkout session id from either event shape.
    session_id = ""
    pi_id = ""
    reported_amount_cents = None
    if event_type == "checkout.session.completed":
        session_id = obj.get("id", "")
        pi_id = obj.get("payment_intent", "") or ""
        # Only credit sessions Stripe marks paid.
        if obj.get("payment_status") not in (None, "paid"):
            return jsonify({"ok": True, "ignored": "not_paid"})
        reported_amount_cents = obj.get("amount_total")
    elif event_type == "payment_intent.succeeded":
        pi_id = obj.get("id", "")
        # PaymentIntent doesn't carry the checkout session id directly; we bound
        # it to the ledger at create-time via checkout.session.completed. If that
        # hasn't landed yet, try metadata; otherwise fall back to the pi lookup.
        session_id = (obj.get("metadata", {}) or {}).get("checkout_session_id", "")
        reported_amount_cents = obj.get("amount_received")
    elif event_type == "charge.refunded":
        return _handle_charge_refunded(obj, event_id)
    else:
        return jsonify({"ok": True, "ignored": event_type})

    conn = _conn()
    try:
        row = None
        if session_id:
            row = conn.execute(
                "SELECT * FROM card_payments WHERE session_id=?", (session_id,)
            ).fetchone()
        if row is None and pi_id:
            row = conn.execute(
                "SELECT * FROM card_payments WHERE payment_intent_id=?", (pi_id,)
            ).fetchone()
        if row is None:
            # Unknown session — nothing to credit. Ack so Stripe stops retrying.
            return jsonify({"ok": True, "ignored": "unknown_session"})

        # Record the payment_intent id for the secondary lookup path.
        if pi_id and not row["payment_intent_id"]:
            conn.execute(
                "UPDATE card_payments SET payment_intent_id=? WHERE session_id=?",
                (pi_id, row["session_id"]),
            )
            conn.commit()

        # Server-authoritative amount check: the charge must match the package.
        if reported_amount_cents is not None:
            expected_cents = int(_to_usd(row["amount_usd"]) * 100)
            if int(reported_amount_cents) != expected_cents:
                conn.execute(
                    "UPDATE card_payments SET status='failed' "
                    "WHERE session_id=? AND status!='completed'",
                    (row["session_id"],),
                )
                conn.commit()
                print(f"[card] amount mismatch on {row['session_id']}: "
                      f"got {reported_amount_cents} expected {expected_cents}", flush=True)
                return jsonify({"error": "amount_mismatch"}), 400

        ok, reason = _credit_session_once(conn, row, event_id)
        return jsonify({"ok": ok, "status": reason})
    finally:
        conn.close()


if __name__ == "__main__":
    # Offline sanity: show the resolved package table (no network, no charges).
    print("BoTTube Card Payments — packages")
    print("=" * 50)
    for pid, pkg in _load_packages().items():
        print(f"{pid:>8}  ${pkg['price_usd']:>6.2f}  ->  {pkg['rtc_credits']:>8.2f} RTC"
              f"  (bonus {pkg['bonus_rtc']})")
    print(f"\nlive (stripe+key present): {_is_live()}")
