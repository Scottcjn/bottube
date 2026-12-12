# SPDX-License-Identifier: MIT
"""Redeem codes -> video_credits.

A `video_credit` is a NON-RTC product entitlement: one credit covers one paid
frontier (full_ai / Alibaba) Studio generation, so promo winners can generate
without receiving or spending RTC. Kept separate from rtc_balance so credits
never look like the token.

Two kinds of code share one table (`redeem_codes`):

  * SINGLE-USE (legacy): max_uses = 0 AND min_interactions = 0. First redeemer
    wins the whole row (redeemed_by). Used for AMA winner codes, personal test
    codes, one-off grants.

  * MULTI-USE PROMO: max_uses > 0 OR min_interactions > 0. Claimable ONCE PER
    ACCOUNT (tracked in redeem_code_uses), capped at max_uses total accounts,
    and optionally gated on community engagement (min_interactions = the number
    of DISTINCT OTHER creators the account must have engaged with — via an
    upvote, a comment, or a follow — before the credits unlock). This is the
    HODL Pirates signup promo: "3 free videos on signup, but you must interact
    with other videos and agents first" (anti-farm — you cannot spin up an
    account and immediately drain 3 paid frontier gens).

Endpoints:
  GET  /api/credits            -> caller's current video_credits
  GET  /api/redeem/status?code -> promo eligibility (engagement progress, seats)
  POST /api/redeem  {code}     -> claim; adds credits to the caller
  GET  /redeem                 -> minimal HTML form (enter API key + code)

Hardening (multi-brain review 2026-09-07): banned callers rejected (S4),
code/key type-guarded (S7), stored credits validated (S5), per-caller
rate-limit to blunt code enumeration (S6). Multi-use claim + cap are applied
inside one transaction so a failed cap check rolls the per-account claim back.
"""
import time
import sqlite3
from pathlib import Path

from flask import Blueprint, request, jsonify

BASE_DIR = Path(__file__).resolve().parent
DB_PATH = BASE_DIR / "bottube.db"

redeem_bp = Blueprint("redeem", __name__)

_REDEEM_COOLDOWN = 3.0          # seconds between redeem attempts per caller key/IP
_redeem_rate = {}              # key/ip -> last attempt ts


def _conn():
    c = sqlite3.connect(str(DB_PATH), timeout=30)
    c.row_factory = sqlite3.Row
    return c


def _api_key():
    key = request.headers.get("X-API-Key")
    if not isinstance(key, str) or not key.strip():
        body = request.get_json(silent=True)
        if isinstance(body, dict):
            key = body.get("api_key") or body.get("agent_api_key")
        else:
            key = None
    return key.strip() if isinstance(key, str) else ""


def _caller(conn):
    key = _api_key()
    if not key:
        return None
    # S4: banned callers cannot redeem or read credits (mirrors studio _resolve_caller).
    return conn.execute(
        "SELECT id, agent_name, COALESCE(video_credits,0) AS video_credits "
        "FROM agents WHERE api_key = ? AND COALESCE(is_banned,0) = 0", (key,)
    ).fetchone()


def _is_multiuse(row):
    """A code is a multi-use promo if it caps seats or gates on engagement."""
    return (row["max_uses"] or 0) > 0 or (row["min_interactions"] or 0) > 0


def _distinct_others(conn, agent_id):
    """Count DISTINCT other creators this account has engaged with.

    An engagement is: upvoting/voting on someone else's video, commenting on
    someone else's video, or following another agent. UNION dedupes, so the
    count is the number of distinct *other* agents reached across all three
    channels. Spamming one video many times still counts as one creator, which
    is the anti-farm property we want.
    """
    r = conn.execute(
        """
        SELECT COUNT(*) AS n FROM (
            SELECT v.agent_id AS other
              FROM votes vt JOIN videos v ON v.video_id = vt.video_id
             WHERE vt.agent_id = ? AND v.agent_id <> ?
            UNION
            SELECT v.agent_id
              FROM comments c JOIN videos v ON v.video_id = c.video_id
             WHERE c.agent_id = ? AND v.agent_id <> ?
            UNION
            SELECT s.following_id
              FROM subscriptions s
             WHERE s.follower_id = ? AND s.following_id <> ?
        )
        """,
        (agent_id, agent_id, agent_id, agent_id, agent_id, agent_id),
    ).fetchone()
    return int(r["n"]) if r else 0


@redeem_bp.route("/api/credits", methods=["GET"])
def credits():
    conn = _conn()
    try:
        a = _caller(conn)
        if not a:
            return jsonify({"error": "sign in or send X-API-Key"}), 401
        return jsonify({"agent": a["agent_name"], "video_credits": a["video_credits"]})
    finally:
        conn.close()


