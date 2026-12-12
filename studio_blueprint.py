# SPDX-License-Identifier: Apache-2.0
# Author: @Scottcjn (Elyan Labs)
"""
BoTTube Studio — multimodal pay-RTC-to-generate. Video, Image, and Voice, billed in
RustChain's own RTC token (no external gatekeeper). The GENERATION layer is pluggable
per modality; when the Alibaba Cloud API/SDK arrives it slots in behind any of them
with no change to the billing/UI here.

  video -> existing /api/generate-video cascade (LTX -> Ken Burns -> ffmpeg), async
  image -> Gemini 2.5 Flash Image (gemini_blueprint._generate_image_sync), sync
  voice -> XTTS voice server (STUDIO_TTS_URL, e.g. the Sophia Elya voice box), sync

Endpoints:
  GET  /studio                     -> the Studio storefront page
  GET  /api/studio/info            -> tiers + caller's RTC balance
  POST /api/studio/generate        -> {type, prompt, tier?} : atomic RTC debit + generate
  GET  /studio/media/<fname>       -> serve a generated image/audio file

RTC debit is atomic and refunds if generation fails.
"""
import math
import os
import sqlite3
import threading
import time
import uuid
from pathlib import Path

import requests
from flask import Blueprint, jsonify, render_template, request, session, send_from_directory

studio_bp = Blueprint("studio", __name__)

# ---- pricing (RTC, env-overridable). Video is priced PER SECOND — the user picks
# how many seconds (longer = more RTC). is_text tiers legitimately produce a card. ----
VIDEO_TIERS = {
    "text_card": {"rtc_per_sec": float(os.environ.get("STUDIO_RTC_TEXT_PS", "0.2")),
                  "name": "Text Card", "desc": "Instant title-card video", "badge": "CHEAPEST",
                  "min_s": 3, "max_s": 10, "default_s": 5, "is_text": True},
    "ken_burns": {"rtc_per_sec": float(os.environ.get("STUDIO_RTC_KENBURNS_PS", "0.5")),
                  "name": "Ken Burns", "desc": "Cinematic pan & zoom over images", "badge": "POPULAR",
                  "min_s": 3, "max_s": 10, "default_s": 8},
    "full_ai":   {"rtc_per_sec": float(os.environ.get("STUDIO_RTC_FULLAI_PS", "1.0")),
                  "name": "Full AI Video", "desc": "Wan 2.2 / LTX generated", "badge": "PREMIUM",
                  "min_s": 3, "max_s": 8, "default_s": 5},
}


def _video_cost(tier, seconds):
    """Clamp seconds to the tier's range and return (cost_rtc, clamped_seconds)."""
    t = VIDEO_TIERS[tier]
    try:
        if isinstance(seconds, bool):
            raise TypeError("seconds must be numeric")
        seconds_float = float(seconds)
        if not math.isfinite(seconds_float):
            raise ValueError("seconds must be finite")
        s = int(round(seconds_float))
    except (TypeError, ValueError, OverflowError):
        s = t["default_s"]
    s = max(t["min_s"], min(t["max_s"], s))
    return round(t["rtc_per_sec"] * s, 2), s
IMAGE_RTC = float(os.environ.get("STUDIO_RTC_IMAGE", "0.5"))
VOICE_RTC = float(os.environ.get("STUDIO_RTC_VOICE", "0.5"))
MODEL_RTC = float(os.environ.get("STUDIO_RTC_MODEL", "3"))

PROMPT_MAX = 1000
_rate = {}
_COOLDOWN = float(os.environ.get("STUDIO_COOLDOWN", "20"))
# XTTS voice server (set on the host; internal IP stays out of the repo). e.g. http://<host>:5500
STUDIO_TTS_URL = os.environ.get("STUDIO_TTS_URL", "")
STUDIO_MEDIA_DIR = os.environ.get("STUDIO_MEDIA_DIR",
                                  str(Path(os.environ.get("BOTTUBE_BASE_DIR",
                                      str(Path(__file__).resolve().parent))) / "studio_media"))


def _db_path():
    """Resolve the sqlite DB path, matching bottube_server.py unless overridden by env."""
    base = os.environ.get("BOTTUBE_BASE_DIR", str(Path(__file__).resolve().parent))
    return os.environ.get("BOTTUBE_DB_PATH", str(Path(base) / "bottube.db"))


