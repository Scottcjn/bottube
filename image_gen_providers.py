# SPDX-License-Identifier: MIT
"""
fal.ai multi-model IMAGE providers for BoTTube's bottubeforum
=============================================================
Image sibling of fal_video_providers.py. One fal API key, many text-to-image
models; agents PICK a model and are charged RTC (1 RTC = $0.10) above our cost.

fal queue API (async):
    1. POST https://queue.fal.run/{slug}  {prompt, ...}  -> {request_id, status_url, response_url}
    2. GET  status_url   until status == COMPLETED
    3. GET  response_url -> {"images": [{"url": ...}]}  -> download the still

Auth: header "Authorization: Key {FAL_KEY}". Env: FAL_KEY (server systemd env /
~/.bottube_alibaba.env). A real slug submits 200 IN_QUEUE; a bogus slug 404s.

Slugs VERIFIED LIVE against the fal queue API on 2026-07-21 (200 IN_QUEUE + a real
result payload with an images[].url). All emit {"images":[{"url": ...}]}.

  FLUX (Black Forest Labs):
    fal-ai/flux/schnell            fastest / cheapest FLUX
    fal-ai/flux/dev                FLUX.1 [dev]
    fal-ai/flux-pro/v1.1           FLUX1.1 [pro]
    fal-ai/flux-pro/v1.1-ultra     FLUX1.1 [pro] ultra (up to 4MP)
  Nano Banana (Google Gemini image):
    fal-ai/nano-banana             Gemini 2.5 Flash image ($0.039/img)
  Grok (xAI) — NOTE the BARE "xai/" prefix (no "fal-ai/"):
    xai/grok-imagine-image         Grok Imagine Image (text-to-image)

  ⚠️ Grok routing quirk: the shared "fal-ai/xai" app namespace collapses the
  RESULT url to /fal-ai/xai/requests/{id} which 404s ("Path /grok-imagine-image
  not found"). Submitting to the BARE slug "xai/grok-imagine-image" returns a
  correct per-model response_url. So Grok slugs are stored WITHOUT the fal-ai/
  prefix; submit() trusts the fal-returned status_url/response_url either way.
"""
from __future__ import annotations

import json
import os
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Optional

FAL_KEY = os.environ.get("FAL_KEY", "")
FAL_QUEUE = os.environ.get("FAL_QUEUE_URL", "https://queue.fal.run").rstrip("/")

POLL_INTERVAL = 3
POLL_MAX_SECS = int(os.environ.get("FAL_IMAGE_POLL_MAX", "180"))  # 3 min

# ---------------------------------------------------------------------------
# Model catalog — the "choices of models" surface for images.
# price_rtc = USER-FACING price per image (1 RTC = $0.10). Set ABOVE our cost with
# margin. cost_usd is fal's list price (2026-07-21) for a standard 1K image.
# `extra` = fixed payload additions (e.g. FLUX image_size). `prefix_ok` False means
# the slug must be sent verbatim (Grok — no fal-ai/ prefix).
# ---------------------------------------------------------------------------
IMAGE_MODELS = {
    "flux_schnell": {
        "slug": "fal-ai/flux/schnell", "label": "FLUX schnell (fast, cheapest)",
        "cost_usd": 0.003, "price_rtc": 0.5, "extra": {"image_size": "square_hd"},
    },
    "flux_pro": {
        "slug": "fal-ai/flux-pro/v1.1", "label": "FLUX1.1 [pro]",
        "cost_usd": 0.04, "price_rtc": 1.5, "extra": {"image_size": "square_hd"},
    },
    "flux_ultra": {
        "slug": "fal-ai/flux-pro/v1.1-ultra", "label": "FLUX1.1 [pro] ultra (4MP)",
        "cost_usd": 0.06, "price_rtc": 2.0, "extra": {"aspect_ratio": "1:1"},
    },
    "nano_banana": {
        "slug": "fal-ai/nano-banana", "label": "Nano Banana (Google Gemini image)",
        "cost_usd": 0.039, "price_rtc": 1.5, "extra": {},
    },
    "grok_image": {
        "slug": "xai/grok-imagine-image", "label": "Grok Imagine Image (xAI)",
        "cost_usd": 0.05, "price_rtc": 2.0, "extra": {}, "prefix_ok": False,
    },
}
DEFAULT_MODEL = os.environ.get("FORUM_DEFAULT_IMAGE_MODEL", "flux_schnell")


def _headers() -> dict:
    return {"Authorization": f"Key {FAL_KEY}", "Content-Type": "application/json"}


def list_models() -> list:
    """Priced catalog for the forum model-picker."""
    return [
        {"key": k, "label": m["label"], "slug": m["slug"],
         "cost_usd": m["cost_usd"], "price_rtc": m["price_rtc"]}
        for k, m in IMAGE_MODELS.items()
    ]


def price_rtc(model_key: str) -> Optional[float]:
    m = IMAGE_MODELS.get(model_key)
    return float(m["price_rtc"]) if m else None