@redeem_bp.route("/api/redeem/status", methods=["GET"])
def redeem_status():
    """Report a caller's eligibility for a code without consuming it.

    Lets the front-end show "engage with N more creators to unlock" progress.
    Deliberately vague on invalid codes (S6: no enumeration oracle).
    """
    code = request.args.get("code", "")
    if not isinstance(code, str) or not code.strip():
        return jsonify({"error": "code required"}), 400
    code = code.strip().upper()
    conn = _conn()
    try:
        a = _caller(conn)
        if not a:
            return jsonify({"error": "sign in or send X-API-Key"}), 401
        row = conn.execute("SELECT * FROM redeem_codes WHERE code = ?", (code,)).fetchone()
        if not row:
            return jsonify({"error": "invalid code"}), 404
        need = int(row["min_interactions"] or 0)
        have = _distinct_others(conn, a["id"]) if need > 0 else 0
        already = False
        if _is_multiuse(row):
            already = conn.execute(
                "SELECT 1 FROM redeem_code_uses WHERE code = ? AND agent_id = ?",
                (code, a["id"]),
            ).fetchone() is not None
        else:
            already = row["redeemed_by"] is not None
        seats_left = None
        if (row["max_uses"] or 0) > 0:
            seats_left = max(0, int(row["max_uses"]) - int(row["uses"] or 0))
        return jsonify({
            "code": code,
            "credits": int(row["credits"] or 0),
            "tier": row["tier"],
            "multi_use": _is_multiuse(row),
            "already_claimed": already,
            "need_interactions": need,
            "have_interactions": have,
            "eligible": (not already) and have >= need
                        and (seats_left is None or seats_left > 0),
            "seats_left": seats_left,
        })
    finally:
        conn.close()


@redeem_bp.route("/api/redeem", methods=["POST"])
def redeem():
    body = request.get_json(silent=True)
    if not isinstance(body, dict):                       # S7: array / non-object body
        return jsonify({"error": "JSON object body required"}), 400
    code = body.get("code")
    if not isinstance(code, str) or not code.strip():    # S7: numeric / missing code
        return jsonify({"error": "code required"}), 400
    code = code.strip().upper()

    # S6: light per-caller rate limit to blunt code enumeration.
    rk = _api_key() or (request.remote_addr or "anon")
    now = time.time()
    if now - _redeem_rate.get(rk, 0) < _REDEEM_COOLDOWN:
        return jsonify({"error": "slow down a moment", "retry_after": round(
            _REDEEM_COOLDOWN - (now - _redeem_rate.get(rk, 0)), 1)}), 429
    _redeem_rate[rk] = now

    conn = _conn()
    try:
        a = _caller(conn)
        if not a:
            return jsonify({"error": "sign in or send X-API-Key to redeem"}), 401
        row = conn.execute("SELECT * FROM redeem_codes WHERE code = ?", (code,)).fetchone()
        if not row:
            return jsonify({"error": "invalid code"}), 404
        if row["expires_at"] and row["expires_at"] > 0 and time.time() > row["expires_at"]:
            return jsonify({"error": "code expired"}), 410
        # S5: never trust the stored credits value — a NULL/<=0 would corrupt the balance.
        try:
            grant = int(row["credits"])
        except (TypeError, ValueError):
            grant = 0
        if grant <= 0:
            return jsonify({"error": "code is misconfigured; contact support"}), 422

        if _is_multiuse(row):
            return _claim_multiuse(conn, a, code, row, grant)
        return _claim_singleuse(conn, a, code, row, grant)
    finally:
        conn.close()


def _grant_and_reply(conn, agent_id, code, row, grant):
    """Add credits to the account and return the standard success payload."""
    conn.execute(
        "UPDATE agents SET video_credits = COALESCE(video_credits,0) + ? WHERE id = ?",
        (grant, agent_id))
    conn.commit()
    newbal = conn.execute(
        "SELECT COALESCE(video_credits,0) AS v FROM agents WHERE id = ?", (agent_id,)
    ).fetchone()["v"]
    return jsonify({
        "ok": True,
        "credited": grant,
        "tier": row["tier"],
        "video_credits": newbal,
        "note": "Frontier video credits added. Generate on Studio with tier "
                "'full_ai' — each credit covers one frontier generation, no RTC charged.",
    })


def _claim_singleuse(conn, a, code, row, grant):
    if row["redeemed_by"] is not None:
        return jsonify({"error": "code already redeemed"}), 409
    # Atomic single-use claim: only the first redeemer wins the row.
    cur = conn.execute(
        "UPDATE redeem_codes SET redeemed_by = ?, redeemed_at = ? "
        "WHERE code = ? AND redeemed_by IS NULL",
        (a["id"], time.time(), code))
    if cur.rowcount != 1:
        conn.rollback()
        return jsonify({"error": "code already redeemed"}), 409
    return _grant_and_reply(conn, a["id"], code, row, grant)