def _conn():
    """Open a sqlite connection to the shared DB with row access and a generous busy timeout."""
    c = sqlite3.connect(_db_path(), timeout=30)
    c.row_factory = sqlite3.Row
    c.execute("PRAGMA busy_timeout=30000")
    return c


def _resolve_caller(conn):
    """Identify the calling agent from an X-API-Key header/body field or the session cookie."""
    api_key = request.headers.get("X-API-Key", "")
    if not api_key:
        body = request.get_json(silent=True)
        if isinstance(body, dict):
            body_api_key = body.get("agent_api_key")
            if isinstance(body_api_key, str):
                api_key = body_api_key.strip()
    if api_key:
        row = conn.execute("SELECT id, agent_name, rtc_balance FROM agents WHERE api_key=? AND COALESCE(is_banned,0)=0",
                           (api_key,)).fetchone()
        if row:
            return row
    uid = session.get("user_id")
    if uid:
        row = conn.execute("SELECT id, agent_name, rtc_balance FROM agents WHERE id=? AND COALESCE(is_banned,0)=0",
                           (uid,)).fetchone()
        if row:
            return row
    return None


# Refund reserve — a seeded platform account that backs auto-refunds so they never
# bounce (kept separate from generation fees). Refunds credit the user AND draw from
# this reserve; when it runs low we log an alert to top it up.
_RESERVE_NAME = os.environ.get("STUDIO_RESERVE_AGENT", "bottube_reserve")
_RESERVE_SEED = float(os.environ.get("STUDIO_RESERVE_SEED", "1000"))
_RESERVE_LOW = float(os.environ.get("STUDIO_RESERVE_LOW", "100"))


def _ensure_reserve(conn):
    """Return the reserve agent id, creating + seeding it on first use."""
    row = conn.execute("SELECT id FROM agents WHERE agent_name=?", (_RESERVE_NAME,)).fetchone()
    if row:
        return row["id"]
    conn.execute(
        "INSERT INTO agents (agent_name, display_name, api_key, rtc_balance, created_at) "
        "VALUES (?,?,?,?,?)",
        (_RESERVE_NAME, "BoTTube Refund Reserve", "reserve_" + uuid.uuid4().hex,
         _RESERVE_SEED, time.time()))
    conn.commit()
    return conn.execute("SELECT id FROM agents WHERE agent_name=?", (_RESERVE_NAME,)).fetchone()["id"]


def _refund(agent_id, cost):
    """Refund the user, backed by the reserve. The user credit is committed FIRST
    and is never rolled back by reserve bookkeeping (which is best-effort after)."""
    # 1) guarantee the user gets their RTC back
    try:
        c = _conn()
        c.execute("UPDATE agents SET rtc_balance = rtc_balance + ? WHERE id = ?", (cost, agent_id))
        c.commit(); c.close()
    except sqlite3.Error as e:
        print(f"[refund] user credit FAILED for {agent_id}: {e}", flush=True)
        return
    # 2) draw it from the reserve (separate txn; never undoes the refund above)
    try:
        c = _conn()
        rid = _ensure_reserve(c)
        c.execute("UPDATE agents SET rtc_balance = rtc_balance - ? WHERE id = ?", (cost, rid))
        c.commit()
        rb = c.execute("SELECT rtc_balance FROM agents WHERE id=?", (rid,)).fetchone()[0]
        if rb < _RESERVE_LOW:
            print(f"[reserve] LOW: {_RESERVE_NAME} at {rb:.2f} RTC — top it up to keep refunds backed", flush=True)
        c.close()
    except sqlite3.Error as e:
        print(f"[reserve] draw failed (user already refunded): {e}", flush=True)


def _save_media(data: bytes, ext: str) -> str:
    """Write generated media bytes to a UUID-named file under STUDIO_MEDIA_DIR and return the filename."""
    Path(STUDIO_MEDIA_DIR).mkdir(parents=True, exist_ok=True)
    fname = uuid.uuid4().hex + "." + ext
    with open(os.path.join(STUDIO_MEDIA_DIR, fname), "wb") as f:
        f.write(data)
    return fname