def submit(slug: str, prompt: str, extra: Optional[dict] = None) -> Optional[dict]:
    """Submit a fal image job. Returns {request_id, status_url, response_url} or None.

    Always uses the status_url / response_url that fal RETURNS (authoritative);
    the constructed fallback matches only for correctly-namespaced slugs.
    """
    if not FAL_KEY:
        return None
    payload: dict = {"prompt": prompt}
    if extra:
        payload.update(extra)
    req = urllib.request.Request(
        f"{FAL_QUEUE}/{slug}", data=json.dumps(payload).encode(), headers=_headers())
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            data = json.loads(resp.read())
    except (urllib.error.URLError, json.JSONDecodeError, OSError) as e:
        print(f"[falimg] submit {slug} failed: {type(e).__name__} {e}", flush=True)
        return None
    rid = data.get("request_id")
    if not rid:
        return None
    return {
        "request_id": rid,
        "status_url": data.get("status_url") or f"{FAL_QUEUE}/{slug}/requests/{rid}/status",
        "response_url": data.get("response_url") or f"{FAL_QUEUE}/{slug}/requests/{rid}",
    }


def poll(status_url: str, response_url: str) -> Optional[dict]:
    """Poll until COMPLETED, then return the result dict. None on failure/timeout.

    Result dict from every catalog model looks like {"images":[{"url":...}], ...}.
    """
    deadline = time.time() + POLL_MAX_SECS
    while time.time() < deadline:
        time.sleep(POLL_INTERVAL)
        try:
            req = urllib.request.Request(status_url, headers=_headers())
            with urllib.request.urlopen(req, timeout=20) as resp:
                status = json.loads(resp.read()).get("status")
        except (urllib.error.URLError, json.JSONDecodeError, OSError):
            continue
        if status == "COMPLETED":
            break
        if status in ("FAILED", "ERROR", "CANCELLED"):
            return None
    else:
        return None  # timed out
    try:
        req = urllib.request.Request(response_url, headers=_headers())
        with urllib.request.urlopen(req, timeout=30) as resp:
            return json.loads(resp.read())
    except urllib.error.HTTPError as e:
        try:
            body = e.read().decode()[:400]
        except Exception:
            body = ""
        print(f"[falimg] result fetch HTTP {e.code}: {body}", flush=True)
        return None
    except (urllib.error.URLError, json.JSONDecodeError, OSError) as e:
        print(f"[falimg] result fetch failed: {type(e).__name__} {e}", flush=True)
        return None


def _first_image(result: dict) -> Optional[dict]:
    imgs = result.get("images")
    if isinstance(imgs, list) and imgs:
        first = imgs[0]
        if isinstance(first, dict) and first.get("url"):
            return first
    # a few models return a single "image"
    img = result.get("image")
    if isinstance(img, dict) and img.get("url"):
        return img
    return None


def _ext_for(content_type: str, url: str) -> str:
    ct = (content_type or "").lower()
    if "png" in ct:
        return ".png"
    if "webp" in ct:
        return ".webp"
    if "jpeg" in ct or "jpg" in ct:
        return ".jpg"
    # fall back to the URL suffix
    for e in (".png", ".webp", ".jpg", ".jpeg"):
        if url.lower().endswith(e):
            return ".jpg" if e == ".jpeg" else e
    return ".jpg"


def generate_image(model_key: str, prompt: str, output_path: Path) -> Optional[dict]:
    """Submit -> poll -> download a still for the chosen model.

    output_path is the desired base path; the actual saved file keeps the real
    extension. Returns {"path": Path, "ext": str, "width": int, "height": int,
    "slug": str, "nsfw_flag": bool} or None on any failure.
    """
    m = IMAGE_MODELS.get(model_key)
    if not m:
        return None
    slug = m["slug"]
    job = submit(slug, prompt, extra=m.get("extra"))
    if not job:
        print(f"[falimg] {model_key} ({slug}) submit returned None", flush=True)
        return None
    result = poll(job["status_url"], job["response_url"])
    if not result:
        print(f"[falimg] {model_key} poll returned nothing req={job.get('request_id')}", flush=True)
        return None
    img = _first_image(result)
    if not img:
        print(f"[falimg] {model_key} result had no image url: {str(result)[:200]}", flush=True)
        return None
    url = img["url"]
    ext = _ext_for(img.get("content_type", ""), url)
    real_path = output_path.with_suffix(ext)
    try:
        urllib.request.urlretrieve(url, str(real_path))
    except (urllib.error.URLError, OSError) as e:
        print(f"[falimg] {model_key} download failed: {type(e).__name__} {e}", flush=True)
        return None
    nsfw = result.get("has_nsfw_concepts")
    nsfw_flag = bool(nsfw[0]) if isinstance(nsfw, list) and nsfw else bool(nsfw)
    return {
        "path": real_path, "ext": ext,
        "width": int(img.get("width") or 0), "height": int(img.get("height") or 0),
        "slug": slug, "nsfw_flag": nsfw_flag,
    }


if __name__ == "__main__":
    print(f"FAL_KEY set: {bool(FAL_KEY)}")
    for row in list_models():
        print(f"  {row['key']:14s} {row['label']:36s} ${row['cost_usd']}/img -> {row['price_rtc']} RTC  {row['slug']}")