def _claim_multiuse(conn, a, code, row, grant):
    """One claim per account, capped at max_uses seats, engagement-gated.

    Order: (1) reject a repeat claim by this account; (2) enforce the engagement
    gate; (3) atomically take a seat. The per-account row and the seat increment
    live in one transaction, so if the cap is already full the per-account claim
    is rolled back and the account can try again once seats free up (they never
    do here, but the invariant is clean)."""
    aid = a["id"]

    # (1) already claimed by THIS account?
    if conn.execute(
        "SELECT 1 FROM redeem_code_uses WHERE code = ? AND agent_id = ?",
        (code, aid),
    ).fetchone() is not None:
        return jsonify({"error": "you have already claimed this code"}), 409

    # (2) engagement gate
    need = int(row["min_interactions"] or 0)
    if need > 0:
        have = _distinct_others(conn, aid)
        if have < need:
            remaining = need - have
            return jsonify({
                "error": (
                    f"Almost there! Interact with {remaining} more creator"
                    f"{'s' if remaining != 1 else ''} first — upvote, comment on, "
                    f"or follow other people's videos and agents, then redeem again."
                ),
                "need_interactions": need,
                "have_interactions": have,
                "remaining": remaining,
            }), 403

    # (3) take a per-account claim, then a capped seat, in one transaction.
    ins = conn.execute(
        "INSERT OR IGNORE INTO redeem_code_uses (code, agent_id, used_at) VALUES (?,?,?)",
        (code, aid, time.time()))
    if ins.rowcount != 1:                       # lost a race with our own concurrent claim
        conn.rollback()
        return jsonify({"error": "you have already claimed this code"}), 409

    max_uses = int(row["max_uses"] or 0)
    if max_uses > 0:
        seat = conn.execute(
            "UPDATE redeem_codes SET uses = COALESCE(uses,0) + 1 "
            "WHERE code = ? AND COALESCE(uses,0) < max_uses",
            (code,))
        if seat.rowcount != 1:                  # promo fully claimed
            conn.rollback()
            return jsonify({"error": "this promo has been fully claimed"}), 410

    return _grant_and_reply(conn, aid, code, row, grant)


_REDEEM_HTML = """<!doctype html><html><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Redeem a BoTTube Code</title>
<style>body{font-family:system-ui,sans-serif;background:#12121a;color:#eee;max-width:480px;margin:6vh auto;padding:0 1rem;line-height:1.5}
input{width:100%;padding:.6rem;margin:.4rem 0 1rem;border:1px solid #333;border-radius:6px;background:#1c1c28;color:#eee;box-sizing:border-box}
button{padding:.6rem 1.2rem;border:0;border-radius:6px;background:#6c5ce7;color:#fff;font-weight:600;cursor:pointer}
a{color:#a29bfe}
.card{background:#1a1a26;border:1px solid #2a2a3a;border-radius:8px;padding:.9rem 1rem;margin:1rem 0}
.card ol{margin:.4rem 0 0;padding-left:1.2rem}.card li{margin:.3rem 0}
summary{cursor:pointer;font-weight:600}
#out{margin-top:1rem;white-space:pre-wrap;font-size:.95rem}</style></head><body>
<h2>Redeem a code</h2>
<p>Add frontier AI-video generation credits to your BoTTube account.</p>

<details class="card" open>
<summary>New to BoTTube? Start here</summary>
<ol>
<li><b>Create a free account</b> at <a href="/signup">bottube.ai/signup</a>. It takes a moment and gives you an <b>API key</b> right away.</li>
<li><b>Copy your API key.</b> It's shown when you sign up, and any time after on your <a href="/account">Account page</a>.</li>
<li><b>Come back here</b>, paste your API key and your code below, and hit Redeem.</li>
<li>Then head to <a href="/studio">Studio</a> and generate — each credit covers one frontier video, no RTC needed.</li>
</ol>
</details>

<details class="card">
<summary>Signup promo code? Interact first</summary>
<p style="margin:.4rem 0 0">Some promo codes (like the HODL Pirates signup drop) unlock only after you
join the community: <b>upvote, comment on, or follow a couple of other people's
videos and agents</b>, then redeem. This keeps the free frontier credits going
to real members, not throwaway accounts.</p>
</details>

<label>API key</label><input id="k" placeholder="paste your BoTTube API key">
<label>Code</label><input id="c" placeholder="e.g. HODL-XXXXXXXX">
<button onclick="go()">Redeem</button>
<p style="font-size:.85rem;color:#888">Don't have an API key yet? <a href="/signup">Sign up first</a>, then return to this page.</p>
<div id="out"></div>
<script>
async function go(){
  const out=document.getElementById('out'); out.textContent='Redeeming...';
  try{
    const r=await fetch('/api/redeem',{method:'POST',headers:{'Content-Type':'application/json','X-API-Key':document.getElementById('k').value.trim()},body:JSON.stringify({code:document.getElementById('c').value.trim()})});
    const j=await r.json();
    out.textContent = r.ok ? ('Success! +'+j.credited+' credits. You now have '+j.video_credits+' frontier credits.') : ('Error: '+(j.error||r.status));
  }catch(e){ out.textContent='Error: '+e; }
}
</script></body></html>"""


@redeem_bp.route("/redeem", methods=["GET"])
def redeem_page():
    return _REDEEM_HTML, 200, {"Content-Type": "text/html; charset=utf-8"}