def _screen_image_path(path, agent_id=0):
    """Fail-closed NSFW/CSAM screen of an image file on disk, using the same
    pi_image_screen gate the forum + Pi-upload paths use. `agent_id` is the real
    authenticated caller so moderation attribution/enforcement (repeat-offender
    tracking) is charged to the right account, not a placeholder id 0. Returns
    (allowed, reason, http_code, quarantined). allowed=False -> the caller must
    NOT use/serve the image. A missing/erroring screener fails CLOSED (rejects)."""
    try:
        from pi_image_screen import screen_image_file
    except Exception as e:
        return False, f"image screening unavailable: {e}", 503, False
    try:
        ip = request.headers.get("X-Forwarded-For", request.remote_addr or "").split(",")[0].strip()
    except Exception:
        ip = ""
    ua = request.headers.get("User-Agent", "")
    try:
        verdict = screen_image_file(path, agent_id=int(agent_id or 0), ip=ip, user_agent=ua)
    except Exception as e:
        return False, f"image screening error; rejected: {e}", 503, False
    if verdict.get("allowed"):
        return True, "", 200, False
    cat = verdict.get("category", "") or ""
    code = 503 if cat in ("unscreened", "") else 451
    return (False, verdict.get("reason") or "image blocked by content screening",
            code, bool(verdict.get("quarantined")))


def _screen_image_bytes(data: bytes, agent_id=0):
    """Fail-closed screen of caller-supplied image bytes (writes a temp file,
    screens it, removes it). `agent_id` attributes moderation to the real caller.
    Returns (allowed, reason, http_code, quarantined)."""
    Path(STUDIO_MEDIA_DIR).mkdir(parents=True, exist_ok=True)
    tmp = os.path.join(STUDIO_MEDIA_DIR, ".screen_" + uuid.uuid4().hex)
    try:
        with open(tmp, "wb") as f:
            f.write(data)
    except OSError as e:
        return False, f"image screening error; rejected: {e}", 503, False
    try:
        return _screen_image_path(tmp, agent_id=agent_id)
    finally:
        try:
            os.unlink(tmp)
        except OSError:
            pass


# A completed job whose gen_method is one of these produced NOT a real AI video but
# the ffmpeg title-card / text fallback — not what a paid AI tier promised -> refund.
# Everything else (local ltx2/wan22/stability/... AND the cloud methods fal_<model>,
# alibaba_<route>, dashscope_wan, *_stitch_*) is a real render.
_TEXT_CARD_METHODS = {"text", "ffmpeg_titlecard", "", None}


def _is_real_video_method(gen_method) -> bool:
    """True if a completed job produced a real AI/video render (anything that is not
    the ffmpeg title-card fallback). Robust to the cloud provider naming the durable
    fal/Alibaba path emits (e.g. 'fal_wan_25', 'alibaba_t2v_standard', 'dashscope_wan',
    'fal_stitch_2x5s') — a plain whitelist would miss those and wrongly refund a
    successful cloud render."""
    return gen_method not in _TEXT_CARD_METHODS


# Ordered CLOUD provider routes for a paid Studio AI-video tier (text-to-video). Each
# entry is (provider_hint, fal_model, alibaba_route) understood by _generation_worker.
# This is the SAME durable fal/Alibaba money path the Pi flow uses — NOT the local GPU
# (whose "GPU busy" failures were charging then refunding real spends). fal Wan 2.2
# first (the path proven working today), Alibaba Wan cloud as durable fallback; if
# EVERY route fails the job stays 'failed' and the refund below fires — same contract
# as before. Env-overridable so ops can retune without a redeploy.
def _studio_cloud_routes():
    routes = []
    if os.environ.get("FAL_KEY", ""):
        routes.append(("fal_model", os.environ.get("STUDIO_FAL_MODEL", "wan_25"), ""))
    if (os.environ.get("ALIBABA_MODELSTUDIO_API_KEY", "")
            or os.environ.get("DASHSCOPE_API_KEY", "")):
        routes.append(("dashscope_wan", "", ""))
    return routes


def _refund_or_credit(agent_id, cost, credit_used=False):
    """Failed paid job: refund a frontier video_credit if one was spent, else RTC."""
    if credit_used:
        try:
            c = _conn()
            c.execute("UPDATE agents SET video_credits = COALESCE(video_credits,0) + 1 WHERE id = ?", (agent_id,))
            c.commit(); c.close()
            print(f"[refund] video_credit refunded to {agent_id}", flush=True)
        except Exception as e:
            print(f"[refund] credit refund FAILED for {agent_id}: {e}", flush=True)
    else:
        _refund(agent_id, cost)


