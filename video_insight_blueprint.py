# SPDX-License-Identifier: Apache-2.0
"""Durable paid Gemini analysis for BoTTube videos.

Prices and system balances use integer micro-RTC. The legacy REAL payer balance
is debited/credited with SQL ROUND(..., 6). Acceptance moves payer -> escrow;
success moves escrow -> revenue; failure reverses escrow -> payer. No reserve is
used, so RTC is conserved.

Gemini times out at 120 seconds. Hard-killed work is refunded after 180 seconds
by a supervised recovery thread. The hourly limiter is per process; the SQLite
pending-op cap is shared and durable.
"""
import base64
import hashlib
import json
import math
import os
import re
import sqlite3
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import deque
from pathlib import Path

from flask import Blueprint, current_app, g, jsonify, request, session

import video_insight_ledger as ledger

video_insight_bp = Blueprint("video_insight", __name__)
MICRO_RTC = ledger.MICRO_RTC
MAX_VIDEO_BYTES = 15 * 1024 * 1024
MAX_GEMINI_RESPONSE_BYTES = 2 * 1024 * 1024
STALE_PENDING_SECONDS = ledger.STALE_PENDING_SECONDS
RECOVERY_BATCH = ledger.RECOVERY_BATCH
RECOVERY_INTERVAL_SECONDS = 60
MAX_PENDING_PER_AGENT = 2
MAX_GLOBAL_GENERATIONS = 2
_ESCROW_ACCOUNT = ledger.ESCROW_ACCOUNT
_REVENUE_ACCOUNT = ledger.REVENUE_ACCOUNT
_RATE_LIMIT, _RATE_WINDOW = 20, 3600.0
_rate, _rate_lock = {}, threading.Lock()
_generation_slots = threading.BoundedSemaphore(MAX_GLOBAL_GENERATIONS)
_recovery_start_lock = threading.Lock()
_recovery_thread = None
_LANGUAGE_RE = re.compile(r"^[A-Za-z]{2,3}(?:-[A-Za-z]{4})?(?:-(?:[A-Za-z]{2}|[0-9]{3}))?(?:-[A-Za-z0-9]{5,8})*$")
_VIDEO_ID_RE = re.compile(r"^[A-Za-z0-9_-]+$")
_IDEMPOTENCY_RE = re.compile(r"^[A-Za-z0-9._:-]{8,128}$")


def _db_path():
    configured = current_app.config.get("BOTTUBE_DB_PATH")
    if configured:
        return str(configured)
    base = os.environ.get("BOTTUBE_BASE_DIR", str(Path(__file__).resolve().parent))
    return os.environ.get("BOTTUBE_DB_PATH", str(Path(base) / "bottube.db"))


def _video_dir():
    return Path(current_app.config.get("BOTTUBE_VIDEO_DIR") or
                os.environ.get("BOTTUBE_VIDEO_DIR", "/root/bottube/videos"))


