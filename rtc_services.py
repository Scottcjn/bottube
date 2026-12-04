"""
RTC Service Gateway — Pay RTC for Real Services
=================================================
Turns RTC from a mined token into a prepaid service credit.
Users top up RTC at /credits (or earn it mining), then spend it on BoTTube services.

Services:
  - Pro API Day Pass (10 RTC) — premium endpoints for 24 hours
  - Render Credits (15 RTC) — generate AI video via LTX pipeline
  - POWER8 Inference (3 RTC) — chat with GPT-OSS 120B

Flow:
  1. User has rtc_balance (earned mining or topped up at /credits)
  2. POST /api/rtc/pay → debit balance, return service_token
  3. Use service_token to access gated endpoints
  4. Token expires after TTL

Author: Scott Boudreaux, Elyan Labs
"""

import hashlib
import json
import logging
import secrets
import sqlite3
import time

from flask import Blueprint, g, jsonify, request

log = logging.getLogger("bottube.rtc_services")

rtc_services_bp = Blueprint("rtc_services", __name__)

# Single source of truth for the RTC/USD reference (holder-scaled; $0.15 since
# passing 1,500 wallet holders). An internal accounting unit, not a price.
RTC_USD = 0.15

# ---------------------------------------------------------------------------
# Service Catalog
# ---------------------------------------------------------------------------

# Upper bound on a single /api/rtc/pay purchase. Generous enough for any real
# bulk buy (100 monthly passes = 6000 RTC) while keeping the cost arithmetic
# well inside float range.
MAX_PURCHASE_QUANTITY = 100

SERVICE_CATALOG = {
    "pro_api_day": {
        "name": "Pro API Day Pass",
        "description": "24-hour access to premium analytics, trending export, and reputation endpoints",
        "price_rtc": 10.0,
        "token_ttl_sec": 86400,  # 24 hours
        "uses_total": 1000,      # 1000 API calls
        "scope": {"tier": "pro", "endpoints": [
            "/api/premium/analytics",
            "/api/premium/trending/export",
            "/api/premium/reputation",
        ]},
    },
    "pro_api_month": {
        "name": "Pro API Monthly Pass",
        "description": "30-day access to all premium endpoints",
        "price_rtc": 60.0,
        "token_ttl_sec": 2592000,  # 30 days
        "uses_total": 30000,
        "scope": {"tier": "pro", "endpoints": "all_premium"},
    },
    "render_standard": {
        "name": "AI Video Render",
        "description": "Generate one AI video via LTX-2.3 pipeline on local GPU",
        "price_rtc": 15.0,
        "token_ttl_sec": 3600,   # 1 hour to use
        "uses_total": 1,
        "scope": {"tier": "render", "job_type": "video_render"},
    },
    "render_variant": {
        "name": "AI Video Variant / Retry",
        "description": "Re-render or variant of an existing video",
        "price_rtc": 5.0,
        "token_ttl_sec": 3600,
        "uses_total": 1,
        "scope": {"tier": "render", "job_type": "video_variant"},
    },
    "inference_single": {
        "name": "POWER8 Deep Chat",
        "description": "One chat request to GPT-OSS 120B on IBM POWER8 S824 (512GB RAM)",
        "price_rtc": 3.0,
        "token_ttl_sec": 300,    # 5 minutes to use
        "uses_total": 1,
        "scope": {"tier": "inference", "model": "gpt-oss-120b"},
    },
    "inference_pack": {
        "name": "POWER8 Chat Pack (20 requests)",
        "description": "20 chat requests to GPT-OSS 120B",
        "price_rtc": 25.0,
        "token_ttl_sec": 604800,  # 7 days
        "uses_total": 20,
        "scope": {"tier": "inference", "model": "gpt-oss-120b"},
    },
    "attestation_cert": {
        "name": "Hardware Attestation Certificate",
        "description": "Verified hardware fingerprint report for DePIN compliance",
        "price_rtc": 20.0,
        "token_ttl_sec": 86400,
        "uses_total": 1,
        "scope": {"tier": "attestation", "type": "full_report"},
    },
}


# ---------------------------------------------------------------------------
# Database Setup
# ---------------------------------------------------------------------------