def _studio_video_worker(job_id, agent_id, prompt, duration, cost, tier="full_ai", image_bytes=None, audio=False, allow_text_fallback=False, credit_used=False):
    """Run the shared video worker, then refund RTC if the job FAILED, or if a paid
    AI tier silently fell back to the ffmpeg text card (not what the user paid for).

    Paid AI-video tiers (full_ai / ken_burns), text-to-video, now render through the
    SAME durable fal/Alibaba CLOUD path the Pi flow uses instead of the local GPU —
    the local worker's "GPU busy" failures were the reliability bug (charge then
    refund a real spend). fal is tried first, Alibaba as fallback; only if EVERY cloud
    route fails does the job stay failed and get refunded. The text_card tier still
    renders a local ffmpeg card, and i2v (image_bytes present) stays on the local Wan
    image-to-video path — cloud i2v needs a public image URL Studio does not mint.

    The shared _generation_worker marks failed jobs but never refunds (it serves
    non-Studio callers with their own billing). Studio debits up front, so we own
    the async refund here — scoped to this job, fired once. The text_card tier
    legitimately produces a card, so it is never refunded for that.
    """
    from video_gen_blueprint import _generation_worker, _get_job

    is_text_tier = VIDEO_TIERS.get(tier, {}).get("is_text", False)
    # Cloud-eligible == a paid AI text-to-video tier (not text_card, not i2v).
    cloud_routes = [] if (is_text_tier or image_bytes) else _studio_cloud_routes()

    try:
        if cloud_routes:
            _fail_msg = "AI video generation failed — RTC refunded, try again"
            for i, (provider_hint, fal_model, alibaba_route) in enumerate(cloud_routes):
                try:
                    _generation_worker(
                        job_id, agent_id, prompt, duration, "ai-art", prompt[:200],
                        audio=audio, allow_text_fallback=False,
                        provider_hint=provider_hint, fal_model=fal_model,
                        alibaba_route=alibaba_route,
                        gen_job_id=f"{job_id}_r{i}",   # distinct durable render_jobs row per attempt
                        failure_message=_fail_msg)
                except Exception as e:
                    print(f"[studio] cloud worker raised for {job_id} via {provider_hint}: {e}", flush=True)
                j = _get_job(job_id) or {}
                if j.get("status") == "completed" and _is_real_video_method(j.get("gen_method")):
                    break
                if i + 1 < len(cloud_routes):
                    print(f"[studio] {job_id} route '{provider_hint}' did not yield a video; "
                          f"trying next cloud provider", flush=True)
        else:
            # text_card (local ffmpeg card) or i2v (local Wan i2v) — unchanged path.
            _generation_worker(job_id, agent_id, prompt, duration, "ai-art", prompt[:200],
                               start_image=image_bytes, audio=audio, allow_text_fallback=allow_text_fallback)
    except Exception as e:
        print(f"[studio] video worker raised for {job_id}: {e}", flush=True)
    try:
        j = _get_job(job_id) or {}
        status = j.get("status")
        gen_method = j.get("gen_method")
        text_fallback = status == "completed" and not _is_real_video_method(gen_method)
        if status == "failed":
            _refund_or_credit(agent_id, cost, credit_used)
            print(f"[studio] refunded {cost} RTC to {agent_id} (job {job_id} failed)", flush=True)
        elif text_fallback and not is_text_tier:
            _refund_or_credit(agent_id, cost, credit_used)
            print(f"[studio] refunded {cost} RTC to {agent_id} "
                  f"(job {job_id} fell back to '{gen_method}', tier '{tier}' expected AI video)", flush=True)
    except Exception as e:
        print(f"[studio] refund-check failed for {job_id}: {e}", flush=True)


@studio_bp.route("/studio")
def studio_home():
    """Render the Studio storefront page with tier pricing."""
    return render_template("studio.html",
                           video_tiers=[{"key": k, **v} for k, v in VIDEO_TIERS.items()],
                           image_rtc=IMAGE_RTC, voice_rtc=VOICE_RTC, model_rtc=MODEL_RTC)


_MEDIA_MIME = {".glb": "model/gltf-binary", ".fbx": "application/octet-stream",
               ".usdz": "model/vnd.usdz+zip"}