def _connect(path):
    conn = sqlite3.connect(str(path), timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout=30000")
    return conn


def _conn():
    return _connect(_db_path())


def init_video_insight_tables(db_path, start_recovery=True):
    """Create stores idempotently and start independent periodic recovery."""
    conn = _connect(db_path)
    try:
        conn.executescript("""
        CREATE TABLE IF NOT EXISTS video_insights (
          id INTEGER PRIMARY KEY, video_id TEXT NOT NULL, tier TEXT NOT NULL,
          language TEXT, model TEXT NOT NULL, result_json TEXT,
          cost_rtc REAL NOT NULL, agent_id INTEGER NOT NULL,
          status TEXT NOT NULL, created_at REAL NOT NULL);
        CREATE INDEX IF NOT EXISTS idx_video_insights_latest
          ON video_insights(video_id,tier,status,created_at DESC,id DESC);
        CREATE TABLE IF NOT EXISTS system_accounts (
          name TEXT PRIMARY KEY,
          balance_micrortc INTEGER NOT NULL DEFAULT 0 CHECK(balance_micrortc>=0));
        CREATE TABLE IF NOT EXISTS video_insight_ops (
          id INTEGER PRIMARY KEY, agent_id INTEGER NOT NULL, video_id TEXT NOT NULL,
          tier TEXT NOT NULL, language TEXT, idempotency_key TEXT NOT NULL,
          request_fingerprint TEXT NOT NULL,
          price_rtc INTEGER NOT NULL CHECK(price_rtc>=0),
          status TEXT NOT NULL CHECK(status IN
            ('pending','succeeded','refund_pending','refunded')),
          created_at REAL NOT NULL, updated_at REAL NOT NULL,
          result_id INTEGER, error TEXT,
          refund_attempts INTEGER NOT NULL DEFAULT 0,
          last_attempt_at REAL,
          UNIQUE(agent_id,idempotency_key));
        CREATE INDEX IF NOT EXISTS idx_video_insight_ops_recovery
          ON video_insight_ops(status,created_at,id);
        CREATE INDEX IF NOT EXISTS idx_video_insight_ops_agent_pending
          ON video_insight_ops(agent_id,status);
        """)
        columns = {row[1] for row in conn.execute("PRAGMA table_info(video_insight_ops)")}
        if "refund_attempts" not in columns:
            conn.execute(
                "ALTER TABLE video_insight_ops ADD COLUMN "
                "refund_attempts INTEGER NOT NULL DEFAULT 0"
            )
        if "last_attempt_at" not in columns:
            conn.execute("ALTER TABLE video_insight_ops ADD COLUMN last_attempt_at REAL")
        conn.execute("INSERT OR IGNORE INTO system_accounts VALUES (?,0)", (_ESCROW_ACCOUNT,))
        conn.execute("INSERT OR IGNORE INTO system_accounts VALUES (?,0)", (_REVENUE_ACCOUNT,))
        conn.commit()
    finally:
        conn.close()
    if start_recovery:
        start_video_insight_recovery(db_path)


def _safe_log(event, op_id=None, exc=None, status=None):
    # Deliberately never stringify exceptions: they may carry URLs or headers.
    klass = type(exc).__name__ if exc is not None else "none"
    safe_status = status if isinstance(status, int) else "none"
    print(f"[video-insight] event={event} op_id={op_id or 'none'} error_class={klass} status={safe_status}", flush=True)


def _begin(conn):
    conn.execute("BEGIN IMMEDIATE")


def _refund_op(path, op_id, now=None, error_code="refund_failed"):
    return ledger.refund_op(path, op_id, now=now, error_code=error_code)


def recover_video_insight_ops(db_path=None, now=None, limit=RECOVERY_BATCH):
    """Attempt one recovery batch and return the eligible rows handled."""
    path = str(db_path or _db_path())
    return ledger.recover_batch(path, now=now, limit=limit)


def run_video_insight_recovery_cycle(db_path, now=None):
    """Run successive serialized batches until no eligible operation remains."""
    return ledger.recover_until_idle(str(db_path), now=now, batch_size=RECOVERY_BATCH)


def start_video_insight_recovery(db_path, interval=RECOVERY_INTERVAL_SECONDS,
                                 stop_event=None):
    """Start the process's one supervised daemon reconciler."""
    global _recovery_thread
    path = str(db_path)
    stopper = stop_event or threading.Event()

    def worker():
        global _recovery_thread
        try:
            while not stopper.wait(interval):
                try:
                    run_video_insight_recovery_cycle(path)
                except Exception as exc:
                    _safe_log("recovery_worker_failed", exc=exc)
        finally:
            with _recovery_start_lock:
                if _recovery_thread is threading.current_thread():
                    _recovery_thread = None

    thread = threading.Thread(target=worker, name="video-insight-recovery",
                              daemon=True)
    with _recovery_start_lock:
        if _recovery_thread is not None and _recovery_thread.is_alive():
            return None
        _recovery_thread = thread
        thread.start()
    return thread


def _accepting_purchases():
    marker = current_app.config.get(
        "VIDEO_INSIGHT_ACTIVATION_FILE", "/root/bottube/.video_insight_enabled"
    )
    return Path(marker).is_file()


def _durable_op_status(path, op_id):
    try:
        conn = _connect(path)
        try:
            row = conn.execute(
                "SELECT status FROM video_insight_ops WHERE id=?", (op_id,)
            ).fetchone()
            return row["status"] if row else None
        finally:
            conn.close()
    except sqlite3.Error as exc:
        _safe_log("status_read_failed", op_id, exc)
        return None


def _resolve_caller(conn):
    # Explicit API credentials fail closed and never fall through to a session.
    if "X-API-Key" in request.headers:
        key = request.headers.get("X-API-Key", "")
        if not key or len(key) > 256:
            return None
        return conn.execute("SELECT id,agent_name,rtc_balance FROM agents WHERE api_key=? AND COALESCE(is_banned,0)=0", (key,)).fetchone()
    user = getattr(g, "user", None)
    uid = user["id"] if user is not None and "id" in user.keys() else session.get("user_id")
    if not uid:
        return None
    # Browser-session purchases spend the logged-in account's credits, so they must carry
    # the session CSRF token (same contract as the app's _verify_csrf: X-CSRF-Token header,
    # form field or JSON csrf_token). API-key callers are not cookie-authenticated.
    if not _session_csrf_ok():
        return _CSRF_FAILED
    return conn.execute("SELECT id,agent_name,rtc_balance FROM agents WHERE id=? AND COALESCE(is_banned,0)=0", (uid,)).fetchone()


_CSRF_FAILED = object()


def _session_csrf_ok():
    import hmac
    expected = session.get("csrf_token", "")
    token = request.headers.get("X-CSRF-Token", "") or request.form.get("csrf_token", "")
    if not token:
        data = request.get_json(silent=True) or {}
        if isinstance(data, dict):
            token = data.get("csrf_token", "") or ""
    if not expected or not isinstance(token, str) or not token:
        return False
    try:
        return hmac.compare_digest(token.encode("utf-8"), expected.encode("utf-8"))
    except (UnicodeEncodeError, AttributeError):
        return False


def _rate_retry_after(agent_id):
    now = time.monotonic()
    with _rate_lock:
        hits = _rate.setdefault(agent_id, deque())
        while hits and now - hits[0] >= _RATE_WINDOW:
            hits.popleft()
        if len(hits) >= _RATE_LIMIT:
            return max(1, math.ceil(_RATE_WINDOW - (now - hits[0])))
        hits.append(now)
    return None


def _prompt(tier, language):
    common = ("Watch and listen to this BoTTube-hosted video. Return only a JSON object. Be factual and do not invent details. Required fields: summary (string), transcript (exact spoken words, or an empty string), topics (array of strings), language (BCP-47 speech language, or 'none'), on_screen_text (string), alt_text (concise accessible visual description), and content_warnings (array of strings).")
    if tier == "insight":
        return common
    translation = (f" Include translation as an object with transcript and summary translated into {language}." if language else " Set translation to null because no translation language was requested.")
    return common + " Also include chapters as an array of objects with numeric start_sec, numeric end_sec, and string description; and remix_prompts as exactly three detailed strings suitable for BoTTube video generation models." + translation


def _reject_constant(value):
    raise ValueError(f"non-finite JSON constant: {value}")


def _call_gemini(video_path, tier, language, api_key, model):
    if not _generation_slots.acquire(blocking=False):
        raise RuntimeError("global_generation_capacity")
    try:
        return _call_gemini_unlimited(video_path, tier, language, api_key, model)
    finally:
        _generation_slots.release()


def _call_gemini_unlimited(video_path, tier, language, api_key, model):
    if video_path.stat().st_size > MAX_VIDEO_BYTES:
        raise ValueError("video file too large")
    with open(video_path, "rb") as handle:
        raw = handle.read(MAX_VIDEO_BYTES + 1)
    if len(raw) > MAX_VIDEO_BYTES:
        raise ValueError("video file too large")
    body = {"contents": [{"parts": [{"inline_data": {"mime_type": "video/mp4", "data": base64.b64encode(raw).decode("ascii")}}, {"text": _prompt(tier, language)}]}], "generationConfig": {"response_mime_type": "application/json", "temperature": 0.2, "thinkingConfig": {"thinkingBudget": 0}}}
    safe_model = urllib.parse.quote(model, safe=".-_")
    req = urllib.request.Request(f"https://generativelanguage.googleapis.com/v1beta/models/{safe_model}:generateContent", data=json.dumps(body).encode(), headers={"Content-Type": "application/json", "x-goog-api-key": api_key}, method="POST")
    with urllib.request.urlopen(req, timeout=120) as response:
        data = response.read(MAX_GEMINI_RESPONSE_BYTES + 1)
    if len(data) > MAX_GEMINI_RESPONSE_BYTES:
        raise ValueError("Gemini response too large")
    envelope = json.loads(data, parse_constant=_reject_constant)
    text = envelope["candidates"][0]["content"]["parts"][0]["text"].strip()
    if text.startswith("```"):
        lines = text.splitlines()[1:]
        if lines and lines[-1].strip() == "```":
            lines.pop()
        text = "\n".join(lines)
    return json.loads(text, parse_constant=_reject_constant)


def _nonempty_string(value):
    return isinstance(value, str) and bool(value.strip())


def _validate_result(result, tier, language, duration):
    if not isinstance(result, dict):
        raise ValueError("model output is not an object")
    for key in ("summary", "transcript", "language", "on_screen_text", "alt_text"):
        if not isinstance(result.get(key), str):
            raise ValueError(f"invalid {key}")
    if not result["summary"].strip() or not result["alt_text"].strip():
        raise ValueError("empty required field")
    for key in ("topics", "content_warnings"):
        if not isinstance(result.get(key), list) or not all(isinstance(x, str) for x in result[key]):
            raise ValueError(f"invalid {key}")
    if tier == "deep":
        if not isinstance(result.get("chapters"), list):
            raise ValueError("invalid chapters")
        for chapter in result["chapters"]:
            if not isinstance(chapter, dict) or not _nonempty_string(chapter.get("description")):
                raise ValueError("invalid chapter")
            start, end = chapter.get("start_sec"), chapter.get("end_sec")
            if (isinstance(start, bool) or isinstance(end, bool) or
                    not isinstance(start, (int, float)) or not isinstance(end, (int, float)) or
                    not math.isfinite(start) or not math.isfinite(end) or
                    start < 0 or start > end or end > duration + 1):
                raise ValueError("invalid chapter times")
        prompts = result.get("remix_prompts")
        if not isinstance(prompts, list) or len(prompts) != 3 or not all(_nonempty_string(x) for x in prompts):
            raise ValueError("invalid remix_prompts")
        translation = result.get("translation")
        if language:
            if not isinstance(translation, dict) or not all(isinstance(translation.get(k), str) for k in ("transcript", "summary")):
                raise ValueError("invalid translation")
        elif translation is not None:
            raise ValueError("unexpected translation")
    return result


def _fingerprint(video_id, tier, language):
    value = json.dumps({"language": language, "tier": tier, "video_id": video_id}, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(value.encode()).hexdigest()


def _op_response(conn, op):
    if op["status"] == "succeeded" and op["result_id"]:
        row = conn.execute("SELECT result_json FROM video_insights WHERE id=?", (op["result_id"],)).fetchone()
        if row:
            return jsonify({"ok": True, "operation_id": op["id"], "video_id": op["video_id"], "tier": op["tier"], "cost_rtc": op["price_rtc"] / MICRO_RTC, "result": json.loads(row["result_json"])}), 200
    if op["status"] == "pending":
        return jsonify({"ok": False, "operation_id": op["id"], "status": "pending"}), 202
    if op["status"] == "refund_pending":
        return jsonify({"error": "video insight generation failed; refund pending", "operation_id": op["id"], "status": "refund_pending"}), 502
    return jsonify({"error": "video insight generation failed; RTC credits were refunded", "operation_id": op["id"], "status": "refunded"}), 502


def _existing(conn, agent_id, key, fingerprint):
    op = conn.execute("SELECT * FROM video_insight_ops WHERE agent_id=? AND idempotency_key=?", (agent_id, key)).fetchone()
    if not op:
        return None
    if op["request_fingerprint"] != fingerprint:
        return jsonify({"error": "idempotency key was already used for a different request"}), 409
    return _op_response(conn, op)


def _price(tier, duration):
    rtc = 0.2 if tier == "insight" else math.ceil(duration / 60.0) * 0.5
    return int(round(rtc * MICRO_RTC))


@video_insight_bp.post("/api/videos/<video_id>/insight")
def create_video_insight(video_id):
    path = _db_path()
    gemini_key = os.environ.get("GEMINI_INSIGHT_API_KEY", "").strip()
    if not gemini_key or not _accepting_purchases():
        response = jsonify({"error": "video insight not configured"})
        response.headers["Retry-After"] = "60"
        return response, 503
    conn = _conn()
    try:
        caller = _resolve_caller(conn)
        if caller is _CSRF_FAILED:
            return jsonify({"error": "Session expired. Please refresh the page.", "csrf_error": True}), 403
        if not caller:
            return jsonify({"error": "authentication required"}), 401
        agent_id = caller["id"]
        key = request.headers.get("Idempotency-Key", "")
        if not _IDEMPOTENCY_RE.fullmatch(key):
            return jsonify({"error": "Idempotency-Key must be 8-128 characters using A-Z, a-z, 0-9, . _ : or -"}), 400
        body = request.get_json(silent=True)
        if not isinstance(body, dict):
            return jsonify({"error": "JSON body required"}), 400
        tier, language = body.get("tier"), body.get("language")
        if tier not in ("insight", "deep"):
            return jsonify({"error": "tier must be insight or deep"}), 400
        if language is not None:
            if tier != "deep" or not isinstance(language, str) or len(language) > 64:
                return jsonify({"error": "language must be a supported BCP-47 tag for deep insight"}), 400
            language = language.strip()
            if not _LANGUAGE_RE.fullmatch(language):
                return jsonify({"error": "language must be a supported BCP-47 tag for deep insight"}), 400
        fingerprint = _fingerprint(video_id, tier, language)
        video = conn.execute("SELECT v.duration_sec FROM videos v JOIN agents a ON a.id=v.agent_id WHERE v.video_id=? AND COALESCE(v.is_removed,0)=0 AND COALESCE(a.is_banned,0)=0 AND COALESCE(v.visibility,'public') NOT IN ('private','protected')", (video_id,)).fetchone()
        if not video:
            return jsonify({"error": "video not found"}), 404
        prior = _existing(conn, agent_id, key, fingerprint)
        if prior:
            return prior
        if not _VIDEO_ID_RE.fullmatch(video_id):
            return jsonify({"error": "video file not found"}), 404
        video_path = _video_dir() / f"{video_id}.mp4"
        try:
            size = video_path.stat().st_size
        except OSError:
            return jsonify({"error": "video file not found"}), 404
        if not video_path.is_file():
            return jsonify({"error": "video file not found"}), 404
        if size > MAX_VIDEO_BYTES:
            return jsonify({"error": "video file exceeds the 15 MB insight limit"}), 413
        try:
            duration = float(video["duration_sec"])
        except (TypeError, ValueError):
            duration = 0
        if not math.isfinite(duration) or duration <= 0:
            return jsonify({"error": "video duration is unavailable"}), 400
        if tier == "insight" and duration > 60:
            return jsonify({"error": "insight supports videos up to 60 seconds; use deep for longer videos"}), 400
        if tier == "deep" and duration > 600:
            return jsonify({"error": "deep insight supports videos up to 10 minutes"}), 400
        price = _price(tier, duration)
        retry_after = _rate_retry_after(agent_id)
        if retry_after is not None:
            response = jsonify({"error": "video insight rate limit exceeded", "retry_after": retry_after})
            response.headers["Retry-After"] = str(retry_after)
            return response, 429
        try:
            _begin(conn)
            prior = _existing(conn, agent_id, key, fingerprint)
            if prior:
                conn.rollback()
                return prior
            pending = conn.execute("SELECT COUNT(*) FROM video_insight_ops WHERE agent_id=? AND status='pending'", (agent_id,)).fetchone()[0]
            if pending >= MAX_PENDING_PER_AGENT:
                conn.rollback()
                return jsonify({"error": "too many concurrent video insight operations"}), 429
            now = time.time()
            op_id = conn.execute("INSERT INTO video_insight_ops(agent_id,video_id,tier,language,idempotency_key,request_fingerprint,price_rtc,status,created_at,updated_at) VALUES (?,?,?,?,?,?,?,?,?,?)", (agent_id, video_id, tier, language, key, fingerprint, price, "pending", now, now)).lastrowid
            debit = conn.execute("UPDATE agents SET rtc_balance=ROUND(rtc_balance-?,6) WHERE id=? AND ROUND(rtc_balance,6)>=?", (price / MICRO_RTC, agent_id, price / MICRO_RTC))
            if debit.rowcount != 1:
                conn.rollback()
                bal = conn.execute("SELECT rtc_balance FROM agents WHERE id=?", (agent_id,)).fetchone()
                return jsonify({"error": "insufficient RTC balance", "needed": price / MICRO_RTC, "balance": round(bal[0], 6) if bal else 0}), 402
            escrow = conn.execute("UPDATE system_accounts SET balance_micrortc=balance_micrortc+? WHERE name=?", (price, _ESCROW_ACCOUNT))
            if escrow.rowcount != 1:
                raise sqlite3.IntegrityError("escrow unavailable")
            conn.commit()
        except sqlite3.Error as exc:
            conn.rollback()
            prior = _existing(conn, agent_id, key, fingerprint)
            if prior:
                return prior
            _safe_log("accept_failed", exc=exc)
            return jsonify({"error": "video insight temporarily unavailable"}), 503
    finally:
        conn.close()

    model = os.environ.get("GEMINI_INSIGHT_MODEL", "gemini-2.5-flash").strip() or "gemini-2.5-flash"
    try:
        result = _validate_result(_call_gemini(video_path, tier, language, gemini_key, model), tier, language, duration)
        result_json = json.dumps(result, ensure_ascii=False, allow_nan=False)
        conn = _conn()
        try:
            _begin(conn)
            result_id = conn.execute("INSERT INTO video_insights(video_id,tier,language,model,result_json,cost_rtc,agent_id,status,created_at) VALUES (?,?,?,?,?,?,?,?,?)", (video_id, tier, language, model, result_json, price / MICRO_RTC, agent_id, "success", time.time())).lastrowid
            changed = conn.execute("UPDATE video_insight_ops SET status='succeeded',updated_at=?,result_id=?,error=NULL WHERE id=? AND status='pending'", (time.time(), result_id, op_id))
            debit = conn.execute("UPDATE system_accounts SET balance_micrortc=balance_micrortc-? WHERE name=? AND balance_micrortc>=?", (price, _ESCROW_ACCOUNT, price))
            credit = conn.execute("UPDATE system_accounts SET balance_micrortc=balance_micrortc+? WHERE name=?", (price, _REVENUE_ACCOUNT))
            if changed.rowcount != 1 or debit.rowcount != 1 or credit.rowcount != 1:
                raise sqlite3.IntegrityError("success settlement failed")
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()
    except Exception as exc:
        status = getattr(exc, "code", None) if isinstance(exc, urllib.error.HTTPError) else None
        refund_state = _refund_op(path, op_id, error_code=type(exc).__name__)
        _safe_log("generation_failed", op_id, exc, status)
        if refund_state in (ledger.REFUNDED_NOW, ledger.ALREADY_REFUNDED):
            state = "refunded"
            message = "video insight generation failed; RTC credits were refunded"
        else:
            state = "refund_pending"
            message = "video insight generation failed; refund pending"
        return jsonify({"error": message, "operation_id": op_id, "status": state}), 502
    return jsonify({"ok": True, "operation_id": op_id, "video_id": video_id, "tier": tier, "cost_rtc": price / MICRO_RTC, "result": result})


@video_insight_bp.get("/api/videos/<video_id>/insight")
def get_video_insight(video_id):
    conn = _conn()
    try:
        exists = conn.execute("SELECT 1 FROM videos v JOIN agents a ON a.id=v.agent_id WHERE v.video_id=? AND COALESCE(v.is_removed,0)=0 AND COALESCE(a.is_banned,0)=0", (video_id,)).fetchone()
        if not exists:
            return jsonify({"error": "video not found"}), 404
        insights = {}
        for tier in ("insight", "deep"):
            row = conn.execute("SELECT tier,language,model,result_json,cost_rtc,created_at FROM video_insights WHERE video_id=? AND tier=? AND status='success' ORDER BY created_at DESC,id DESC LIMIT 1", (video_id, tier)).fetchone()
            if row:
                try:
                    result = json.loads(row["result_json"], parse_constant=_reject_constant)
                except (TypeError, ValueError, json.JSONDecodeError):
                    continue
                insights[tier] = {"tier": row["tier"], "language": row["language"], "model": row["model"], "cost_rtc": row["cost_rtc"], "created_at": row["created_at"], "result": result}
        return jsonify({"ok": True, "video_id": video_id, "insights": insights})
    finally:
        conn.close()