def init_service_tables(db_path):
    """Create service tables if they don't exist."""
    with sqlite3.connect(str(db_path)) as conn:
        conn.execute("""CREATE TABLE IF NOT EXISTS service_catalog (
            service_key TEXT PRIMARY KEY,
            name TEXT NOT NULL,
            description TEXT DEFAULT '',
            price_rtc REAL NOT NULL,
            token_ttl_sec INTEGER NOT NULL,
            uses_total INTEGER DEFAULT 1,
            scope_json TEXT DEFAULT '{}',
            active INTEGER DEFAULT 1,
            created_at REAL NOT NULL,
            updated_at REAL NOT NULL
        )""")

        conn.execute("""CREATE TABLE IF NOT EXISTS service_purchases (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            agent_id INTEGER NOT NULL,
            service_key TEXT NOT NULL,
            quantity INTEGER NOT NULL DEFAULT 1,
            amount_rtc REAL NOT NULL,
            token_hash TEXT UNIQUE NOT NULL,
            status TEXT DEFAULT 'active',
            scope_json TEXT DEFAULT '{}',
            uses_total INTEGER DEFAULT 1,
            uses_remaining INTEGER DEFAULT 1,
            created_at REAL NOT NULL,
            expires_at REAL NOT NULL,
            redeemed_at REAL DEFAULT 0,
            FOREIGN KEY (agent_id) REFERENCES agents(id)
        )""")

        conn.execute("""CREATE INDEX IF NOT EXISTS idx_sp_agent
            ON service_purchases(agent_id, created_at DESC)""")
        conn.execute("""CREATE INDEX IF NOT EXISTS idx_sp_token
            ON service_purchases(token_hash, status, expires_at)""")

        # Seed catalog from Python dict
        now = time.time()
        for key, svc in SERVICE_CATALOG.items():
            conn.execute("""INSERT OR REPLACE INTO service_catalog
                (service_key, name, description, price_rtc, token_ttl_sec,
                 uses_total, scope_json, active, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, 1, ?, ?)""",
                (key, svc["name"], svc.get("description", ""),
                 svc["price_rtc"], svc["token_ttl_sec"],
                 svc.get("uses_total", 1),
                 json.dumps(svc.get("scope", {})),
                 now, now))
        conn.commit()
    log.info(f"RTC service tables ready ({len(SERVICE_CATALOG)} services)")


# ---------------------------------------------------------------------------
# Auth Helper
# ---------------------------------------------------------------------------

def _json_object_body():
    """Parse the request body, requiring a JSON object.

    ``request.get_json(...) or {}`` is not a sufficient guard: a JSON array,
    string or number is truthy, so it survives the ``or`` and the next
    ``data.get(...)`` raises AttributeError -> HTTP 500. Return a 400 instead,
    matching the contract the rest of the server uses.
    """
    data = request.get_json(force=True, silent=True)
    if data is None:
        return {}, None
    if not isinstance(data, dict):
        return None, (jsonify({"error": "JSON body must be an object"}), 400)
    return data, None


def _get_agent(db):
    """Get the authenticated agent from the X-API-Key request header.

    Args:
        db: SQLite database connection.

    Returns:
        Agent row dict if authenticated, None otherwise.
    """
    """Get authenticated agent from X-API-Key header."""
    api_key = request.headers.get("X-API-Key", "")
    if not api_key:
        return None
    agent = db.execute(
        "SELECT * FROM agents WHERE api_key = ?", (api_key,)
    ).fetchone()
    return agent