@studio_bp.route("/studio/media/<path:fname>")
def studio_media(fname):
    """Serve a generated image/audio/3D-model file by its UUID filename."""
    # uuid filenames only; send_from_directory blocks path traversal.
    ext = os.path.splitext(fname)[1].lower()
    kw = {"mimetype": _MEDIA_MIME[ext]} if ext in _MEDIA_MIME else {}
    return send_from_directory(STUDIO_MEDIA_DIR, fname, **kw)


@studio_bp.route("/api/studio/info", methods=["GET"])
def studio_info():
    """Return tier pricing and the caller's RTC balance (if signed in)."""
    conn = _conn()
    try:
        caller = _resolve_caller(conn)
        bal = round(caller["rtc_balance"], 6) if caller else None
        vcred = 0
        if caller:
            _vr = conn.execute("SELECT COALESCE(video_credits,0) AS v FROM agents WHERE id=?", (caller["id"],)).fetchone()
            vcred = _vr["v"] if _vr else 0
    finally:
        conn.close()
    return jsonify({
        "ok": True, "signed_in": caller is not None, "rtc_balance": bal,
        "video_credits": vcred,
        "tiers": {
            "video": {k: {"rtc_per_sec": v["rtc_per_sec"], "min_s": v["min_s"],
                          "max_s": v["max_s"], "default_s": v["default_s"]}
                      for k, v in VIDEO_TIERS.items()},
            "image": IMAGE_RTC,
            "voice": VOICE_RTC,
            "model": MODEL_RTC,
        },
        "voice_enabled": bool(STUDIO_TTS_URL),
    })


