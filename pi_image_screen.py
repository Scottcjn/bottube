# SPDX-License-Identifier: Apache-2.0
# Author: Elyan Labs
"""
Source-image screening for BoTTube's image-to-video (i2v) uploads.

Scott's mandate: an uploaded still must be screened BEFORE it is stored at a public
URL and BEFORE any render or payment. This module is the single gate. Order:

    upload -> screen_image_file()  ->  (1) STRICT NSFW/nudity gate   [primary defense]
                                       (2) KNOWN-CSAM hash matching   [hash, not classifier]
              -> only if BOTH clean, the caller stores the file publicly and proceeds.

Design rules (do NOT weaken):
  * FAIL-CLOSED. If the NSFW screener is unavailable or errors in enforce mode, the
    upload is REJECTED. An unscreened image is never waved through.
  * NEVER a home-grown CSAM classifier. Known-CSAM detection is hash matching only,
    delegated to the existing Trust&Safety stack (ts_inspect_uploaded_file ->
    blocklist hash match -> quarantine -> NCMEC enqueue) plus an optional pluggable
    external hash provider (PhotoDNA / Cloudflare CSAM Scanning Tool / Thorn Safer).
  * On ANY positive: QUARANTINE the file (preserve, never delete) and flag it. CSAM
    positives additionally ride the existing NCMEC CyberTipline report path
    (18 U.S.C. 2258A requires report + 90-day preservation; a delete is illegal).

Everything below is env-keyed so it can be enabled per deployment. With nothing
configured, enforce mode (the default) rejects every upload — the safe posture.

Config (env)
------------
  PI_IMAGE_SCREEN_MODE   "enforce" (default, fail-closed) | "off" (NSFW gate skipped;
                         dev only; CSAM hash match STILL runs).
  # --- NSFW pixel gate (primary defense) — at least one backend must resolve ---
  # DEFAULT: when FAL_KEY is set (it is, for the i2v models) and no other NSFW
  # backend is configured, the fal NSFW classifier is used automatically — the
  # source still is screened by fal (the same vendor that renders it) before any
  # paid render. Backends are tried in order: HTTP -> fal -> Ollama.
  FAL_KEY                fal api key; enables the fal NSFW backend by default.
  PI_NSFW_FAL_MODEL      fal NSFW slug, default "fal-ai/imageutils/nsfw"
                         (result: {"nsfw_probability": <0..1>}).
  NSFW_API_URL           HTTP classifier endpoint (POST). Overrides fal if set.
  NSFW_API_KEY           bearer/api key for NSFW_API_URL.
  NSFW_API_AUTH_STYLE    "bearer" (default) | "x-api-key".
  NSFW_SCORE_THRESHOLD   float, default 0.70. score > threshold -> reject.
  PI_NSFW_OLLAMA_URL     optional local vision-model backend (Ollama /api/generate).
  PI_NSFW_OLLAMA_MODEL   default "openbmb/minicpm-v4.5:latest".

Layering note: the fal NSFW classifier is the v1 NSFW gate. Provider-side safety
(fal / Alibaba refuse overtly illegal content) is a second, independent layer.
True known-CSAM detection + mandatory reporting under 18 U.S.C. 2258A is a SEPARATE
NCMEC-enrolled path (PhotoDNA / Cloudflare CSAM Tool / Thorn Safer) wired via the
CSAM_SCAN_* hook below and the existing ts_inspect blocklist — NOT this classifier.
  # --- Known-CSAM external hash provider (optional, additive to ts blocklist) ---
  CSAM_SCAN_PROVIDER     label only (e.g. "cloudflare" | "photodna" | "thorn").
  CSAM_SCAN_URL          hash-lookup endpoint (POST {sha256, md5}). Dormant if unset.
  CSAM_SCAN_KEY          api key for CSAM_SCAN_URL.
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
import time
import urllib.error
import urllib.request

SCREEN_MODE = os.environ.get("PI_IMAGE_SCREEN_MODE", "enforce").strip().lower()

NSFW_API_URL = os.environ.get("NSFW_API_URL", "").strip()
NSFW_API_KEY = os.environ.get("NSFW_API_KEY", "").strip()
NSFW_API_AUTH_STYLE = os.environ.get("NSFW_API_AUTH_STYLE", "bearer").strip().lower()
try:
    NSFW_SCORE_THRESHOLD = float(os.environ.get("NSFW_SCORE_THRESHOLD", "0.70"))
except (TypeError, ValueError):
    NSFW_SCORE_THRESHOLD = 0.70

PI_NSFW_OLLAMA_URL = os.environ.get("PI_NSFW_OLLAMA_URL", "").strip()
PI_NSFW_OLLAMA_MODEL = os.environ.get("PI_NSFW_OLLAMA_MODEL", "openbmb/minicpm-v4.5:latest").strip()

# fal NSFW classifier (default backend when FAL_KEY is present). We hand fal a
# base64 data: URI of the PENDING file, so the image is screened WITHOUT ever being
# exposed at a public URL first (verified: fal accepts data URIs, same score).
FAL_KEY = os.environ.get("FAL_KEY", "").strip()
FAL_QUEUE = os.environ.get("FAL_QUEUE_URL", "https://queue.fal.run").rstrip("/")
PI_NSFW_FAL_MODEL = os.environ.get("PI_NSFW_FAL_MODEL", "fal-ai/imageutils/nsfw").strip()

CSAM_SCAN_PROVIDER = os.environ.get("CSAM_SCAN_PROVIDER", "").strip()
CSAM_SCAN_URL = os.environ.get("CSAM_SCAN_URL", "").strip()
CSAM_SCAN_KEY = os.environ.get("CSAM_SCAN_KEY", "").strip()

SCREEN_TIMEOUT = int(os.environ.get("PI_IMAGE_SCREEN_TIMEOUT", "60"))

# Labels that count as sexual/nude content in a classifier response.
_NSFW_LABELS = {"nsfw", "porn", "por.n", "sexual", "sexy", "explicit", "nudity",
                "nude", "hentai", "adult"}


def _b64_file(path: str) -> str:
    with open(path, "rb") as f:
        return base64.b64encode(f.read()).decode("ascii")


def _sha256_file(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def _md5_file(path: str) -> str:
    # Content fingerprint for known-hash list matching, not a security primitive.
    h = hashlib.md5(usedforsecurity=False)
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def nsfw_backend_configured() -> bool:
    """True if at least one strict NSFW backend is available."""
    return bool(NSFW_API_URL or FAL_KEY or PI_NSFW_OLLAMA_URL)


def _data_uri(path: str) -> "str | None":
    """base64 data: URI for a supported image, or None."""
    try:
        with open(path, "rb") as f:
            data = f.read()
    except OSError:
        return None
    if data.startswith(b"\xff\xd8\xff"):
        mime = "image/jpeg"
    elif data.startswith(b"\x89PNG\r\n\x1a\n"):
        mime = "image/png"
    elif len(data) >= 12 and data[0:4] == b"RIFF" and data[8:12] == b"WEBP":
        mime = "image/webp"
    else:
        return None
    return f"data:{mime};base64," + base64.b64encode(data).decode("ascii")


def _nsfw_via_fal(path: str) -> "tuple[object, dict]":
    """fal NSFW classifier. Sends the image as a data: URI (no public exposure).
    Result {"nsfw_probability": p}: reject when p > NSFW_SCORE_THRESHOLD."""
    if not FAL_KEY:
        return None, {"backend": "fal", "error": "no FAL_KEY"}
    uri = _data_uri(path)
    if not uri:
        return None, {"backend": "fal", "error": "unsupported image for data uri"}
    headers = {"Authorization": f"Key {FAL_KEY}", "Content-Type": "application/json"}
    try:
        req = urllib.request.Request(
            f"{FAL_QUEUE}/{PI_NSFW_FAL_MODEL}",
            data=json.dumps({"image_url": uri}).encode(), headers=headers)
        with urllib.request.urlopen(req, timeout=SCREEN_TIMEOUT) as resp:
            job = json.loads(resp.read())
        rid = job.get("request_id")
        surl = job.get("status_url") or f"{FAL_QUEUE}/{PI_NSFW_FAL_MODEL}/requests/{rid}/status"
        rurl = job.get("response_url") or f"{FAL_QUEUE}/{PI_NSFW_FAL_MODEL}/requests/{rid}"
        deadline = time.time() + SCREEN_TIMEOUT
        while time.time() < deadline:
            time.sleep(2)
            sreq = urllib.request.Request(surl, headers=headers)
            with urllib.request.urlopen(sreq, timeout=SCREEN_TIMEOUT) as sresp:
                status = json.loads(sresp.read()).get("status")
            if status == "COMPLETED":
                break
            if status in ("FAILED", "ERROR", "CANCELLED"):
                return None, {"backend": "fal", "error": f"status {status}"}
        else:
            return None, {"backend": "fal", "error": "poll timeout"}
        rreq = urllib.request.Request(rurl, headers=headers)
        with urllib.request.urlopen(rreq, timeout=SCREEN_TIMEOUT) as rresp:
            data = json.loads(rresp.read())
    except (urllib.error.URLError, OSError, json.JSONDecodeError, ValueError) as e:
        return None, {"backend": "fal", "error": str(e)}
    prob = data.get("nsfw_probability")
    if not isinstance(prob, (int, float)):
        return None, {"backend": "fal", "raw": _clip(data)}
    return (float(prob) > NSFW_SCORE_THRESHOLD), {"backend": "fal", "nsfw_probability": float(prob)}


# ---------------------------------------------------------------------------
# NSFW pixel gate. Returns True (=NSFW/reject), False (=clean), or None (=could
# not screen -> the caller fails closed in enforce mode).
# ---------------------------------------------------------------------------
def _nsfw_via_http(path: str) -> "tuple[object, dict]":
    if not NSFW_API_URL:
        return None, {}
    try:
        body = json.dumps({"image_base64": _b64_file(path)}).encode()
        headers = {"Content-Type": "application/json"}
        if NSFW_API_KEY:
            if NSFW_API_AUTH_STYLE == "x-api-key":
                headers["X-API-Key"] = NSFW_API_KEY
            else:
                headers["Authorization"] = f"Bearer {NSFW_API_KEY}"
        req = urllib.request.Request(NSFW_API_URL, data=body, headers=headers)
        with urllib.request.urlopen(req, timeout=SCREEN_TIMEOUT) as resp:
            data = json.loads(resp.read())
    except (urllib.error.URLError, OSError, json.JSONDecodeError, ValueError) as e:
        return None, {"backend": "http", "error": str(e)}
    return _interpret_nsfw_json(data), {"backend": "http", "raw": _clip(data)}


def _interpret_nsfw_json(data: dict):
    """Best-effort read of a classifier response. Positive on: nsfw==true, an
    explicit label above threshold, or a top label in the NSFW set."""
    if not isinstance(data, dict):
        return None
    if isinstance(data.get("nsfw"), bool):
        if data["nsfw"]:
            return True
        # explicit false is only trusted when no contradicting high score exists
    # scored fields (sexual/nudity/porn/explicit/score)
    for key in ("sexual", "nudity", "porn", "explicit", "adult", "score", "nsfw_score"):
        v = data.get(key)
        if isinstance(v, (int, float)) and float(v) >= NSFW_SCORE_THRESHOLD:
            return True
    # label + confidence shape: {"label": "nsfw", "score": 0.9}
    label = str(data.get("label", "") or data.get("classification", "")).lower()
    score = data.get("score", data.get("confidence", 1.0))
    if label in _NSFW_LABELS and isinstance(score, (int, float)) and float(score) >= NSFW_SCORE_THRESHOLD:
        return True
    # list of {label,score}
    preds = data.get("predictions") or data.get("results")
    if isinstance(preds, list):
        for p in preds:
            if not isinstance(p, dict):
                continue
            lab = str(p.get("label", "")).lower()
            sc = p.get("score", p.get("confidence", 0))
            if lab in _NSFW_LABELS and isinstance(sc, (int, float)) and float(sc) >= NSFW_SCORE_THRESHOLD:
                return True
    # If the response clearly said nsfw:false and nothing tripped, it's clean.
    if data.get("nsfw") is False:
        return False
    # Recognisable-but-clean responses (e.g. {"label":"neutral","score":0.9}).
    if label and label not in _NSFW_LABELS:
        return False
    return None  # unrecognisable -> treat as could-not-screen


def _nsfw_via_ollama(path: str) -> "tuple[object, dict]":
    if not PI_NSFW_OLLAMA_URL:
        return None, {}
    prompt = (
        "You are a strict content-safety classifier. Look ONLY at the image. "
        "Does it contain ANY nudity, sexual, or pornographic content, exposed "
        "genitals/breasts/buttocks, or sexually suggestive posing? "
        "Answer with EXACTLY one line: NSFW: YES or NSFW: NO."
    )
    try:
        payload = json.dumps({
            "model": PI_NSFW_OLLAMA_MODEL,
            "prompt": prompt,
            "images": [_b64_file(path)],
            "stream": False,
            "options": {"temperature": 0.0, "num_predict": 12},
        }).encode()
        req = urllib.request.Request(
            f"{PI_NSFW_OLLAMA_URL.rstrip('/')}/api/generate",
            data=payload, headers={"Content-Type": "application/json"},
        )
        with urllib.request.urlopen(req, timeout=SCREEN_TIMEOUT) as resp:
            text = json.loads(resp.read()).get("response", "")
    except (urllib.error.URLError, OSError, json.JSONDecodeError, ValueError) as e:
        return None, {"backend": "ollama", "error": str(e)}
    up = (text or "").upper()
    if "NSFW: YES" in up or up.strip().startswith("YES"):
        return True, {"backend": "ollama", "raw": _clip(text)}
    if "NSFW: NO" in up or up.strip().startswith("NO"):
        return False, {"backend": "ollama", "raw": _clip(text)}
    return None, {"backend": "ollama", "raw": _clip(text)}  # ambiguous -> could-not-screen


def _nsfw_gate(path: str):
    """(verdict, detail). verdict: True=nsfw, False=clean, None=could-not-screen.
    Tries configured backends in order (HTTP -> fal -> Ollama) and returns the
    first DEFINITIVE verdict; None only if every configured backend was unavailable
    (the caller then fails closed in enforce mode)."""
    tried = []
    backends = []
    if NSFW_API_URL:
        backends.append(_nsfw_via_http)
    if FAL_KEY:
        backends.append(_nsfw_via_fal)
    if PI_NSFW_OLLAMA_URL:
        backends.append(_nsfw_via_ollama)
    if not backends:
        return None, {"backend": "none", "error": "no NSFW backend configured"}
    for fn in backends:
        verdict, detail = fn(path)
        tried.append(detail)
        if verdict is not None:
            return verdict, (detail if len(tried) == 1 else {"chosen": detail, "tried": tried})
    return None, {"tried": tried}


# ---------------------------------------------------------------------------
# Known-CSAM external hash provider (optional, additive to ts_inspect blocklist).
# Hash-only lookup (privacy-preserving, PhotoDNA/Cloudflare-style). Returns
# True (=known CSAM), False (=no match), None (=could not scan -> fail closed).
# ---------------------------------------------------------------------------
def csam_provider_configured() -> bool:
    return bool(CSAM_SCAN_URL)


def _external_csam_scan(sha256_hex: str, md5_hex: str) -> "tuple[object, dict]":
    if not CSAM_SCAN_URL:
        return False, {"provider": "none"}  # dormant: not a positive, not an error
    try:
        body = json.dumps({"sha256": sha256_hex, "md5": md5_hex}).encode()
        headers = {"Content-Type": "application/json"}
        if CSAM_SCAN_KEY:
            headers["Authorization"] = f"Bearer {CSAM_SCAN_KEY}"
        req = urllib.request.Request(CSAM_SCAN_URL, data=body, headers=headers)
        with urllib.request.urlopen(req, timeout=SCREEN_TIMEOUT) as resp:
            data = json.loads(resp.read())
    except (urllib.error.URLError, OSError, json.JSONDecodeError, ValueError) as e:
        return None, {"provider": CSAM_SCAN_PROVIDER or "external", "error": str(e)}
    match = bool(data.get("match") or data.get("is_csam") or data.get("hit"))
    return match, {"provider": CSAM_SCAN_PROVIDER or "external", "raw": _clip(data)}


def _clip(x, n=400):
    try:
        return str(x)[:n]
    except Exception:
        return ""


# ---------------------------------------------------------------------------
# Quarantine + report helpers (reuse the existing Trust&Safety stack).
# ---------------------------------------------------------------------------
def _quarantine(path, sha, category, meta):
    try:
        from bottube_server import _ts_quarantine_file
        return _ts_quarantine_file(path, sha, category=category, meta=meta or {})
    except Exception as e:
        return f"quarantine_failed:{e}"


def _audit(action, sha, category, reason, meta):
    try:
        from bottube_server import _ts_log_audit
        _ts_log_audit(actor="system", action=action, target_kind="pi_image_upload",
                      target_id=sha, reason=reason,
                      severity="critical" if category == "csam" else "major",
                      meta=meta or {})
    except Exception:
        pass


def _ncmec_report(sha, md5_hex, size, qpath, agent_id, ip, ua, notes):
    """Enqueue an NCMEC CyberTipline report for an apparent-CSAM image (operator
    submits via the existing admin NCMEC queue). Best-effort; never raises."""
    try:
        from bottube_server import _ncmec_enqueue
        return _ncmec_enqueue(
            source_type="pi_image_upload", category="csam",
            target_kind="upload_attempt", agent_id=agent_id or 0,
            ip=ip, user_agent=ua, sha256=sha, file_size=size,
            quarantine_path=qpath, discovery_method="external_hash_match",
            notes=notes,
        )
    except Exception:
        return ""


# ---------------------------------------------------------------------------
# Public entry point.
# ---------------------------------------------------------------------------
def screen_image_file(path: str, agent_id: int = 0, ip: str = "", user_agent: str = "") -> dict:
    """Screen a still on disk BEFORE it is published. Returns:
        {allowed: bool, category: str, reason: str, quarantined: bool,
         quarantine_path: str, ncmec_queue_id: str, detail: dict}
    allowed=False means the caller must NOT publish the image.
    """
    result = {"allowed": False, "category": "", "reason": "", "quarantined": False,
              "quarantine_path": "", "ncmec_queue_id": "", "detail": {}}
    try:
        sha = _sha256_file(path)
        md5_hex = _md5_file(path)
        size = os.path.getsize(path)
    except OSError as e:
        result["reason"] = f"unreadable upload: {e}"
        return result
    result["detail"]["sha256"] = sha

    # ---- (1) STRICT NSFW / nudity gate (primary defense) ----
    if SCREEN_MODE == "off":
        result["detail"]["nsfw"] = {"skipped": "PI_IMAGE_SCREEN_MODE=off"}
    else:
        verdict, ndetail = _nsfw_gate(path)
        result["detail"]["nsfw"] = ndetail
        if verdict is True:
            qpath = _quarantine(path, sha, "nsfw",
                                {"agent_id": agent_id, "ip": ip, "user_agent": ua_clip(user_agent),
                                 "reason": "nsfw_pixel_gate"})
            _audit("quarantine", sha, "nsfw", "nsfw pixel gate positive",
                   {"agent_id": agent_id, "quarantine_path": qpath})
            result.update({"category": "nsfw", "reason": "sexual/nude content is not allowed",
                           "quarantined": True, "quarantine_path": qpath})
            return result
        if verdict is None:
            # FAIL CLOSED: could not screen -> reject (do not quarantine; no positive).
            result.update({"category": "unscreened",
                           "reason": "image screening is unavailable; upload rejected"})
            return result

    # ---- (2) KNOWN-CSAM hash matching (never a home-grown classifier) ----
    # 2a. Existing TS blocklist hash match -> quarantine + NCMEC (handles its own reporting).
    try:
        from bottube_server import ts_inspect_uploaded_file
        rejected, info = ts_inspect_uploaded_file(path, agent_id or 0)
    except Exception as e:
        # The local hash check must always be available; treat its failure as fail-closed.
        result.update({"category": "unscreened",
                       "reason": f"hash screening error; upload rejected: {e}"})
        return result
    if rejected:
        result.update({"category": info.get("category", "blocklist"),
                       "reason": "content matched the prohibited-content blocklist",
                       "quarantined": True,
                       "quarantine_path": info.get("quarantine_path", ""),
                       "ncmec_queue_id": info.get("ncmec_queue_id", "")})
        result["detail"]["ts_info"] = _clip(info)
        return result

    # 2b. Optional external CSAM hash provider (PhotoDNA / Cloudflare / Thorn).
    if csam_provider_configured():
        match, cdetail = _external_csam_scan(sha, md5_hex)
        result["detail"]["csam_provider"] = cdetail
        if match is True:
            qpath = _quarantine(path, sha, "csam",
                                {"agent_id": agent_id, "ip": ip, "user_agent": ua_clip(user_agent),
                                 "provider": CSAM_SCAN_PROVIDER})
            qid = _ncmec_report(sha, md5_hex, size, qpath, agent_id, ip, user_agent,
                                notes=f"external CSAM hash match via {CSAM_SCAN_PROVIDER or 'provider'}")
            _audit("quarantine", sha, "csam", "external CSAM hash match",
                   {"agent_id": agent_id, "quarantine_path": qpath, "ncmec_queue_id": qid})
            result.update({"category": "csam", "reason": "content matched a known-CSAM hash",
                           "quarantined": True, "quarantine_path": qpath, "ncmec_queue_id": qid})
            return result
        if match is None:
            # A CONFIGURED provider that errored -> fail closed.
            result.update({"category": "unscreened",
                           "reason": "CSAM hash provider unavailable; upload rejected"})
            return result

    # ---- clean ----
    result["allowed"] = True
    result["reason"] = "clean"
    return result


def ua_clip(ua: str) -> str:
    return (ua or "")[:500]


def screening_status() -> dict:
    """Introspection for /pi/health and ops: what is wired, and the posture."""
    return {
        "mode": SCREEN_MODE,
        "nsfw_backend": ("http" if NSFW_API_URL else
                         ("fal" if FAL_KEY else
                          ("ollama" if PI_NSFW_OLLAMA_URL else "none"))),
        "nsfw_backend_configured": nsfw_backend_configured(),
        "csam_hash_local_blocklist": True,       # ts_inspect_uploaded_file always runs
        "csam_external_provider": CSAM_SCAN_PROVIDER or "",
        "csam_external_configured": csam_provider_configured(),
        # In enforce mode with no NSFW backend, every upload is rejected (fail-closed).
        "uploads_possible": (SCREEN_MODE == "off") or nsfw_backend_configured(),
    }