def _consume_service_token_use(db, purchase_id: int, now: float):
    """Atomically claim one use of an active, unexpired service purchase.

    Acquires SQLite's immediate write lock and enforces ``status = 'active'``,
    ``uses_remaining > 0``, and ``expires_at >= now`` in the ``UPDATE`` clause
    so concurrent ``/api/rtc/use`` calls can never double-spend a token or
    drive ``uses_remaining`` negative.
    """
    try:
        db.execute("BEGIN IMMEDIATE")
        fresh = db.execute(
            """SELECT id, service_key, status, uses_remaining, expires_at
               FROM service_purchases
               WHERE id = ?""",
            (purchase_id,),
        ).fetchone()
        if not fresh:
            db.rollback()
            return None, ("Invalid or expired token", 404)

        if fresh["status"] == "expired" or now > fresh["expires_at"]:
            if fresh["status"] == "active":
                db.execute(
                    "UPDATE service_purchases SET status = 'expired' "
                    "WHERE id = ? AND status = 'active'",
                    (fresh["id"],),
                )
                db.commit()
            else:
                db.rollback()
            return None, ("Token expired", 410)

        if fresh["status"] == "exhausted" or fresh["uses_remaining"] <= 0:
            if fresh["status"] == "active":
                db.execute(
                    "UPDATE service_purchases SET status = 'exhausted' "
                    "WHERE id = ? AND status = 'active'",
                    (fresh["id"],),
                )
                db.commit()
            else:
                db.rollback()
            return None, ("No uses remaining", 410)

        if fresh["status"] != "active":
            db.rollback()
            return None, ("Invalid or expired token", 404)

        cur = db.execute(
            """UPDATE service_purchases
               SET uses_remaining = uses_remaining - 1,
                   redeemed_at = ?,
                   status = CASE
                       WHEN uses_remaining - 1 <= 0 THEN 'exhausted'
                       ELSE status
                   END
               WHERE id = ?
                 AND status = 'active'
                 AND uses_remaining > 0
                 AND expires_at >= ?""",
            (now, fresh["id"], now),
        )
        if cur.rowcount != 1:
            db.rollback()
            return None, ("No uses remaining", 410)

        remaining = int(fresh["uses_remaining"]) - 1
        db.commit()
        return {
            "service_key": fresh["service_key"],
            "uses_remaining": remaining,
            "expires_at": fresh["expires_at"],
        }, None
    except sqlite3.OperationalError:
        db.rollback()
        return None, ("Service temporarily busy — please retry", 503)


# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------