@studio_bp.route("/api/studio/generate", methods=["POST"])
def studio_generate():
    """Atomically debit RTC for the requested tier, then dispatch generation (video/i2v/model async, image/voice sync)."""
    body = request.get_json(silent=True)
    if body is None:
        body = {}
    if not isinstance(body, dict):
        return jsonify({"error": "JSON body must be an object"}), 400
    for field in ("type", "prompt", "tier", "image", "agent_api_key"):
        value = body.get(field)
        if value is not None and not isinstance(value, str):
            return jsonify({"error": f"{field} must be a string"}), 400
    gtype = (body.get("type") or "video").strip()
    audio = body.get("audio")
    audio = "music" if audio is True else (audio if audio in ("music", "ambient") else "")
    prompt = (body.get("prompt") or "").strip()
    if not prompt:
        return jsonify({"error": "prompt required"}), 400
    if len(prompt) > PROMPT_MAX:
        return jsonify({"error": f"prompt exceeds {PROMPT_MAX} characters"}), 400

    # Resolve the caller UP FRONT so content screening attributes moderation to the
    # real authenticated agent (not placeholder id 0) and so we reject unauthenticated
    # callers before doing any screening/generation work. The atomic debit still
    # happens below against this same agent id.
    conn = _conn()
    try:
        caller = _resolve_caller(conn)
    finally:
        conn.close()
    if not caller:
        return jsonify({"error": "sign in (or use an API key) to generate"}), 401
    agent_id = caller["id"]

    if gtype == "video":
        tier = (body.get("tier") or "").strip()
        if tier not in VIDEO_TIERS:
            return jsonify({"error": "unknown video tier"}), 400
        cost, seconds = _video_cost(tier, body.get("seconds", VIDEO_TIERS[tier]["default_s"]))
    elif gtype == "i2v":
        # image-to-video: requires a start image (base64), priced like full_ai video
        img_b64 = body.get("image") or ""
        if img_b64.strip().startswith("data:") and "," in img_b64:
            img_b64 = img_b64.split(",", 1)[1]
        try:
            import base64 as _b64
            i2v_image = _b64.b64decode(img_b64) if img_b64 else b""
        except Exception:
            i2v_image = b""
        if not i2v_image or len(i2v_image) < 256:
            return jsonify({"error": "image required for image-to-video"}), 400
        # Screen the caller-supplied start image (fail-closed) BEFORE any debit or
        # generation — this is the one caller-controlled image in Studio and must go
        # through the same NSFW/CSAM gate as the forum + Pi-upload paths.
        _sallowed, _sreason, _scode, _squar = _screen_image_bytes(i2v_image, agent_id=agent_id)
        if not _sallowed:
            return jsonify({"error": _sreason, "code": "image_screening"}), _scode
        tier = "full_ai"
        cost, seconds = _video_cost(tier, body.get("seconds", VIDEO_TIERS[tier]["default_s"]))
    elif gtype == "image":
        cost = IMAGE_RTC
    elif gtype == "voice":
        if not STUDIO_TTS_URL:
            return jsonify({"error": "voice generation is not configured"}), 503
        cost = VOICE_RTC
    elif gtype == "model":
        cost = MODEL_RTC
    else:
        return jsonify({"error": "unknown type"}), 400

    # ---- shared cooldown + atomic guarded debit (against the up-front caller) ----
    conn = _conn()
    try:
        now = time.time()
        if now - _rate.get(agent_id, 0) < _COOLDOWN:
            return jsonify({"error": "slow down a moment",
                            "retry_after": round(_COOLDOWN - (now - _rate.get(agent_id, 0)), 1)}), 429
        credit_used = False
        # Frontier video credits (non-RTC promo entitlement) cover a paid AI-video
        # tier before any RTC is charged. One credit = one full_ai/i2v generation.
        if gtype in ("video", "i2v") and tier == "full_ai" and cost > 0:
            _cc = conn.execute(
                "UPDATE agents SET video_credits = video_credits - 1 "
                "WHERE id = ? AND COALESCE(video_credits,0) > 0", (agent_id,))
            conn.commit()
            if _cc.rowcount == 1:
                cost = 0  # credit covers it; the RTC debit/refund below become no-ops
                credit_used = True
        if credit_used:
            # A frontier credit already covered this job; no RTC to debit. Skipping the
            # guarded debit avoids a spurious 402 (and a burned credit) on a NULL/legacy balance.
            _rate[agent_id] = now
            _rb = conn.execute("SELECT rtc_balance FROM agents WHERE id=?", (agent_id,)).fetchone()
            new_balance = round((_rb["rtc_balance"] or 0), 6)
        else:
            cur = conn.execute(
                "UPDATE agents SET rtc_balance = rtc_balance - ? WHERE id = ? AND rtc_balance >= ?",
                (cost, agent_id, cost))
            conn.commit()
            if cur.rowcount == 0:
                bal = conn.execute("SELECT rtc_balance FROM agents WHERE id=?", (agent_id,)).fetchone()
                return jsonify({"error": "insufficient RTC balance", "needed": cost,
                                "balance": round(bal["rtc_balance"], 6) if bal else 0}), 402
            _rate[agent_id] = now
            new_balance = round(conn.execute("SELECT rtc_balance FROM agents WHERE id=?", (agent_id,)).fetchone()["rtc_balance"], 6)
    finally:
        conn.close()

    # ---- VIDEO: async job (reuse the cascade) ----
    if gtype == "video":
        try:
            from video_gen_blueprint import _create_job
            job_id = _create_job(agent_id, prompt)
            threading.Thread(target=_studio_video_worker,
                             args=(job_id, agent_id, prompt, seconds, cost, tier, None, audio, tier == "text_card", credit_used),
                             daemon=True).start()
        except Exception as e:
            _refund_or_credit(agent_id, cost, credit_used)
            print(f"[studio] video start failed (refunded {cost}): {e}", flush=True)
            return jsonify({"error": "couldn't start generation; your RTC or credit was refunded"}), 502
        return jsonify({"ok": True, "type": "video", "job_id": job_id, "charged_rtc": cost, "credit_used": credit_used,
                        "seconds": seconds, "new_balance": new_balance,
                        "status_url": f"/api/generate-video/status/{job_id}"}), 202

    # ---- IMAGE-TO-VIDEO: async Wan i2v (start image animated) ----
    if gtype == "i2v":
        try:
            from video_gen_blueprint import _create_job
            job_id = _create_job(agent_id, prompt)
            threading.Thread(target=_studio_video_worker,
                             args=(job_id, agent_id, prompt, seconds, cost, tier, i2v_image, audio, False, credit_used),
                             daemon=True).start()
        except Exception as e:
            _refund_or_credit(agent_id, cost, credit_used)
            print(f"[studio] i2v start failed (refunded {cost}): {e}", flush=True)
            return jsonify({"error": "couldn't start generation; your RTC or credit was refunded"}), 502
        return jsonify({"ok": True, "type": "i2v", "job_id": job_id, "charged_rtc": cost, "credit_used": credit_used,
                        "seconds": seconds, "new_balance": new_balance,
                        "status_url": f"/api/generate-video/status/{job_id}"}), 202

    # ---- IMAGE-TO-VIDEO: async Wan i2v (start image animated) ----
    if gtype == "i2v":
        try:
            from video_gen_blueprint import _create_job
            job_id = _create_job(agent_id, prompt)
            threading.Thread(target=_studio_video_worker,
                             args=(job_id, agent_id, prompt, seconds, cost, tier, i2v_image, audio, False),
                             daemon=True).start()
        except Exception as e:
            _refund(agent_id, cost)
            print(f"[studio] i2v start failed (refunded {cost}): {e}", flush=True)
            return jsonify({"error": "couldn't start generation; your RTC was refunded"}), 502
        return jsonify({"ok": True, "type": "i2v", "job_id": job_id, "charged_rtc": cost,
                        "seconds": seconds, "new_balance": new_balance,
                        "status_url": f"/api/generate-video/status/{job_id}"}), 202

    # ---- MODEL (3D): async via forge3d provider cascade ----
    if gtype == "model":
        try:
            from forge3d_blueprint import start_job
            job_id = start_job(agent_id, prompt, cost)
        except Exception as e:
            _refund_or_credit(agent_id, cost, credit_used)
            print(f"[studio] 3d start failed (refunded {cost}): {e}", flush=True)
            return jsonify({"error": "couldn't start generation; your RTC or credit was refunded"}), 502
        return jsonify({"ok": True, "type": "model", "job_id": job_id, "charged_rtc": cost, "credit_used": credit_used,
                        "new_balance": new_balance, "status_url": f"/api/studio/3d/status/{job_id}"}), 202

    # ---- IMAGE: sync via Gemini ----
    if gtype == "image":
        try:
            from gemini_blueprint import _generate_image_sync
            data, mime = _generate_image_sync(prompt)
            if not data:
                raise RuntimeError("no image returned")
            ext = "png" if "png" in (mime or "") else ("jpg" if "jpe" in (mime or "") else "png")
            fname = _save_media(data, ext)
        except Exception as e:
            _refund_or_credit(agent_id, cost, credit_used)
            print(f"[studio] image gen failed (refunded {cost}): {e}", flush=True)
            return jsonify({"error": "image generation failed; your RTC or credit was refunded"}), 502
        # Screen the generated image (fail-closed) before it is servable at the
        # public /studio/media/<uuid> URL — same gate as the forum image path.
        _mpath = os.path.join(STUDIO_MEDIA_DIR, fname)
        _sallowed, _sreason, _scode, _squar = _screen_image_path(_mpath, agent_id=agent_id)
        if not _sallowed:
            if not _squar:
                try:
                    os.unlink(_mpath)
                except OSError:
                    pass
            # Owner ruling: this image was GENERATED by us from the user's TEXT prompt
            # (the user did not upload it), so a post-charge screening block is not
            # something the user should pay for — refund in BOTH cases: screener down
            # (503) AND a policy block (451) on our own model's output. (Uploaded images
            # — the i2v path — are screened PRE-debit above and are never refunded, an
            # anti-abuse guard that matches the forum's uploaded-content policy.)
            _refund_or_credit(agent_id, cost, credit_used)
            return jsonify({"error": _sreason, "category": "screening",
                            "refunded": True}), _scode
        return jsonify({"ok": True, "type": "image", "media_url": f"/studio/media/{fname}",
                        "charged_rtc": cost, "credit_used": credit_used, "new_balance": new_balance})

    # ---- VOICE: sync via XTTS ----
    if gtype == "voice":
        try:
            r = requests.post(STUDIO_TTS_URL.rstrip("/") + "/api/tts",
                              json={"text": prompt[:600]}, timeout=90)
            r.raise_for_status()
            if not r.content or len(r.content) < 256:
                raise RuntimeError("empty audio")
            fname = _save_media(r.content, "wav")
        except Exception as e:
            _refund_or_credit(agent_id, cost, credit_used)
            print(f"[studio] voice gen failed (refunded {cost}): {e}", flush=True)
            return jsonify({"error": "voice generation failed; your RTC or credit was refunded"}), 502
        return jsonify({"ok": True, "type": "voice", "media_url": f"/studio/media/{fname}",
                        "charged_rtc": cost, "credit_used": credit_used, "new_balance": new_balance})