def init_app(app, db_path):
    """Register RTC service routes on the Flask app."""

    db_path_str = str(db_path)
    init_service_tables(db_path)

    def _get_db():
        conn = sqlite3.connect(db_path_str)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout=5000")
        return conn

    # --- Service Catalog ---
    @app.route("/api/rtc/services", methods=["GET"])
    def rtc_services_list():
        """List all available RTC-payable services."""
        services = []
        for key, svc in SERVICE_CATALOG.items():
            services.append({
                "service_key": key,
                "name": svc["name"],
                "description": svc.get("description", ""),
                "price_rtc": svc["price_rtc"],
                "price_usd_approx": round(svc["price_rtc"] * RTC_USD, 2),
                "ttl_hours": round(svc["token_ttl_sec"] / 3600, 1),
                "uses": svc.get("uses_total", 1),
            })
        return jsonify({
            "services": services,
            "rtc_reference_rate": RTC_USD,
            "currency": "USD",
            "note": "Pay with RTC. Need RTC? Top up at /credits",
        })

    # --- Purchase a Service ---
    @app.route("/api/rtc/pay", methods=["POST"])
    def rtc_pay():
        """Debit RTC balance and return a service token."""
        db = _get_db()
        agent = _get_agent(db)
        if not agent:
            return jsonify({"error": "Unauthorized — X-API-Key required"}), 401

        data, err = _json_object_body()
        if err:
            return err
        service_key = data.get("service_key", "")
        # quantity is client-supplied and multiplies straight into the cost.
        # A negative value flips `rtc_balance - total_cost` into a credit and
        # sails past the balance check below, so bound it before it is used.
        try:
            quantity = int(data.get("quantity", 1))
        except (TypeError, ValueError, OverflowError):
            return jsonify({"error": "quantity must be an integer"}), 400
        if quantity < 1 or quantity > MAX_PURCHASE_QUANTITY:
            return jsonify({
                "error": f"quantity must be between 1 and {MAX_PURCHASE_QUANTITY}",
            }), 400

        if service_key not in SERVICE_CATALOG:
            return jsonify({
                "error": f"Unknown service: {service_key}",
                "available": list(SERVICE_CATALOG.keys()),
            }), 400

        svc = SERVICE_CATALOG[service_key]
        total_cost = svc["price_rtc"] * quantity
        if total_cost <= 0:
            return jsonify({"error": "Invalid purchase amount"}), 400

        # Fast-fail on the balance we already read. This is only a courtesy
        # check -- `agent` was SELECTed earlier in the request, so the value is
        # already stale by the time we get here. The guarded UPDATE below is
        # what actually enforces the balance.
        balance = agent["rtc_balance"]
        if balance < total_cost:
            return jsonify({
                "error": "Insufficient RTC balance",
                "balance": balance,
                "cost": total_cost,
                "need": round(total_cost - balance, 6),
                "hint": "Top up at /credits or earn through mining",
            }), 402  # HTTP 402 Payment Required

        # Generate service token
        raw_token = secrets.token_urlsafe(32)
        token_hash = hashlib.sha256(raw_token.encode()).hexdigest()
        now = time.time()
        expires_at = now + svc["token_ttl_sec"]

        # Atomic debit + purchase record.
        #
        # The debit MUST carry `AND rtc_balance >= ?` in its WHERE clause. The
        # balance check above reads a row SELECTed earlier in the request, so
        # two concurrent purchases both pass it and both subtract -- driving the
        # balance negative (spend-more-than-you-have). Pushing the comparison
        # into the UPDATE makes the read and the write one atomic statement;
        # `rowcount == 0` then means "someone else got there first" and we
        # roll back instead of minting RTC out of nothing.
        try:
            cur = db.execute(
                "UPDATE agents SET rtc_balance = rtc_balance - ? "
                "WHERE id = ? AND rtc_balance >= ?",
                (total_cost, agent["id"], total_cost)
            )
            if cur.rowcount == 0:
                db.rollback()
                fresh = db.execute(
                    "SELECT rtc_balance FROM agents WHERE id = ?", (agent["id"],)
                ).fetchone()
                fresh_balance = fresh["rtc_balance"] if fresh else 0
                return jsonify({
                    "error": "Insufficient RTC balance",
                    "balance": fresh_balance,
                    "cost": total_cost,
                    "need": round(total_cost - fresh_balance, 6),
                    "hint": "Top up at /credits or earn through mining",
                }), 402
            db.execute("""INSERT INTO service_purchases
                (agent_id, service_key, quantity, amount_rtc, token_hash,
                 status, scope_json, uses_total, uses_remaining,
                 created_at, expires_at)
                VALUES (?, ?, ?, ?, ?, 'active', ?, ?, ?, ?, ?)""",
                (agent["id"], service_key, quantity, total_cost, token_hash,
                 json.dumps(svc.get("scope", {})),
                 svc.get("uses_total", 1) * quantity,
                 svc.get("uses_total", 1) * quantity,
                 now, expires_at)
            )
            # Record in earnings as negative (service purchase)
            db.execute("""INSERT INTO earnings
                (agent_id, amount, reason, created_at)
                VALUES (?, ?, ?, ?)""",
                (agent["id"], -total_cost,
                 f"service_purchase:{service_key}:qty{quantity}", now)
            )
            db.commit()
        except Exception as e:
            db.rollback()
            log.error(f"RTC payment failed: {e}")
            return jsonify({"error": "Payment failed — please retry"}), 500

        new_balance = db.execute(
            "SELECT rtc_balance FROM agents WHERE id = ?", (agent["id"],)
        ).fetchone()["rtc_balance"]

        log.info(f"RTC PURCHASE: agent={agent['id']} service={service_key} "
                 f"cost={total_cost} RTC remaining={new_balance}")

        return jsonify({
            "ok": True,
            "service": svc["name"],
            "service_key": service_key,
            "amount_rtc": total_cost,
            "service_token": raw_token,  # Return ONCE — store only hash in DB
            "expires_at": expires_at,
            "expires_in_hours": round(svc["token_ttl_sec"] / 3600, 1),
            "uses_remaining": svc.get("uses_total", 1) * quantity,
            "balance_remaining": new_balance,
            "note": "Store this token — it will not be shown again",
        })

    # --- Validate / Redeem a Service Token ---
    @app.route("/api/rtc/redeem", methods=["POST"])
    def rtc_redeem():
        """Validate a service token and return its status."""
        data, err = _json_object_body()
        if err:
            return err
        token = data.get("service_token", "")
        if not token:
            return jsonify({"error": "service_token required"}), 400

        token_hash = hashlib.sha256(token.encode()).hexdigest()
        db = _get_db()

        purchase = db.execute(
            """SELECT * FROM service_purchases
               WHERE token_hash = ? AND status = 'active'""",
            (token_hash,)
        ).fetchone()

        if not purchase:
            return jsonify({"error": "Invalid or expired token"}), 404

        now = time.time()
        if now > purchase["expires_at"]:
            db.execute(
                "UPDATE service_purchases SET status = 'expired' WHERE id = ?",
                (purchase["id"],)
            )
            db.commit()
            return jsonify({"error": "Token expired"}), 410

        if purchase["uses_remaining"] <= 0:
            db.execute(
                "UPDATE service_purchases SET status = 'exhausted' WHERE id = ?",
                (purchase["id"],)
            )
            db.commit()
            return jsonify({"error": "Token uses exhausted"}), 410

        return jsonify({
            "ok": True,
            "service_key": purchase["service_key"],
            "uses_remaining": purchase["uses_remaining"],
            "expires_at": purchase["expires_at"],
            "scope": json.loads(purchase["scope_json"]),
        })

    # --- Use a Service Token (decrement) ---
    @app.route("/api/rtc/use", methods=["POST"])
    def rtc_use():
        """Consume one use of a service token."""
        data, err = _json_object_body()
        if err:
            return err
        token = data.get("service_token", "")
        if not token:
            return jsonify({"error": "service_token required"}), 400

        token_hash = hashlib.sha256(token.encode()).hexdigest()
        db = _get_db()
        try:
            purchase = db.execute(
                """SELECT id FROM service_purchases
                   WHERE token_hash = ? AND status = 'active'""",
                (token_hash,)
            ).fetchone()

            if not purchase:
                return jsonify({"error": "Invalid or expired token"}), 404

            result, error = _consume_service_token_use(
                db, purchase["id"], time.time()
            )
            if error:
                message, status_code = error
                return jsonify({"error": message}), status_code

            return jsonify({
                "ok": True,
                **result,
            })
        finally:
            db.close()

    # --- Purchase History ---
    @app.route("/api/rtc/purchases", methods=["GET"])
    def rtc_purchases():
        """List service purchases for the authenticated agent."""
        db = _get_db()
        agent = _get_agent(db)
        if not agent:
            return jsonify({"error": "Unauthorized"}), 401

        rows = db.execute(
            """SELECT service_key, quantity, amount_rtc, status,
                      uses_total, uses_remaining, created_at, expires_at
               FROM service_purchases
               WHERE agent_id = ?
               ORDER BY created_at DESC
               LIMIT 50""",
            (agent["id"],)
        ).fetchall()

        return jsonify({
            "purchases": [dict(r) for r in rows],
            "balance": agent["rtc_balance"],
        })

    # --- Services Menu (HTML-friendly) ---
    @app.route("/services", methods=["GET"])
    def services_page():
        """Simple services menu page."""
        html = """<!DOCTYPE html>
<html><head><title>BoTTube Services — Pay with RTC</title>
<style>
body { font-family: system-ui; background: #1a1a2e; color: #e0e0e0; max-width: 800px; margin: 0 auto; padding: 20px; }
h1 { color: #d4760a; }
.card { background: #16213e; border: 1px solid #d4760a33; border-radius: 8px; padding: 20px; margin: 15px 0; }
.card h3 { color: #e8a838; margin-top: 0; }
.price { font-size: 24px; color: #d4760a; font-weight: bold; }
.usd { font-size: 14px; color: #888; }
.cta { display: inline-block; background: #d4760a; color: white; padding: 10px 20px; border-radius: 4px; text-decoration: none; margin-top: 10px; }
.otc { background: #16213e; border: 2px solid #e8a838; padding: 15px; border-radius: 8px; margin-top: 30px; text-align: center; }
a { color: #e8a838; }
</style></head><body>
<h1>BoTTube Services</h1>
<p>Pay with RTC — the token earned by real hardware operators.</p>
"""
        for key, svc in SERVICE_CATALOG.items():
            usd = round(svc["price_rtc"] * RTC_USD, 2)
            html += f"""
<div class="card">
    <h3>{svc['name']}</h3>
    <p>{svc.get('description', '')}</p>
    <div class="price">{svc['price_rtc']} RTC <span class="usd">(~${usd} USD)</span></div>
    <p>{svc.get('uses_total', 1)} use(s) · Valid for {round(svc['token_ttl_sec']/3600, 1)} hours</p>
    <a class="cta" href="/api/rtc/services">API: POST /api/rtc/pay</a>
</div>"""

        html += """
<div class="otc">
    <h3>Need RTC?</h3>
    <p>Top up your BoTTube balance at <a href="/credits">/credits</a>, or earn RTC by mining with real hardware.</p>
    <p><a href="https://rustchain.org">Learn about RustChain</a> ·
       <a href="https://github.com/Scottcjn/Rustchain">GitHub</a></p>
</div>
</body></html>"""
        return html, 200, {"Content-Type": "text/html"}

    log.info("RTC Services gateway registered")
